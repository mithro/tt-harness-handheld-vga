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
`tt_harness.host.run.run_demo`).

`run_checks` is one demo run's checks, in this order: the boot report; `seg` and `state`; if
the firmware refused `demo.json` nothing else (both verdicts `inconclusive`, and the
`sevenseg_error` it shows is in the result, never dropped); with `clock_hz` 0 only `mode`
(both verdicts `inconclusive`: the project clock is stopped); else `mode` (asked again while
it is `pending` or `no_signal`, for `MODE_WAIT_S`: the firmware's first report may come
before the design's first frame), the result of the firmware's boot at-speed check
(`atspeed N`, N the reference's `clocks`, the whole span; the build ran it with the
`atspeed_clocks` it was given, and a build of another N is `inconclusive` without asking),
and `state` and the framebuffer (the `state` gives the read's time). The at-speed verdict
is `tt_harness.verdict.compare_crc` (`exact` when the board's CRC equals the CRC of the
first N reference bytes). The framebuffer is written as a PNG and matched with
`tt_harness.host.readback.framebuffer_match`, but only when the board shows a known mode
with the reference's capture settings (`capture_difference`; else `inconclusive` with
both); a read that matches no frame and is not known to lie inside the reference's span is
`outside_reference` (`readback.timed_match`). A check the console could not finish (an `error` answer, no
answer in time, a truncated block, a bad CRC) is `inconclusive` with the reason; `seg`,
`state` and `mode` are facts the run needs, and failing to get them is a
`ConsoleError`.
"""

from __future__ import annotations

import dataclasses
import re
import time
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from tt_harness.demo.validate import gamepad_bits
from tt_harness.demo_build import DemoBuildResult
from tt_harness.host import readback
from tt_harness.host.readback import BlockError, FramebufferMatch, Picture
from tt_harness.soc import core
from tt_harness.soc.limits import COMMAND_MAX, MAX_MS, atspeed_limit_ms
from tt_harness.verdict import Reference, Verdict, compare_crc

if TYPE_CHECKING:
    from tt_harness.host.longmatch import Extension

BAUD = core.UART_BAUD
BOOT_TIMEOUT_S = 30.0  # configuration to `demo ok`: the parse of the largest demo.json
COMMAND_TIMEOUT_S = 10.0
FB_FRAME_WAIT_S = 1.0  # the firmware waits for two frame ends before it sends
MODE_WAIT_S = 5.0  # for the firmware's first steady measurement after the release
MODE_POLL_S = 0.1
_BOOT_LINE = "boot project="  # the start of the firmware's first line
SEGMENTS = core.SEGMENTS
LOG_NAME = "console.log"
PNG_NAME = "framebuffer.png"
REFERENCE_PNG_NAME = "reference-frame.png"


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
class BootCheck:
    """The firmware's boot at-speed check, as its `atspeed t_ms=...` line reported it."""

    t_ms: int
    clocks: int
    status: Literal["ok", "not_run"]
    crc: int | None  # with `ok`
    reason: str | None  # with `not_run`: the `error msg=` line after it


@dataclass(frozen=True)
class Boot:
    project: str
    sys_hz: int
    clock_hz: int
    fb_width: int
    fb_height: int
    demo_json_bytes: int
    errors: tuple[str, ...]  # the firmware's messages when it refused demo.json; empty if not
    check: BootCheck | None  # None when demo.json was refused (the firmware runs none)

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

    `time_scale` is wall seconds per second of the firmware's time: 1 on a board. The SoC
    simulation ran 120 ms of firmware time in about 10 s of wall time (80 times slower than
    real time) on the 88-thread build host; its tests give 400 (`SIM_SLOWDOWN` in
    `tests/test_demo_console_sim.py`), five times that, so a slower or busier host does not
    time out. Every timeout of the methods (in the firmware's seconds) is multiplied by it.
    """

    def __init__(self, transport: Transport, received: bytes = b"", *, time_scale: float) -> None:
        if not time_scale > 0:
            raise ValueError(f"time_scale must be positive, not {time_scale!r}")
        self.transport = transport
        self.time_scale = time_scale
        self.received = bytearray(received)
        self._buf = bytearray(received)
        self.block_at: float | None = None  # time.monotonic() at the last fb block's start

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

    def wait_boot(self, timeout_s: float, check_s: float) -> Boot:
        """The `boot` line and the firmware's verdict on demo.json, up to the release of reset
        (`state ... source=enable`) or the `error display` line. `timeout_s` is for the boot
        up to `demo ...` and again for the rest after the boot at-speed check's line, which
        must come within `check_s` of `demo ok`."""
        deadline = self.deadline(timeout_s)
        what = f"no boot report within {timeout_s:.0f} s"
        # The UART carries noise while the FPGA is configured, with no newline after it: the
        # boot line is found where it starts, not only at the start of a line.
        while (at := (line := self._line(deadline, what)).rfind(_BOOT_LINE)) < 0:
            pass
        line = line[at:]
        keys = ("project", "sys_hz", "clock_hz", "fb_width", "fb_height", "demo_json_bytes")
        f = _fields(line, keys)
        head = [f["project"]] + [_int(f[k], line) for k in keys[1:]]
        line = self._line(deadline, what)
        if line.startswith("demo ok "):
            check = self._boot_check(self.deadline(check_s), check_s)
            deadline = self.deadline(timeout_s)
            while not (line := self._line(deadline, what)).startswith("state ") or (
                not line.endswith(" rst_n=1 source=enable")
            ):
                pass
            return Boot(*head, errors=(), check=check)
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
        return Boot(*head, errors=tuple(errors), check=None)

    def _boot_check(self, deadline: float, check_s: float) -> BootCheck:
        what = f"no boot at-speed report within {check_s:.1f} s of demo ok"
        while not (line := self._line(deadline, what)).startswith("atspeed "):
            pass
        status = dict(p.partition("=")[::2] for p in line.split()[1:]).get("status")
        if status == "ok":
            f = _fields(line, ("t_ms", "clocks", "status", "crc"))
            crc = _int(f["crc"], line)
            reason = None
        elif status == "not_run":
            f = _fields(line, ("t_ms", "clocks", "status"))
            crc = None
            msg = self._line(deadline, what)
            if not msg.startswith("error msg="):
                raise ConsoleError(f"after {line!r}: expected its reason, got {msg!r}")
            reason = unescape(msg.removeprefix("error msg="))
        else:
            raise ConsoleError(f"unknown status in {line!r}")
        return BootCheck(_int(f["t_ms"], line), _int(f["clocks"], line), status, crc, reason)

    # commands

    def _send(self, command: str, deadline: float) -> None:
        if not command.isascii() or not command.isprintable() or not command:
            raise ValueError(f"not a console command: {command!r}")
        if len(command) > COMMAND_MAX:
            raise ValueError(
                f"a console command is at most {COMMAND_MAX} bytes: {len(command)} in {command!r}"
            )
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
        """The CRC-32 of the firmware's boot at-speed check over `clocks` project clocks (the
        stored result: nothing runs). `CommandError` when it ran another N or did not run."""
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
        self.block_at = None
        self._send("fb", deadline)
        head = self._take(len(readback.MAGIC), deadline)
        if head == readback.MAGIC:
            self.block_at = time.monotonic()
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


# The longest `wait_mode(console, MODE_WAIT_S)` can take: its deadline, a last pause, and
# the poll that starts before the deadline and the one after the pause.
MODE_WORST_S = MODE_WAIT_S + MODE_POLL_S + 2 * COMMAND_TIMEOUT_S


def fb_timeout_s(width: int, height: int) -> float:
    """The time limit of one framebuffer read-back of `width` x `height`: the block at the
    console's baud half as long again, the firmware's wait for two frame ends, a command."""
    return (width * height + 64) * 10 / BAUD * 1.5 + FB_FRAME_WAIT_S + COMMAND_TIMEOUT_S


def boot_worst_s(build: DemoBuildResult) -> float:
    """The longest `wait_boot` can take in `run_checks`: `BOOT_TIMEOUT_S` up to `demo ...`,
    the boot at-speed check's `boot_check_wait_s`, and `BOOT_TIMEOUT_S` again after it."""
    return 2 * BOOT_TIMEOUT_S + boot_check_wait_s(build)


def checks_worst_s(build: DemoBuildResult, fb_size: tuple[int, int]) -> float:
    """The longest `run_checks` can take, in firmware seconds: the boot, `seg`, `state`,
    the mode (`MODE_WORST_S`), `atspeed`, the `state` that times the read, and the read-back
    of a `fb_size` framebuffer."""
    return boot_worst_s(build) + 4 * COMMAND_TIMEOUT_S + MODE_WORST_S + fb_timeout_s(*fb_size)


def wait_mode(console: Console, wait_s: float) -> Mode:
    """`mode`, asked again while it is `pending` or `no_signal`, until `wait_s` of firmware
    time has passed; the last answer (a design with no picture stays `no_signal`).

    The deadline is in firmware time (scaled by `time_scale`); the pause between two polls,
    `MODE_POLL_S`, is wall time and not scaled: each poll is itself a UART round trip that
    takes firmware time, so in the simulation a scaled pause would only waste wall time."""
    deadline = console.deadline(wait_s)
    while (mode := console.mode(COMMAND_TIMEOUT_S)).status in ("pending", "no_signal"):
        if time.monotonic() >= deadline:
            break
        time.sleep(MODE_POLL_S)
    return mode


_CAPTURE_FIELDS = ("name", "divider", "h_offset", "v_offset", "h_step", "v_step")


def capture_difference(mode: Mode, capture: readback.Capture) -> str | None:
    """None when the board's capture settings (its `mode` line) are the reference's
    `Capture`; else both, for the verdict's detail."""
    board = {k: getattr(mode, k) for k in _CAPTURE_FIELDS}
    ref = {k: getattr(capture, k) for k in _CAPTURE_FIELDS}
    if board == ref:
        return None

    def show(d: dict) -> str:
        return " ".join(f"{k}={v}" for k, v in d.items())

    return f"the board captures {show(board)}; the reference's capture is {show(ref)}"


# one run -------------------------------------------------------------------------------------


def boot_check_wait_s(build: DemoBuildResult) -> float:
    """How long after `demo ok` the boot at-speed check's line may come, in firmware
    seconds: the firmware's own time limit for it (`limits.atspeed_limit_ms`), plus
    `COMMAND_TIMEOUT_S` for the clock to start and the check to take the reset over."""
    if build.clock_hz == 0:
        return COMMAND_TIMEOUT_S  # the firmware reports at once that it did not run
    return atspeed_limit_ms(build.atspeed_clocks, build.clock_hz) / 1000 + COMMAND_TIMEOUT_S


def _match(
    picture: Picture, mode: Mode, span: bytes, clock_hz: int, build: DemoBuildResult
) -> FramebufferMatch:
    """The read-back against the reference, only when the board captured as the reference
    would be cut: a known mode with the same capture settings."""
    if mode.status != "ok":
        return readback.unusable(f"the board shows no known VGA mode: status={mode.status}")
    capture = readback.reference_capture(span, clock_hz, picture.width, picture.height)
    if capture is not None and (why := capture_difference(mode, capture)) is not None:
        return dataclasses.replace(readback.unusable(why), capture=capture)
    return readback.framebuffer_match(picture, span, clock_hz, build.prescreen_flagged)


# A release of the design's reset: the boot's (`source=enable`) or the runner's, at the end
# of a pass (no source).
_RELEASE = re.compile(rb"^state t_ms=(\d+) rst_n=1(?: source=\w+)?\r?$", re.MULTILINE)


def last_release_ms(received: bytes) -> int | None:
    """The `t_ms` of the last release line in what the console received, or None."""
    found = _RELEASE.findall(received)
    return int(found[-1]) if found else None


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
    read: readback.ReadTime | None = None  # when the framebuffer was read; None if it was not
    extended: Extension | None = None  # with run-demo --extend-reference


def _inconclusive(detail: str) -> Verdict:
    return Verdict("inconclusive", None, detail)


def _boot_said(check: BootCheck) -> str:
    if check.status == "ok":
        return f"clocks={check.clocks} status=ok crc=0x{check.crc:08x}"
    return f"clocks={check.clocks} status=not_run ({check.reason})"


def _atspeed_verdict(
    check: BootCheck,
    n: int,
    crc: int | None,
    error: str | None,
    span: bytes,
    build: DemoBuildResult,
) -> Verdict:
    """The at-speed verdict from the boot line (`check`) and the `atspeed N` answer (`crc`,
    or the `error` message): `compare_crc` only when both say the same CRC of N clocks."""
    answer = f"crc=0x{crc:08x}" if crc is not None else f"error ({error})"
    both = f"the boot line says {_boot_said(check)}; atspeed {n} answered {answer}"
    if check.clocks != n:
        return _inconclusive(f"the boot check ran another N: {both}")
    if check.status == "ok" and crc is not None:
        if crc != check.crc:
            return _inconclusive(f"the boot line and the answer disagree: {both}")
        return compare_crc(crc, span, build.prescreen_flagged)
    if check.status == "not_run" and crc is None:
        if error != check.reason:
            return _inconclusive(f"the boot line and the answer disagree: {both}")
        return _inconclusive(f"the boot at-speed check did not run: {check.reason}")
    return _inconclusive(f"the boot line and the answer disagree: {both}")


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
        boot = console.wait_boot(BOOT_TIMEOUT_S, boot_check_wait_s(build))
        if boot.project != build.project:
            raise ConsoleError(f"the board runs {boot.project}, the build is {build.project}")
        sevenseg = console.seg(COMMAND_TIMEOUT_S)
        state = console.state(COMMAND_TIMEOUT_S)
        mode = None
        crc = None
        png = None
        read = None
        if not boot.ok:
            why = f"the firmware refused demo.json at boot: {'; '.join(boot.errors)}"
            atspeed = _inconclusive(why)
            match = readback.unusable(f"the project is held off: {why}")
        elif build.clock_hz == 0:
            mode = console.mode(COMMAND_TIMEOUT_S)
            why = "clock_hz is 0: the project clock is stopped"
            atspeed = _inconclusive(f"no at-speed check: {why}")
            match = readback.unusable(f"no picture to compare: {why}")
        else:
            mode = wait_mode(console, MODE_WAIT_S)
            if build.atspeed_clocks != n:
                atspeed = _inconclusive(
                    f"the build's boot at-speed check ran {build.atspeed_clocks} clocks; "
                    f"the reference has {n}"
                )
            else:
                try:
                    crc = console.atspeed(n, COMMAND_TIMEOUT_S)
                except CommandError as e:
                    atspeed = _atspeed_verdict(boot.check, n, None, e.message, span, build)
                except ConsoleError as e:
                    atspeed = _inconclusive(f"the at-speed check gave no CRC: {e}")
                else:
                    atspeed = _atspeed_verdict(boot.check, n, crc, None, span, build)
            # The read's time: `state` just before `fb`, and the wall time to the block.
            asked = time.monotonic()
            before = console.state(COMMAND_TIMEOUT_S)
            release_ms = last_release_ms(bytes(console.received))
            try:
                picture = console.fb(fb_timeout_s(boot.fb_width, boot.fb_height))
            except (ConsoleError, BlockError) as e:
                match = readback.unusable(f"no usable framebuffer: {e}")
            else:
                if release_ms is None:
                    raise ConsoleError("no release line (`state ... rst_n=1`) before the read")
                read = readback.ReadTime(release_ms, before.t_ms, console.block_at - asked)
                if (picture.width, picture.height) != (boot.fb_width, boot.fb_height):
                    match = readback.unusable(
                        f"the block is {picture.width}x{picture.height}, the build's "
                        f"framebuffer {boot.fb_width}x{boot.fb_height}"
                    )
                else:
                    png = readback.write_png(picture, out_dir / PNG_NAME)
                    match = _match(picture, mode, span, reference.clock_hz, build)
                    match = readback.timed_match(match, read, build.achieved_clock_hz, n)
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
        read=read,
    )


def describe_error_pattern(pattern: int) -> str:
    """`0x79 (segments a, d, e, f, g)`: the pattern and its lit segments."""
    lit = [s for i, s in enumerate(SEGMENTS) if pattern >> i & 1]
    return f"0x{pattern:02x} (segments {', '.join(lit) or 'none'})"
