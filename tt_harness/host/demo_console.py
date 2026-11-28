# SPDX-License-Identifier: Apache-2.0
"""The host side of a demo run: the demo build's UART console, the at-speed verdict and the
framebuffer read-back.

The console protocol (`firmware/main.c`; `docs/registers.md`, "Console commands"). The host
sends one command line, ending in a newline. The firmware echoes it as `> <command>`, then
sends the answer, then a last line `ok`, or `error msg=<message>` (escaped as the boot
errors are). Nothing else comes between the echo and that last line; the firmware's own lines
(`state`, `clock`, `mode`, ...) may come before the echo. The commands:

    command              answer before `ok`
    atspeed N            atspeed clocks=N crc=0xXXXXXXXX
    mode                 mode t_ms=... status=...   (as the firmware's `mode` line)
    fb                   the framebuffer as one block (`tt_harness.host.readback`), no line
    seg                  seg a=.. b=.. c=.. d=.. e=.. f=.. g=.. dp=.. sevenseg_error=..
    state                state t_ms=.. ena=.. rst_n=.. clock_enable=.. ui_in=..
                         gamepad_enable=.. gamepad=0xXXXXXX locked=.. running=..
    press 0xWWWWWW MS    press gamepad=0xWWWWWW ms=MS until_ms=..

`Console` speaks it over any `Transport`: the fake firmware of the tests, the SoC simulation
(`tt_harness.soc.sim.start`) or a board host's UART relay (`board_host.py console`, over SSH:
`run_demo`).

`run_checks` is one demo run's checks, in this order: the boot report; `seg` and `state`; if
the firmware refused `demo.json` nothing else (both verdicts `inconclusive`, and the
`sevenseg_error` it shows is in the result, never dropped); else `mode` (asked again while it
is `pending` or `no_signal`, for `MODE_WAIT_S`: the firmware's first report may come before
the design's first frame), the at-speed check of
N = the reference's `clocks` (the whole span), and the framebuffer. The at-speed verdict is
`tt_harness.verdict.compare_crc` (`exact` when the board's CRC equals the CRC of the first N
reference bytes). The framebuffer is written as a PNG and matched with
`tt_harness.host.readback.framebuffer_match`. A check the console could not finish (an
`error` answer, no answer in time, a truncated block, a bad CRC) is `inconclusive` with the
reason; `seg`, `state` and `mode` are facts the run needs, and failing to get them is a
`ConsoleError`.
"""

from __future__ import annotations

import json
import secrets
import sys
import time
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from tt_harness.demo.validate import gamepad_bits
from tt_harness.demo_build import DemoBuildResult
from tt_harness.host import readback
from tt_harness.host import run as hw
from tt_harness.host.readback import BlockError, FramebufferMatch, Picture
from tt_harness.soc import core
from tt_harness.soc.limits import MAX_MS
from tt_harness.verdict import Reference, Verdict, compare_crc

BAUD = core.UART_BAUD
BOOT_TIMEOUT_S = 30.0  # configuration to `demo ok`: the parse of the largest demo.json
COMMAND_TIMEOUT_S = 10.0
ATSPEED_MARGIN_S = 10.0  # beyond the N clocks themselves
FB_FRAME_WAIT_S = 1.0  # the firmware waits for two frame ends before it sends
MODE_WAIT_S = 5.0  # for the firmware's first steady measurement after the release
MODE_POLL_S = 0.1
SEGMENTS = core.SEGMENTS
LOG_NAME = "console.log"
PNG_NAME = "framebuffer.png"
REFERENCE_PNG_NAME = "reference-frame.png"
_LISTENING = b"TTHR listening "


class Transport(Protocol):
    def write(self, data: bytes) -> None: ...
    # Some bytes, or b"" when `timeout_s` passed with none; EOFError once the other end is gone.
    def read(self, timeout_s: float) -> bytes: ...


class ConsoleError(RuntimeError):
    """The console did not answer as the protocol says."""


class CommandError(ConsoleError):
    """The firmware answered a command with `error msg=...`."""

    def __init__(self, command: str, message: str) -> None:
        super().__init__(f"{command}: the firmware said: {message}")
        self.command = command
        self.message = message


# answers ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Boot:
    project: str
    sys_hz: int
    clock_hz: int
    fb_width: int
    fb_height: int
    demo_json_bytes: int
    errors: tuple[str, ...]  # the firmware's messages when it refused demo.json; empty if not

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class Mode:
    """The firmware's last `mode` report; fields it does not give for the status are None."""

    t_ms: int
    status: Literal["ok", "unknown", "no_signal", "pending"]
    name: str | None = None
    refresh_decihz: int | None = None  # tenths of a hertz
    divider: int | None = None
    h_offset: int | None = None
    v_offset: int | None = None
    h_step: int | None = None
    v_step: int | None = None
    clocks_per_line: int | None = None
    lines_per_frame: int | None = None
    hsync_width: int | None = None
    vsync_lines: int | None = None
    hsync_positive: bool | None = None
    vsync_positive: bool | None = None


@dataclass(frozen=True)
class SevenSeg:
    duty: tuple[int, ...]  # segments a, b, c, d, e, f, g, dp: 0 never lit to 255 always lit
    error: int  # the harness's error display (`sevenseg_error`): 0 none, else the pattern


@dataclass(frozen=True)
class SlotState:
    t_ms: int
    ena: int
    rst_n: int
    clock_enable: int
    ui_in: int
    gamepad_enable: int
    gamepad: int  # the 24-bit word, as `gamepad_buttons`
    locked: int
    running: int


@dataclass(frozen=True)
class Press:
    gamepad: int
    ms: int
    until_ms: int  # the firmware's time of the release


def unescape(text: str) -> str:
    """A message as the firmware escapes it (`console_error_msg`): `\\\\`, `\\n`, `\\r`, `\\xNN`."""
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        nxt = text[i + 1 : i + 2]
        if nxt == "\\":
            out.append("\\")
            i += 2
        elif nxt == "n":
            out.append("\n")
            i += 2
        elif nxt == "r":
            out.append("\r")
            i += 2
        elif nxt == "x" and len(text) >= i + 4:
            out.append(chr(int(text[i + 2 : i + 4], 16)))
            i += 4
        else:
            raise ConsoleError(f"bad escape in {text!r} at {i}")
    return "".join(out)


def _fields(line: str, want: Sequence[str]) -> dict[str, str]:
    """The `key=value` fields of a console line, which must have exactly `want`."""
    got = {}
    for part in line.split()[1:]:
        key, sep, value = part.partition("=")
        if not sep:
            raise ConsoleError(f"not a key=value field: {part!r} in {line!r}")
        got[key] = value
    if sorted(got) != sorted(want):
        raise ConsoleError(f"fields {sorted(got)} in {line!r}, expected {sorted(want)}")
    return got


def _int(value: str, line: str) -> int:
    try:
        return int(value, 0)
    except ValueError:
        raise ConsoleError(f"not a number: {value!r} in {line!r}") from None


_MODE_ALWAYS = ("t_ms", "status")
_MODE_MEASURED = (
    "clocks_per_line",
    "lines_per_frame",
    "hsync_width",
    "vsync_lines",
    "hsync_positive",
    "vsync_positive",
)
_MODE_CAPTURE = ("name", "refresh_hz", "divider", "h_offset", "v_offset", "h_step", "v_step")


def parse_mode(line: str) -> Mode:
    status = dict(p.partition("=")[::2] for p in line.split()[1:]).get("status")
    want = {
        "ok": _MODE_ALWAYS + _MODE_CAPTURE + _MODE_MEASURED,
        "unknown": _MODE_ALWAYS + _MODE_MEASURED,
        "no_signal": _MODE_ALWAYS,
        "pending": _MODE_ALWAYS,
    }.get(status)
    if want is None or not line.startswith("mode "):
        raise ConsoleError(f"not a mode line: {line!r}")
    f = _fields(line, want)
    values: dict = {"t_ms": _int(f["t_ms"], line), "status": status}
    for key in _MODE_MEASURED + _MODE_CAPTURE:
        if key not in f:
            continue
        if key == "name":
            values["name"] = f["name"]
        elif key == "refresh_hz":
            whole, dot, tenth = f["refresh_hz"].partition(".")
            if not (dot and whole.isdigit() and len(tenth) == 1 and tenth.isdigit()):
                raise ConsoleError(f"refresh_hz {f['refresh_hz']!r} in {line!r}")
            values["refresh_decihz"] = int(whole) * 10 + int(tenth)
        elif key in ("hsync_positive", "vsync_positive"):
            values[key] = bool(_int(f[key], line))
        else:
            values[key] = _int(f[key], line)
    return Mode(**values)


# the console ---------------------------------------------------------------------------------


class Console:
    """The demo build's console over a `Transport`; `received` is every byte that came.

    `time_scale` is wall seconds per second of the firmware's time: 1 on a board; the SoC
    simulation runs about 80 times slower than real time, and its tests give that. Every
    timeout of the methods (in the firmware's seconds) is multiplied by it.
    """

    def __init__(self, transport: Transport, received: bytes = b"", *, time_scale: float) -> None:
        if not time_scale > 0:
            raise ValueError(f"time_scale must be positive, not {time_scale!r}")
        self.transport = transport
        self.time_scale = time_scale
        self.received = bytearray(received)
        self._buf = bytearray(received)

    def deadline(self, timeout_s: float) -> float:
        """The `time.monotonic()` at which `timeout_s` of the firmware's time has passed."""
        return time.monotonic() + timeout_s * self.time_scale

    # bytes and lines

    def _more(self, deadline: float, what: str) -> None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ConsoleError(f"no answer: {what}")
        try:
            data = self.transport.read(left)
        except EOFError as e:
            raise ConsoleError(f"the console closed: {what}: {e}") from e
        if not data:
            raise ConsoleError(f"no answer: {what}")
        self.received += data
        self._buf += data

    def _line(self, deadline: float, what: str) -> str:
        while b"\n" not in self._buf:
            self._more(deadline, what)
        raw, _, rest = bytes(self._buf).partition(b"\n")
        self._buf = bytearray(rest)
        return raw.decode("utf-8", errors="replace").rstrip("\r")

    def _take(self, n: int, deadline: float) -> bytes:
        """`n` bytes, or fewer if the time runs out first."""
        while len(self._buf) < n:
            try:
                self._more(deadline, "")
            except ConsoleError:
                break
        data, self._buf = bytes(self._buf[:n]), self._buf[n:]
        return data

    # the boot

    def wait_boot(self, timeout_s: float) -> Boot:
        """The `boot` line and the firmware's verdict on demo.json, up to the release of reset
        (`state ... source=enable`) or the `error display` line."""
        deadline = self.deadline(timeout_s)
        what = f"no boot report within {timeout_s:.0f} s"
        while not (line := self._line(deadline, what)).startswith("boot "):
            pass
        keys = ("project", "sys_hz", "clock_hz", "fb_width", "fb_height", "demo_json_bytes")
        f = _fields(line, keys)
        head = [f["project"]] + [_int(f[k], line) for k in keys[1:]]
        line = self._line(deadline, what)
        if line.startswith("demo ok "):
            while not (line := self._line(deadline, what)).startswith("state ") or (
                not line.endswith(" rst_n=1 source=enable")
            ):
                pass
            return Boot(*head, errors=())
        if not line.startswith("demo error "):
            raise ConsoleError(f"after the boot line: {line!r}")
        count = _int(_fields(line.removeprefix("demo "), ("count",))["count"], line)
        errors = []
        for _ in range(count):
            line = self._line(deadline, what)
            if not line.startswith("error msg="):
                raise ConsoleError(f"expected an error message, got {line!r}")
            errors.append(unescape(line.removeprefix("error msg=")))
        while not (line := self._line(deadline, what)).startswith("error display "):
            pass
        if count == 0:
            raise ConsoleError("demo error with no messages")
        return Boot(*head, errors=tuple(errors))

    # commands

    def _send(self, command: str, deadline: float) -> None:
        if not command.isascii() or not command.isprintable() or not command:
            raise ValueError(f"not a console command: {command!r}")
        try:
            self.transport.write(command.encode() + b"\n")
        except EOFError as e:
            raise ConsoleError(f"{command}: the console closed: {e}") from e
        echo = f"> {command}"
        while self._line(deadline, f"{command}: no echo") != echo:
            pass

    def _end(self, command: str, line: str) -> bool:
        """True for `ok`; raises for `error ...`; False for an answer line."""
        if line == "ok":
            return True
        if line.startswith("error "):
            msg = line.removeprefix("error ")
            raise CommandError(command, unescape(msg.removeprefix("msg=")))
        return False

    def command(self, command: str, timeout_s: float) -> list[str]:
        """Send `command`; its answer lines, up to `ok` (`CommandError` for `error ...`)."""
        deadline = self.deadline(timeout_s)
        self._send(command, deadline)
        lines = []
        while not self._end(command, line := self._line(deadline, f"{command}: no ok")):
            lines.append(line)
        return lines

    def _one(self, command: str, timeout_s: float) -> str:
        lines = self.command(command, timeout_s)
        word = command.split()[0]
        if len(lines) != 1 or not lines[0].startswith(word + " "):
            raise ConsoleError(f"{command}: answer {lines!r}, expected one {word} line")
        return lines[0]

    def atspeed(self, clocks: int, timeout_s: float) -> int:
        """Run the at-speed check over `clocks` project clocks; its CRC-32."""
        if type(clocks) is not int or not 1 <= clocks < 2**32:
            raise ValueError(f"clocks must be 1..2**32-1, not {clocks!r}")
        line = self._one(f"atspeed {clocks}", timeout_s)
        f = _fields(line, ("clocks", "crc"))
        if _int(f["clocks"], line) != clocks:
            raise ConsoleError(f"atspeed {clocks}: answered for {f['clocks']} clocks")
        return _int(f["crc"], line)

    def mode(self, timeout_s: float) -> Mode:
        return parse_mode(self._one("mode", timeout_s))

    def seg(self, timeout_s: float) -> SevenSeg:
        line = self._one("seg", timeout_s)
        f = _fields(line, (*SEGMENTS, "sevenseg_error"))
        return SevenSeg(tuple(_int(f[s], line) for s in SEGMENTS), _int(f["sevenseg_error"], line))

    def state(self, timeout_s: float) -> SlotState:
        line = self._one("state", timeout_s)
        names = tuple(SlotState.__dataclass_fields__)
        f = _fields(line, names)
        return SlotState(*(_int(f[k], line) for k in names))

    def press(self, controllers: tuple[tuple[str, ...], ...], ms: int, timeout_s: float) -> Press:
        """Hold `controllers`' buttons (names as in demo.json's gamepad steps) for `ms`."""
        if type(ms) is not int or not 1 <= ms <= MAX_MS:
            raise ValueError(f"ms must be 1..{MAX_MS}, not {ms!r}")
        word = gamepad_bits(controllers)
        line = self._one(f"press 0x{word:06x} {ms}", timeout_s)
        f = _fields(line, ("gamepad", "ms", "until_ms"))
        got = Press(_int(f["gamepad"], line), _int(f["ms"], line), _int(f["until_ms"], line))
        if (got.gamepad, got.ms) != (word, ms):
            raise ConsoleError(f"press: answered {line!r}")
        return got

    def fb(self, timeout_s: float) -> Picture:
        """The framebuffer; `BlockError` for a block cut short or damaged."""
        deadline = self.deadline(timeout_s)
        self._send("fb", deadline)
        head = self._take(len(readback.MAGIC), deadline)
        if head != readback.MAGIC:
            # Not a block: an error answer, or something the protocol does not have.
            self._buf[:0] = head
            line = self._line(deadline, "fb: no block")
            self._end("fb", line)
            raise BlockError(f"no block: the answer was {line!r}")
        head += self._take(readback.HEADER.size - len(head), deadline)
        total = readback.block_length(head)
        block = head + self._take(total - len(head), deadline)
        picture = readback.decode_block(block)
        if not self._end("fb", self._line(deadline, "fb: no ok")):
            raise ConsoleError("fb: no ok after the block")
        return picture


def wait_mode(console: Console, wait_s: float) -> Mode:
    """`mode`, asked again every `MODE_POLL_S` while it is `pending` or `no_signal`, until
    `wait_s` has passed; the last answer (a design with no picture stays `no_signal`)."""
    deadline = console.deadline(wait_s)
    while (mode := console.mode(COMMAND_TIMEOUT_S)).status in ("pending", "no_signal"):
        if time.monotonic() >= deadline:
            break
        time.sleep(MODE_POLL_S * console.time_scale)
    return mode


# one run -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DemoRunResult:
    project: str
    boot: Boot
    sevenseg: SevenSeg
    state: SlotState
    mode: Mode | None  # None when demo.json was refused (nothing else was asked)
    atspeed: Verdict
    atspeed_clocks: int  # N
    atspeed_crc: int | None  # the board's; None when it gave none
    reference_crc: int  # of the first N reference bytes
    framebuffer: Path | None  # the read-back as a PNG; None when there was no usable block
    framebuffer_match: FramebufferMatch
    console_log: Path  # every byte the console sent


def _inconclusive(detail: str) -> Verdict:
    return Verdict("inconclusive", None, detail)


def run_checks(
    console: Console, build: DemoBuildResult, reference: Reference, out_dir: Path
) -> DemoRunResult:
    """One demo run's checks over `console`; see the module docstring."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log = out_dir / LOG_NAME
    for stale in (log, out_dir / PNG_NAME, out_dir / REFERENCE_PNG_NAME):
        stale.unlink(missing_ok=True)
    n = reference.clocks
    span = reference.samples[:n]
    reference_crc = zlib.crc32(span)
    try:
        boot = console.wait_boot(BOOT_TIMEOUT_S)
        if boot.project != build.project:
            raise ConsoleError(f"the board runs {boot.project}, the build is {build.project}")
        sevenseg = console.seg(COMMAND_TIMEOUT_S)
        state = console.state(COMMAND_TIMEOUT_S)
        mode = None
        crc = None
        png = None
        if not boot.ok:
            why = f"the firmware refused demo.json at boot: {'; '.join(boot.errors)}"
            atspeed = _inconclusive(why)
            match = readback.unusable(f"the project is held off: {why}")
        else:
            mode = wait_mode(console, MODE_WAIT_S)
            if build.clock_hz == 0:
                atspeed = _inconclusive("clock_hz is 0: the project clock never runs")
            else:
                try:
                    crc = console.atspeed(n, n / build.clock_hz + ATSPEED_MARGIN_S)
                    atspeed = compare_crc(crc, span, build.prescreen_flagged)
                except ConsoleError as e:
                    atspeed = _inconclusive(f"the at-speed check gave no CRC: {e}")
            fb_s = (boot.fb_width * boot.fb_height + 64) * 10 / BAUD
            try:
                picture = console.fb(fb_s * 1.5 + FB_FRAME_WAIT_S + COMMAND_TIMEOUT_S)
            except (ConsoleError, BlockError) as e:
                match = readback.unusable(f"no usable framebuffer: {e}")
            else:
                if (picture.width, picture.height) != (boot.fb_width, boot.fb_height):
                    match = readback.unusable(
                        f"the block is {picture.width}x{picture.height}, the build's "
                        f"framebuffer {boot.fb_width}x{boot.fb_height}"
                    )
                else:
                    png = readback.write_png(picture, out_dir / PNG_NAME)
                    match = readback.framebuffer_match(
                        picture, span, reference.clock_hz, build.prescreen_flagged
                    )
                    if match.frame is not None:
                        readback.write_png(
                            readback.best_frame(match, span, picture.width, picture.height),
                            out_dir / REFERENCE_PNG_NAME,
                        )
    finally:
        log.write_bytes(bytes(console.received))
    return DemoRunResult(
        project=build.project,
        boot=boot,
        sevenseg=sevenseg,
        state=state,
        mode=mode,
        atspeed=atspeed,
        atspeed_clocks=n,
        atspeed_crc=crc,
        reference_crc=reference_crc,
        framebuffer=png,
        framebuffer_match=match,
        console_log=log,
    )


class _Listening:
    """A `Transport` on a board host's relay: skips everything up to its `listening` line."""

    def __init__(self, duplex: hw.Duplex, timeout_s: float) -> None:
        self.duplex = duplex
        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while (at := buf.find(_LISTENING)) < 0 or buf.find(b"\n", at) < 0:
            left = deadline - time.monotonic()
            chunk = duplex.read(left) if left > 0 else b""
            if not chunk:
                said = bytes(buf[-300:]).decode(errors="replace")
                raise hw.RunError(f"the console relay did not start listening: {said!r}")
            buf += chunk
        end = buf.find(b"\n", at)
        self.listening = json.loads(bytes(buf[at + len(_LISTENING) : end]))
        self.rest = bytes(buf[end + 1 :])

    def write(self, data: bytes) -> None:
        self.duplex.write(data)

    def read(self, timeout_s: float) -> bytes:
        return self.duplex.read(timeout_s)


def run_demo(
    build: DemoBuildResult,
    board: hw.Board,
    reference: Reference,
    *,
    out_dir: Path,
    runner: hw.Runner | None = None,
) -> DemoRunResult:
    """Load `build` on `board` and run `run_checks` over its console.

    The board host's activity check first (`BoardBusy`, nothing uploaded); then a private
    directory with `board_host.py` and the bitstream; the console relay (`board_host.py
    console`) is started and listening before the bitstream is loaded, so the boot report is
    not missed; the directory is removed whatever happens (which also stops the relay).
    """
    hw.check_board(board)
    bits = Path(build.bitstream).read_bytes()
    if not hw._BITSTREAM.fullmatch(build.bitstream.name):
        raise ValueError(f"bitstream file name {build.bitstream.name!r} is not plain")
    runner = runner or hw.SshRunner(board)
    activity = hw.board_activity(board, runner)
    if activity.busy:
        raise hw.BoardBusy(board, activity.reasons)
    remote = f"/home/{board.user}/tt-harness-demo-{secrets.token_hex(6)}"
    script = f"{remote}/{hw.REMOTE_SCRIPT.name}"
    remote_bits = f"{remote}/{build.bitstream.name}"
    duplex = None
    failed = True
    hw._must(runner, ["mkdir", "-m", "700", remote], f"creating {remote}")
    try:
        hw._upload(runner, {script: hw.REMOTE_SCRIPT.read_bytes(), remote_bits: bits})
        argv = ["python3", script, "console", "--uart", board.uart, "--baud", str(BAUD)]
        duplex = runner.duplex(hw._checked(argv))
        transport = _Listening(duplex, hw.LISTEN_TIMEOUT_S)
        hw._must(
            runner,
            ["openFPGALoader", *board.loader_args, remote_bits],
            "loading the bitstream",
            timeout=hw.LOAD_TIMEOUT_S,
        )
        console = Console(transport, transport.rest, time_scale=1.0)
        result = run_checks(console, build, reference, out_dir)
        failed = False
    finally:
        if duplex is not None:
            duplex.close()
        try:
            hw._must(runner, ["rm", "-rf", "--", remote], f"removing {remote} from the board host")
        except hw.RunError as e:
            if not failed:
                raise
            print(f"tt-harness: warning: {e}", file=sys.stderr)
    return result


def describe_error_pattern(pattern: int) -> str:
    """`0x79 (segments a, d, e, f, g)`: the pattern and its lit segments."""
    lit = [s for i, s in enumerate(SEGMENTS) if pattern >> i & 1]
    return f"0x{pattern:02x} (segments {', '.join(lit) or 'none'})"
