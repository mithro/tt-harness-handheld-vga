# SPDX-License-Identifier: Apache-2.0
"""Run a compare build on a real board and bring back what its UART sent.

The board is reached through its host (a Raspberry Pi with the FPGA board on USB) over
OpenSSH. One recording is, in order:

1. `python3 - probe UART` (the script on stdin): who is using the host. A busy board is
   refused and nothing is uploaded.
2. `mkdir -m 700 /home/<user>/tt-harness-run-<random>`; the script (`board_host.py`) and the
   bitstream are written there with `dd of=...` and checked with `sha256sum`.
3. `python3 <dir>/board_host.py receive ...` is started and left running. It opens the UART,
   discards what is already buffered and prints a `listening` line.
4. Only after that line: `openFPGALoader <loader_args> <dir>/<bitstream>`. The compare build
   has no reset input; it starts sending its one frame as soon as it is configured, so the
   receiver has to be reading first.
5. The receiver stops when the whole frame has arrived (or on its timeouts) and writes the
   raw bytes to `<dir>/recording.bin`; `python3 <dir>/board_host.py send` returns them
   gzipped and base64-encoded, with a SHA-256 that is checked here.
6. `rm -rf -- <dir>`, whatever happened. A receiver still running sees its directory go and
   stops, so nothing is left behind and no process has to be killed by number.

Every remote command is a list of words. Each word must match `SAFE_WORD` (no quote, space,
`$`, `;` or other shell syntax), and is quoted as well before OpenSSH hands the line to the
remote shell. Board fields, the bitstream's file name and the UART path are checked before
anything is run.

Host keys are checked as the user's OpenSSH configuration says; a known-hosts file given to
`SshRunner` makes the check stricter (only keys in that file), never looser.

Nothing the login prints is kept: not the banner (on PS1 it holds the shared password; ssh's
`LogLevel=ERROR` keeps it out of ssh's own output), and not a message of the day or a shell
start-up file's output. `SshRunner` has every remote command print a start marker of its own
(a random nonce, new for each command) on stdout and stderr before it runs, and an end marker
with its exit status after; only what lies between them is returned, read, logged or put in
an error. Before a start marker (the command never ran) only ssh's own `ssh: ...` lines are
kept.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import gzip
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from tt_harness import demo_build, verdict
from tt_harness.compare.recorder import frame_length, header
from tt_harness.host import board_host, demo_console

REMOTE_SCRIPT = Path(board_host.__file__)
PREFIX = board_host.PREFIX
ACTIVE_WINDOW_S = 600  # terminal activity this recent means someone is using the board
IDLE_TIMEOUT_S = 5.0  # a started frame that goes quiet this long has lost bytes
COMMAND_TIMEOUT_S = 60.0
LOAD_TIMEOUT_S = 180.0
LISTEN_TIMEOUT_S = 30.0
CLOSE_WAIT_S = 10.0  # each wait for an ssh child to end: after its input closes, SIGTERM, SIGKILL
JOIN_S = 10.0  # each wait for a reader thread of an ended ssh child
SAID_JOIN_S = 5.0  # for an ended command's stderr, for its message
RECEIVER_EXIT_S = 30.0  # `record`: for the receiver to exit after its frame (not a demo load)
RECEIVE_SLACK_S = 30.0  # `record`: beyond its own time limit, for the receiver's report
CONNECT_TIMEOUT_S = 15  # ssh ConnectTimeout: inside each command's own time limit

SAFE_WORD = re.compile(r"[A-Za-z0-9_@%+=:,./-]+")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_UART = re.compile(r"/dev/serial/by-id/[A-Za-z0-9_][A-Za-z0-9_.:+-]*")
_BITSTREAM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.bit")
_LOADER_ARG = re.compile(r"[A-Za-z0-9_@%+=:,./-]+")
_LISTENING = b"TTHR listening "
_SHA_LINE = re.compile(r"^([0-9a-f]{64})\s+\*?(\S+)$")


class RunError(RuntimeError):
    """A recording could not be made."""


class BoardBusy(RunError):
    """Someone else is using the board; `reasons` says what was seen."""

    def __init__(self, board: Board, reasons: tuple[str, ...]) -> None:
        super().__init__(f"{board.host}:{board.port} is in use: {'; '.join(reasons)}")
        self.reasons = reasons


@dataclass(frozen=True)
class Board:
    host: str
    port: int
    uart: str  # a /dev/serial/by-id/... path on the board host
    user: str = "pi"
    loader_args: tuple[str, ...] = ("-b", "arty")


@dataclass(frozen=True)
class Activity:
    busy: bool
    reasons: tuple[str, ...]  # why the board is busy; empty when it is not
    notes: tuple[str, ...] = ()  # what else was seen, and what could not be


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: bytes
    stderr: bytes


class Stream(Protocol):
    """A remote command left running, whose `TTHR` lines can be waited for."""

    def expect(self, kind: str, timeout: float) -> dict: ...
    def wait(self, timeout: float) -> int: ...
    def kill(self) -> None: ...


class Duplex(Protocol):
    """A remote command left running whose standard input and output carry raw bytes."""

    def write(self, data: bytes) -> None: ...
    # Some bytes, or b"" when `timeout_s` passed with none; EOFError once the output ended.
    def read(self, timeout_s: float) -> bytes: ...
    def close(self) -> None: ...


class Runner(Protocol):
    """Runs commands, given as lists of words, on the board host."""

    def run(self, argv: Sequence[str], *, input: bytes | None = None, timeout: float) -> Result: ...
    def start(self, argv: Sequence[str]) -> Stream: ...
    def duplex(self, argv: Sequence[str]) -> Duplex: ...


def check_board(board: Board) -> None:
    """Raise ValueError unless every field of `board` is plainly what it should be."""
    if not isinstance(board.host, str) or not _HOST.fullmatch(board.host):
        raise ValueError(f"board host {board.host!r} is not a host name or address")
    if type(board.port) is not int or not 1 <= board.port <= 65535:
        raise ValueError(f"board port {board.port!r} is not 1..65535")
    if not isinstance(board.user, str) or not _USER.fullmatch(board.user):
        raise ValueError(f"board user {board.user!r} is not a plain user name")
    if not isinstance(board.uart, str) or not _UART.fullmatch(board.uart) or ".." in board.uart:
        raise ValueError(
            f"UART {board.uart!r} is not a /dev/serial/by-id/<name> path of plain characters"
        )
    for arg in board.loader_args:
        if not isinstance(arg, str) or not _LOADER_ARG.fullmatch(arg):
            raise ValueError(f"loader argument {arg!r} has unexpected characters")


def _checked(argv: Sequence[str]) -> list[str]:
    words = list(argv)
    for word in words:
        if not isinstance(word, str) or not SAFE_WORD.fullmatch(word):
            raise ValueError(f"refusing remote command word {word!r} in {words!r}")
    return words


def _text(data: bytes) -> str:
    return data.decode(errors="replace").replace("\0", "")


def _marked(output: bytes, kind: str) -> dict | None:
    """The JSON object of the first `TTHR <kind> {...}` line, or None."""
    lead = f"{PREFIX}{kind} "
    for line in _text(output).splitlines():
        if line.startswith(lead):
            try:
                doc = json.loads(line[len(lead) :])
            except ValueError:
                return None
            return doc if isinstance(doc, dict) else None
    return None


# OpenSSH ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Markers:
    """The marker lines one remote command prints around its own output."""

    start: bytes
    end: bytes  # followed by a space and the exit status on stdout

    @classmethod
    def new(cls) -> Markers:
        nonce = secrets.token_hex(8)
        return cls(f"TTHR-start-{nonce}".encode(), f"TTHR-end-{nonce}".encode())

    def wrap(self, remote: str) -> str:
        """`remote` (a quoted command line) for the remote shell, between the markers. The
        end marker follows a newline of its own, which `between` removes again."""
        start, end = self.start.decode(), self.end.decode()
        return (
            f"printf '%s\\n' {start}; printf '%s\\n' {start} >&2; {remote}; tthr_status=$?; "
            f"printf '\\n%s %s\\n' {end} \"$tthr_status\"; printf '\\n%s\\n' {end} >&2; "
            'exit "$tthr_status"'
        )

    def between(self, data: bytes) -> tuple[bytes, int | None]:
        """What the command itself printed, and the exit status of the end marker (None when
        it is missing). Before the start marker only ssh's own `ssh:` lines are kept."""
        lead = self.start + b"\n"
        at = data.find(lead)
        if at < 0:
            return local_ssh_lines(data), None
        body = data[at + len(lead) :]
        m = re.search(rb"\n" + re.escape(self.end) + rb"(?: (\d+))?\n", body)
        if m is None:
            return body, None
        return body[: m.start()], int(m.group(1)) if m.group(1) else None


def local_ssh_lines(data: bytes) -> bytes:
    """Only ssh's own diagnostics (`ssh: connect to host ...`): never a remote line."""
    return b"".join(ln for ln in data.splitlines(keepends=True) if ln.startswith(b"ssh: "))


class _SshStream:
    def __init__(self, cmd: list[str], markers: Markers) -> None:
        self._markers = markers
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._seen: list[str] = []
        self._pump_thread = threading.Thread(target=self._pump, daemon=True)
        self._pump_thread.start()

    def _pump(self) -> None:
        # stdout and stderr together: both carry the start marker; nothing before the first
        # is kept but ssh's own lines, and the end markers are not the command's.
        started = False
        for raw in self._proc.stdout:
            line = raw.rstrip(b"\r\n")
            # What the login printed need not end with a newline: the marker ends the line.
            if line.endswith(self._markers.start):
                started = True
                continue
            if line.startswith(self._markers.end) or (not started and not line):
                continue
            if started or line.startswith(b"ssh: "):
                self._lines.put(_text(line))
        self._lines.put(None)

    def expect(self, kind: str, timeout: float) -> dict:
        lead = f"{PREFIX}{kind} "
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise RunError(
                    f"no '{kind}' line within {timeout:.0f} s; output so far: {self._seen[-5:]}"
                ) from None
            if line is None:
                self._lines.put(None)
                raise RunError(
                    f"the remote command ended without a '{kind}' line: {self._seen[-5:]}"
                )
            self._seen.append(line)
            if line.startswith(lead):
                try:
                    doc = json.loads(line[len(lead) :])
                except ValueError as e:
                    raise RunError(f"unreadable '{kind}' line {line!r}: {e}") from e
                if not isinstance(doc, dict):
                    raise RunError(f"unreadable '{kind}' line {line!r}")
                return doc

    def wait(self, timeout: float) -> int:
        try:
            return self._proc.wait(timeout)
        except subprocess.TimeoutExpired:
            raise RunError(f"the remote command did not end within {timeout:.0f} s") from None

    def kill(self) -> None:
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(CLOSE_WAIT_S)
            except subprocess.TimeoutExpired:
                _kill(self._proc)
        # The reader ends at end of file; closing the pipe under it would not be safe.
        self._pump_thread.join(JOIN_S)
        if not self._pump_thread.is_alive():
            self._proc.stdout.close()


class LoginSkip:
    """A remote command's raw output stream with everything up to its start marker (what
    the login printed) dropped: `feed` gives back the bytes after the marker, and nothing
    until it has been seen, however the stream is split."""

    def __init__(self, markers: Markers) -> None:
        self._lead = markers.start + b"\n"
        self._head: bytes | None = b""  # None once the marker has passed

    def feed(self, chunk: bytes) -> bytes:
        if self._head is None:
            return chunk
        self._head += chunk
        at = self._head.find(self._lead)
        if at < 0:
            self._head = self._head[-len(self._lead) :]  # a marker split across chunks
            return b""
        rest, self._head = self._head[at + len(self._lead) :], None
        return rest


class _SshDuplex:
    """`Duplex` over OpenSSH: stdin and stdout are pipes of raw bytes; stderr is kept apart
    (an OpenSSH warning must not land among the bytes) and reported when the output ends."""

    def __init__(self, cmd: list[str], markers: Markers) -> None:
        self._markers = markers
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self._chunks: queue.Queue[bytes | None] = queue.Queue()
        self._stderr: list[bytes] = []
        self._ended = False
        self._threads = [
            threading.Thread(target=self._pump, daemon=True),
            threading.Thread(target=self._drain, daemon=True),
        ]
        for t in self._threads:
            t.start()

    def _pump(self) -> None:
        fd = self._proc.stdout.fileno()
        skip = LoginSkip(self._markers)
        while chunk := os.read(fd, 65536):
            if passed := skip.feed(chunk):
                self._chunks.put(passed)
        self._chunks.put(None)

    def _drain(self) -> None:
        raw = b"".join(self._proc.stderr)
        self._stderr.append(self._markers.between(raw)[0])

    def write(self, data: bytes) -> None:
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError) as e:
            raise EOFError(f"the remote command has ended: {self._said()}") from e

    def read(self, timeout_s: float) -> bytes:
        if self._ended:
            raise EOFError(f"the remote command has ended: {self._said()}")
        try:
            chunk = self._chunks.get(timeout=max(0.0, timeout_s))
        except queue.Empty:
            return b""
        if chunk is None:
            self._ended = True
            raise EOFError(f"the remote command has ended: {self._said()}")
        return chunk

    def _said(self) -> str:
        # The output has ended, so the command is ending: its stderr is about to close.
        self._threads[1].join(SAID_JOIN_S)
        return " ".join(_text(b"".join(self._stderr)).split())[-300:]

    def close(self) -> None:
        if self._proc.stdin and not self._proc.stdin.closed:
            try:
                self._proc.stdin.close()
            except BrokenPipeError:
                pass
        try:
            self._proc.wait(CLOSE_WAIT_S)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            try:
                self._proc.wait(CLOSE_WAIT_S)
            except subprocess.TimeoutExpired:
                _kill(self._proc)
        for t in self._threads:
            t.join(JOIN_S)


def _kill(proc: subprocess.Popen) -> None:
    """SIGKILL a local ssh child that ignored SIGTERM, and wait for it at most
    `CLOSE_WAIT_S`: one that still has not ended is left, with a warning, not waited on."""
    proc.kill()
    try:
        proc.wait(CLOSE_WAIT_S)
    except subprocess.TimeoutExpired:
        print(
            f"tt-harness: warning: ssh child {proc.pid} did not end after SIGKILL", file=sys.stderr
        )


# The longest `_SshDuplex.close` can take: its three waits (after its input closes, after
# SIGTERM, after SIGKILL) and the joins of its two reader threads.
DUPLEX_CLOSE_WORST_S = 3 * CLOSE_WAIT_S + 2 * JOIN_S


class SshRunner:
    """Runs each command with `ssh`, non-interactively."""

    def __init__(
        self,
        board: Board,
        known_hosts: Path | None = None,
        connect_timeout_s: int = CONNECT_TIMEOUT_S,
    ) -> None:
        check_board(board)
        self.board = board
        self._options = [
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={int(connect_timeout_s)}",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=4",
            # The login banner (on PS1 it holds the shared password) is shown at log level
            # INFO and above: ERROR keeps it out of every captured output, log and message.
            "-o",
            "LogLevel=ERROR",
        ]
        if known_hosts is not None:
            known_hosts = Path(known_hosts).resolve()
            if not known_hosts.is_file():
                raise ValueError(f"known-hosts file {known_hosts} does not exist")
            if not re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", str(known_hosts)):
                # OpenSSH splits this option's value on spaces and expands % and ~.
                raise ValueError(f"known-hosts path {str(known_hosts)!r} has unexpected characters")
            self._options += [
                "-o",
                f"UserKnownHostsFile={known_hosts}",
                "-o",
                "StrictHostKeyChecking=yes",
            ]

    def command(self, argv: Sequence[str], markers: Markers) -> list[str]:
        """The local command line: ssh options, the destination, one quoted remote command
        between `markers`.

        OpenSSH passes the remote command to the user's shell as one string; quoting every
        word makes that shell see exactly `argv`.
        """
        remote = " ".join(shlex.quote(word) for word in argv)
        return [
            "ssh",
            *self._options,
            "-p",
            str(self.board.port),
            "--",
            f"{self.board.user}@{self.board.host}",
            markers.wrap(remote),
        ]

    def run(self, argv: Sequence[str], *, input: bytes | None = None, timeout: float) -> Result:
        markers = Markers.new()
        try:
            done = subprocess.run(
                self.command(argv, markers),
                input=input,
                stdin=subprocess.DEVNULL if input is None else None,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise RunError(f"{argv[0]} on the board host did not end within {timeout:.0f} s") from e
        stdout, status = markers.between(done.stdout)
        stderr, _ = markers.between(done.stderr)
        # The end marker's status is the command's; without it the command did not finish
        # (or never ran), and ssh's own status says why.
        return Result(done.returncode if status is None else status, stdout, stderr)

    def start(self, argv: Sequence[str]) -> _SshStream:
        markers = Markers.new()
        return _SshStream(self.command(argv, markers), markers)

    def duplex(self, argv: Sequence[str]) -> _SshDuplex:
        markers = Markers.new()
        return _SshDuplex(self.command(argv, markers), markers)


# who is using the board ---------------------------------------------------------------


def _ago(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def judge(probe: dict) -> Activity:
    """Decide from a `board_host.probe` document whether the board is in use."""
    now = float(probe["now"])
    reasons, notes = [], []
    if not probe["uart_exists"]:
        reasons.append(f"the UART {probe['uart']} does not exist on the board host")
    for process in probe["processes"]:
        reasons.append(
            f"process {process['pid']} ({process['program']}) {' and '.join(process['why'])}"
        )
    for terminal in probe["terminals"]:
        idle = now - max(float(terminal["read"]), float(terminal["written"]))
        who = f"terminal {terminal['name']} ({terminal['user']})"
        if idle < ACTIVE_WINDOW_S:
            reasons.append(
                f"{who} was active {_ago(max(idle, 0))} ago, within the last "
                f"{ACTIVE_WINDOW_S // 60} minutes"
            )
        else:
            notes.append(f"{who} is open but idle for {_ago(idle)}: a login, not use")
    if not probe["terminals"]:
        notes.append("no terminal sessions are open")
    if not probe["processes"]:
        notes.append(
            f"no process holds {probe['uart_device']} or runs {', '.join(board_host.TOOLS)}"
        )
    if probe["uninspected"]:
        notes.append(
            f"the open files of {probe['uninspected']} processes of other users could not be "
            "read; they were checked by name only"
        )
    return Activity(bool(reasons), tuple(reasons), tuple(notes))


def board_activity(board: Board, runner: Runner | None = None) -> Activity:
    """Look at the board host and say whether someone is using the board, and why.

    Busy: a terminal with input or output in the last ten minutes, a process with the UART
    (or the same adapter's JTAG serial port) open, or one running openFPGALoader, picocom,
    tio or minicom. An open login that has been idle is not use. If the check itself fails
    or cannot be read, the board is reported busy, with the failure as the reason.
    """
    check_board(board)
    runner = runner or SshRunner(board)
    try:
        return judge(probe_host(board, runner))
    except RunError as e:
        return Activity(True, (f"the activity check failed: {e}",))
    except (KeyError, TypeError, ValueError) as e:
        return Activity(True, (f"the activity check gave no usable answer ({e!r})",))


def probe_host(board: Board, runner: Runner) -> dict:
    """The board host's `board_host.probe` document; `RunError` when it cannot be had."""
    argv = _checked(["python3", "-", "probe", board.uart])
    result = runner.run(argv, input=REMOTE_SCRIPT.read_bytes(), timeout=COMMAND_TIMEOUT_S)
    if result.returncode != 0:
        said = " ".join((_text(result.stderr) + _text(result.stdout)).split())[-300:]
        raise RunError(f"the probe failed with status {result.returncode}: {said}")
    probe = _marked(result.stdout, "probe")
    if probe is None:
        raise RunError("the probe printed no probe line")
    try:
        probe["processes"] = [_process(p) for p in probe["processes"]]
    except (KeyError, TypeError, AttributeError) as e:
        raise RunError(f"the probe's process list is unusable ({type(e).__name__})") from e
    return probe


def _process(found: dict) -> dict:
    """A process the probe found, with only its pid, its program's basename and why it
    counts: its command line's arguments and its user can carry secrets, and go nowhere."""
    words = str(found["args"]).split()
    program = os.path.basename(words[0]) if words else ""
    program = "".join(c for c in program if c.isprintable() and not c.isspace())[:64]
    return {"pid": int(found["pid"]), "program": program or "?", "why": list(found["why"])}


RELAY_EXIT_S = 20.0  # for our console relay to exit and free the UART after a session
RELAY_POLL_S = 1.0
# The longest `wait_relay_gone` can take: its deadline, a last pause, and the commands of a
# poll that starts just before the deadline (`kill -0`, the probe, and SIGTERM).
RELAY_WAIT_WORST_S = RELAY_EXIT_S + RELAY_POLL_S + 3 * COMMAND_TIMEOUT_S


def wait_relay_gone(board: Board, runner: Runner, pid: int) -> None:
    """After a session: wait until our console relay (`pid`, from its `listening` line) has
    exited and no process holds the UART, so that the next activity check can never see our
    own relay as "busy". Half way through `RELAY_EXIT_S` a relay still running is sent
    SIGTERM; one still running at the end is `RunError`. A UART still held at the end by a
    process that is not ours is left for the activity check, which then says who holds it."""
    deadline = time.monotonic() + RELAY_EXIT_S
    asked = False
    while True:
        alive = runner.run(["kill", "-0", str(pid)], timeout=COMMAND_TIMEOUT_S).returncode == 0
        holders = [] if alive else _uart_holders(probe_host(board, runner))
        if not alive and not holders:
            return
        left = deadline - time.monotonic()
        if left <= 0:
            if alive:
                raise RunError(f"our console relay (pid {pid}) on the board host did not exit")
            return  # not ours: the activity check reports them
        if alive and not asked and left < RELAY_EXIT_S / 2:
            runner.run(["kill", str(pid)], timeout=COMMAND_TIMEOUT_S)
            asked = True
        time.sleep(RELAY_POLL_S)


def _uart_holders(probe: dict) -> list[int]:
    try:
        return [p["pid"] for p in probe["processes"] if any(" open" in w for w in p["why"])]
    except (KeyError, TypeError) as e:
        raise RunError(f"the probe's process list is unusable ({type(e).__name__})") from e


# one recording ------------------------------------------------------------------------


def parse_sent(output: bytes) -> bytes:
    """The file printed by `board_host.py send`, checked against its length and SHA-256."""
    lines = _text(output).splitlines()
    begin = next((i for i, x in enumerate(lines) if x.startswith(f"{PREFIX}begin ")), None)
    end = next((i for i, x in enumerate(lines) if x.startswith(f"{PREFIX}end")), None)
    if begin is None or end is None or end < begin:
        raise RunError("the recording did not arrive whole (begin or end marker missing)")
    try:
        doc = json.loads(lines[begin].removeprefix(f"{PREFIX}begin "))
        data = gzip.decompress(base64.b64decode("".join(lines[begin + 1 : end]), validate=True))
    except (ValueError, binascii.Error, OSError, EOFError, zlib.error) as e:
        raise RunError(f"the recording did not arrive readable: {e}") from e
    actual = hashlib.sha256(data).hexdigest()
    if not isinstance(doc, dict) or doc.get("sha256") != actual or doc.get("bytes") != len(data):
        raise RunError(
            f"the recording arrived damaged: {len(data)} bytes with sha256 {actual}, "
            f"the board host sent {doc!r}"
        )
    return data


def meta_path(out: Path) -> Path:
    """Where `record` writes what it measured, beside the recording `out`."""
    out = Path(out)
    return out.with_name(out.name + ".json")


def _must(runner: Runner, argv: list[str], what: str, **kwargs) -> Result:
    result = runner.run(_checked(argv), timeout=kwargs.pop("timeout", COMMAND_TIMEOUT_S), **kwargs)
    if result.returncode != 0:
        said = " ".join((_text(result.stdout) + " " + _text(result.stderr)).split())[-600:]
        raise RunError(f"{what} failed with status {result.returncode}: {said}")
    return result


def _upload(runner: Runner, files: dict[str, bytes]) -> None:
    for path, data in files.items():
        _must(runner, ["dd", f"of={path}", "status=none"], f"writing {path}", input=data)
    listed = _must(runner, ["sha256sum", *files], "checking the upload")
    sums = {}
    for line in _text(listed.stdout).splitlines():
        m = _SHA_LINE.match(line.strip())
        if m:
            sums[m.group(2)] = m.group(1)
    for path, data in files.items():
        if sums.get(path) != hashlib.sha256(data).hexdigest():
            raise RunError(f"{path} did not arrive intact on the board host")


def record(
    board: Board,
    bitstream: Path,
    clocks: int,
    baud: int,
    out: Path,
    timeout_s: float,
    runner: Runner | None = None,
) -> Path:
    """Load `bitstream` on `board` and write the raw bytes its UART then sent to `out`.

    Raises `BoardBusy` (nothing uploaded) when `board_activity` says the board is in use,
    and `RunError` when a step fails. A recording that is short because the receiver timed
    out is not an error here: it is written to `out` and the decoder and verdict judge it.
    `timeout_s` is how long the receiver waits for the whole frame after it starts
    listening. What was measured is written to `meta_path(out)` as JSON.
    """
    check_board(board)
    bitstream, out = Path(bitstream), Path(out)
    if not _BITSTREAM.fullmatch(bitstream.name) or ".." in bitstream.name:
        raise ValueError(
            f"bitstream file name {bitstream.name!r} is not plain letters, digits, '.', '_', "
            "'-' ending in .bit"
        )
    if type(clocks) is not int or not 1 <= clocks < 2**32:
        raise ValueError(f"clocks must be 1..2**32-1, not {clocks!r}")
    if type(baud) is not int or baud < 1:
        raise ValueError(f"baud must be a positive integer, not {baud!r}")
    if not timeout_s > 0:
        raise ValueError(f"timeout_s must be positive, not {timeout_s!r}")
    bits = bitstream.read_bytes()
    runner = runner or SshRunner(board)

    activity = board_activity(board, runner)
    if activity.busy:
        raise BoardBusy(board, activity.reasons)

    remote = f"/home/{board.user}/tt-harness-run-{secrets.token_hex(6)}"
    script = f"{remote}/{REMOTE_SCRIPT.name}"
    remote_bits = f"{remote}/{bitstream.name}"
    remote_out = f"{remote}/recording.bin"
    meta = {
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "board": asdict(board),
        "clocks": clocks,
        "baud": baud,
        "bitstream": str(bitstream),
        "bitstream_bytes": len(bits),
        "bitstream_sha256": hashlib.sha256(bits).hexdigest(),
        "activity": asdict(activity),
        "remote_dir": remote,
    }
    stream = None
    failed = True
    began = time.monotonic()
    _must(runner, ["mkdir", "-m", "700", remote], f"creating {remote}")
    try:
        _upload(runner, {script: REMOTE_SCRIPT.read_bytes(), remote_bits: bits})
        receive = [
            "python3",
            script,
            "receive",
            "--uart",
            board.uart,
            "--baud",
            str(baud),
            "--header",
            header(clocks).hex(),
            "--length",
            str(frame_length(clocks)),
            "--timeout",
            f"{float(timeout_s):.1f}",
            "--idle-timeout",
            f"{IDLE_TIMEOUT_S:.1f}",
            "--out",
            remote_out,
        ]
        stream = runner.start(_checked(receive))
        try:
            meta["listening"] = stream.expect("listening", LISTEN_TIMEOUT_S)
        except RunError as e:
            raise RunError(f"the receiver did not start listening: {e}") from e
        # Only now: the build starts sending as soon as it is configured.
        load_started = time.monotonic()
        loaded = _must(
            runner,
            ["openFPGALoader", *board.loader_args, remote_bits],
            "loading the bitstream",
            timeout=LOAD_TIMEOUT_S,
        )
        meta["load_s"] = round(time.monotonic() - load_started, 2)
        meta["loader_output"] = " ".join(_text(loaded.stdout).split())[-400:]
        meta["receiver"] = stream.expect("received", timeout_s + RECEIVE_SLACK_S)
        meta["receiver_status"] = stream.wait(RECEIVER_EXIT_S)
        meta["receive_s"] = round(time.monotonic() - load_started, 2)
        data = parse_sent(_must(runner, ["python3", script, "send", remote_out], "fetching").stdout)
        if meta["receiver"].get("sha256") != hashlib.sha256(data).hexdigest():
            raise RunError("the recording fetched is not the one the receiver wrote (sha256)")
        failed = False
    finally:
        if stream is not None:
            stream.kill()
        # Also stops a receiver that is still running: it watches for its directory.
        try:
            _must(runner, ["rm", "-rf", "--", remote], f"removing {remote} from the board host")
        except RunError as e:
            if not failed:
                raise
            # Do not hide the first failure; say that files may be left.
            print(f"tt-harness: warning: {e}", file=sys.stderr)
    meta["total_s"] = round(time.monotonic() - began, 2)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    meta_path(out).write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return out


# a demo run ----------------------------------------------------------------------------------


class _Listening:
    """A `Transport` on a board host's relay: skips everything up to its `listening` line."""

    def __init__(self, duplex: Duplex, timeout_s: float) -> None:
        self.duplex = duplex
        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while (at := buf.find(_LISTENING)) < 0 or buf.find(b"\n", at) < 0:
            left = deadline - time.monotonic()
            chunk = duplex.read(left) if left > 0 else b""
            if not chunk:
                said = bytes(buf[-300:]).decode(errors="replace")
                raise RunError(f"the console relay did not start listening: {said!r}")
            buf += chunk
        end = buf.find(b"\n", at)
        self.listening = json.loads(bytes(buf[at + len(_LISTENING) : end]))
        if type(self.listening.get("pid")) is not int:
            raise RunError(f"the console relay's listening line has no pid: {self.listening!r}")
        self.rest = bytes(buf[end + 1 :])

    def write(self, data: bytes) -> None:
        self.duplex.write(data)

    def read(self, timeout_s: float) -> bytes:
        return self.duplex.read(timeout_s)


# The longest `demo_session` can take besides its body: opening (the activity check's probe,
# the directory, the two uploads and their check, the relay's listening line, the load) and
# closing (an ended relay's message, the relay's close, the removal, the wait for the relay
# to exit; also what follows a stopped session). `scripts/demo_pool_run.py` adds
# `demo_console`'s figure for the body.
SESSION_CLOSE_WORST_S = SAID_JOIN_S + DUPLEX_CLOSE_WORST_S + COMMAND_TIMEOUT_S + RELAY_WAIT_WORST_S
SESSION_WORST_S = (
    COMMAND_TIMEOUT_S
    + COMMAND_TIMEOUT_S
    + 3 * COMMAND_TIMEOUT_S
    + LISTEN_TIMEOUT_S
    + LOAD_TIMEOUT_S
    + SESSION_CLOSE_WORST_S
)


@contextlib.contextmanager
def demo_session(
    build: demo_build.DemoBuildResult, board: Board, runner: Runner | None = None
) -> Iterator[demo_console.Console]:
    """Load `build` on `board` and give its console, from the first byte after configuration.

    The board host's activity check first (`BoardBusy`, nothing uploaded); then a private
    directory with `board_host.py` and the bitstream; the console relay (`board_host.py
    console`) is started and listening before the bitstream is loaded, so the boot report is
    not missed; on leaving, the directory is removed whatever happened (which also stops the
    relay), and `wait_relay_gone` waits until the relay has exited and the UART is free, so
    that the next session's activity check never sees this one's relay.
    """
    check_board(board)
    bits = Path(build.bitstream).read_bytes()
    if not _BITSTREAM.fullmatch(build.bitstream.name):
        raise ValueError(f"bitstream file name {build.bitstream.name!r} is not plain")
    runner = runner or SshRunner(board)
    activity = board_activity(board, runner)
    if activity.busy:
        raise BoardBusy(board, activity.reasons)
    remote = f"/home/{board.user}/tt-harness-demo-{secrets.token_hex(6)}"
    script = f"{remote}/{REMOTE_SCRIPT.name}"
    remote_bits = f"{remote}/{build.bitstream.name}"
    duplex = None
    transport = None
    failed = True
    _must(runner, ["mkdir", "-m", "700", remote], f"creating {remote}")
    try:
        _upload(runner, {script: REMOTE_SCRIPT.read_bytes(), remote_bits: bits})
        argv = [
            "python3",
            script,
            "console",
            "--uart",
            board.uart,
            "--baud",
            str(demo_console.BAUD),
        ]
        duplex = runner.duplex(_checked(argv))
        transport = _Listening(duplex, LISTEN_TIMEOUT_S)
        _must(
            runner,
            ["openFPGALoader", *board.loader_args, remote_bits],
            "loading the bitstream",
            timeout=LOAD_TIMEOUT_S,
        )
        yield demo_console.Console(transport, transport.rest, time_scale=1.0)
        failed = False
    finally:
        if duplex is not None:
            duplex.close()
        try:
            _must(runner, ["rm", "-rf", "--", remote], f"removing {remote} from the board host")
            if transport is not None:
                wait_relay_gone(board, runner, transport.listening["pid"])
        except RunError as e:
            if not failed:
                raise
            print(f"tt-harness: warning: {e}", file=sys.stderr)


def run_demo(
    build: demo_build.DemoBuildResult,
    board: Board,
    reference: verdict.Reference,
    *,
    out_dir: Path,
    runner: Runner | None = None,
) -> demo_console.DemoRunResult:
    """Load `build` on `board` (`demo_session`) and run `run_checks` over its console."""
    with demo_session(build, board, runner) as console:
        return demo_console.run_checks(console, build, reference, out_dir)
