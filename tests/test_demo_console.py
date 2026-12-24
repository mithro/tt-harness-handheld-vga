# SPDX-License-Identifier: Apache-2.0
"""The host side of a demo run (`tt_harness.host.demo_console`): the console protocol against a
fake firmware, the at-speed and framebuffer verdicts, the run on a fake board host, and the
`run-demo` sub-command. No board, no tools.

`FakeFirmware` answers the console commands the way `firmware/main.c` does
(`docs/registers.md`, "Console commands"): every command is echoed as `> <command>`, then its
answer lines, then `ok` or `error msg=...`; lines of the firmware's own (state, clock, mode)
may come before the echo.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import zlib
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path

import pytest
from board_fakes import BANNER, UART, FakeHost, probe, terminal
from test_readback import CLOCK_HZ, _dump, _readback_of

from tt_harness import cli, demo_build, verdict
from tt_harness.demo.validate import gamepad_bits
from tt_harness.host import board_host, broker, demo_console, longmatch, readback, run
from tt_harness.host.demo_console import Console, ConsoleError
from tt_harness.host.readback import Picture
from tt_harness.soc import limits

ID = "tt07/tt_um_tinytapeout_dvd_screensaver"
DUMP = _dump(4)
CLOCKS = len(DUMP)  # N of the boot at-speed check: the whole reference
BOARD = run.Board(host="ps1.fpgas.online", port=10722, uart=UART)
ERROR_PATTERN = 0x79

BOOT_HEAD = (
    f"boot project={ID} sys_hz=50000000 clock_hz=25175000 fb_width=320 fb_height=240 "
    "demo_json_bytes=130\n"
    "demo ok projects=1 steps=0\n"
)
BOOT_TAIL = (
    "state t_ms=0 entry=0 address=1 subtile=0\n"
    "state t_ms=0 ena=1\n"
    "state t_ms=0 clock_hz=25175000\n"
    "state t_ms=0 ui_in=0\n"
    "state t_ms=0 rst_n=1 source=enable\n"
)


def boot_ok(check: str) -> str:
    """The boot report of a build that accepted demo.json, with `check` (the boot at-speed
    check's line, and its `error msg=` line when it did not run) after `demo ok`."""
    return BOOT_HEAD + check + BOOT_TAIL


def check_ok(samples: bytes, crc: int | None = None) -> str:
    """The boot check's line for N = len(samples) (the reference's clocks)."""
    crc = zlib.crc32(samples) if crc is None else crc
    return f"atspeed t_ms=4 clocks={len(samples)} status=ok crc=0x{crc:08x}\n"


BOOT_REFUSED = (
    f"boot project={ID} sys_hz=50000000 clock_hz=25175000 fb_width=320 fb_height=240 "
    "demo_json_bytes=130\n"
    "demo error count=2\n"
    'error msg=projects[0]: unknown field "colour"\n'
    "error msg=line one\\nline two \\\\ \\x01\n"
    f"error display sevenseg_error={ERROR_PATTERN} ena=0 rst_n=0 clock_enable=0 ui_in=0\n"
)
MODE_OK = (
    "mode t_ms=120 status=ok name=640x480@60 refresh_hz=59.9 divider=1 h_offset=144 "
    "v_offset=35 h_step=2 v_step=2 clocks_per_line=800 lines_per_frame=525 hsync_width=96 "
    "vsync_lines=2 hsync_positive=1 vsync_positive=1"
)
NOISE = "clock t_ms=5 hz=25175000 achieved_num=25175000 achieved_den=1 locked=1 running=1\n"


class FakeFirmware:
    """A demo build's console: a `Transport` that answers as the firmware does."""

    def __init__(
        self,
        *,
        boot: str | None = None,
        samples: bytes = DUMP,
        crc: int | None = None,
        picture: Picture | None = None,
        fb_bytes: bytes | None = None,
        sevenseg_error: int = 0,
        errors: dict[str, str] | None = None,
        noise: str = NOISE,
        modes_before: tuple[str, ...] = (),
        state_ms: int = 200,
    ) -> None:
        if boot is None:  # the firmware's boot check gave the CRC `atspeed` answers
            boot = boot_ok(check_ok(samples, crc))
        self.out = bytearray(boot.encode())
        self.pending = bytearray()
        self.samples = samples
        self.crc = crc
        if picture is None:
            picture = _readback_of(samples, 1)
        self.fb_bytes = readback.encode_block(picture) if fb_bytes is None else fb_bytes
        self.sevenseg_error = sevenseg_error
        self.errors = errors or {}
        self.noise = noise
        self.modes_before = list(modes_before)  # `mode` lines answered before MODE_OK
        self.state_ms = state_ms  # the `t_ms` of every `state` answer (the release is at 0)
        self.commands: list[str] = []

    def write(self, data: bytes) -> None:
        self.pending += data
        while b"\n" in self.pending:
            raw, _, rest = bytes(self.pending).partition(b"\n")
            self.pending = bytearray(rest)
            command = raw.decode()
            self.commands.append(command)
            self.out += self.noise.encode() + b"> " + raw + b"\n" + self.answer(command)

    def read(self, timeout_s: float) -> bytes:
        # Everything queued at once: b"" means the time passed with nothing (the contract).
        data, self.out = bytes(self.out), bytearray()
        return data

    def answer(self, command: str) -> bytes:
        word = command.split()[0]
        if word in self.errors:
            return f"error msg={self.errors[word]}\n".encode()
        if word == "atspeed":
            n = int(command.split()[1])
            crc = zlib.crc32(self.samples[:n]) if self.crc is None else self.crc
            return f"atspeed clocks={n} crc=0x{crc:08x}\nok\n".encode()
        if word == "mode":
            line = self.modes_before.pop(0) if self.modes_before else MODE_OK
            return (line + "\nok\n").encode()
        if word == "seg":
            return (
                "seg a=255 b=0 c=12 d=0 e=0 f=0 g=128 dp=1 "
                f"sevenseg_error={self.sevenseg_error}\nok\n"
            ).encode()
        if word == "state":
            return (
                f"state t_ms={self.state_ms} ena=1 rst_n=1 clock_enable=1 ui_in=0 "
                "gamepad_enable=0 gamepad=0xffffff locked=1 running=1\nok\n"
            ).encode()
        if word == "press":
            word24, ms = command.split()[1:]
            return f"press gamepad={word24} ms={ms} until_ms={200 + int(ms)}\nok\n".encode()
        if word == "fb":
            return self.fb_bytes + b"ok\n"
        return b"error msg=unknown command\n"


def reference(samples: bytes = DUMP) -> verdict.Reference:
    return verdict.Reference(
        clocks=len(samples),
        reset_clocks=10,
        ui_in=0,
        uio_in=0,
        clock_hz=CLOCK_HZ,
        samples=samples,
        path=Path("/ref") / ID / "ideal" / "reference.json",
        sha256=hashlib.sha256(samples).hexdigest(),
        repo="https://github.com/TinyTapeout/tt07-dvd-screensaver",
        commit="3c59c2f366595854edc1f8a9477f8304e6eaf832",
    )


def build_result(tmp_path: Path, flagged: bool = False) -> demo_build.DemoBuildResult:
    bit = tmp_path / "arty_demo.bit"
    bit.write_bytes(b"demo bits")
    return demo_build.DemoBuildResult(
        bitstream=bit,
        board="arty",
        toolchain="vivado",
        part="xc7a35ticsg324-1L",
        project=ID,
        clock_hz=CLOCK_HZ,
        achieved_clock_hz=Fraction(CLOCK_HZ),
        timing={},
        feedback_source="CLKFBOUT2IN",
        input_drivers=(),
        crossings={},
        resources={},
        log=tmp_path / "build.log",
        prescreen_flagged=flagged,
        atspeed_clocks=CLOCKS,
    )


def checks(tmp_path: Path, fw: FakeFirmware, flagged: bool = False, samples: bytes = DUMP):
    return demo_console.run_checks(
        Console(fw, time_scale=1.0),
        build_result(tmp_path, flagged),
        reference(samples),
        tmp_path / "run",
    )


# Step 1 ------------------------------------------------------------------------------------


def test_atspeed_exact_and_mismatch(tmp_path: Path) -> None:
    fw = FakeFirmware()
    result = checks(tmp_path, fw)
    assert result.atspeed.kind == "exact"
    assert result.atspeed_clocks == len(DUMP)
    assert result.atspeed_crc == result.reference_crc == zlib.crc32(DUMP)
    assert f"atspeed {len(DUMP)}" in fw.commands

    wrong = zlib.crc32(DUMP) ^ 0x80
    result = checks(tmp_path, FakeFirmware(crc=wrong))
    assert result.atspeed.kind == "mismatch"
    assert result.atspeed.first_diff_clock is None  # a CRC does not say where
    assert f"0x{wrong:08x}" in result.atspeed.detail
    assert f"0x{zlib.crc32(DUMP):08x}" in result.atspeed.detail


def test_truncated_framebuffer_is_inconclusive(tmp_path: Path) -> None:
    block = readback.encode_block(_readback_of(DUMP, 1))
    result = checks(tmp_path, FakeFirmware(fb_bytes=block[: len(block) // 2]))
    assert result.framebuffer is None
    assert result.framebuffer_match.verdict.kind == "inconclusive"
    assert "truncated" in result.framebuffer_match.verdict.detail
    assert result.atspeed.kind == "exact", "the at-speed check came before and is unaffected"


def test_bad_crc_is_inconclusive(tmp_path: Path) -> None:
    block = bytearray(readback.encode_block(_readback_of(DUMP, 1)))
    block[500] ^= 0x01
    result = checks(tmp_path, FakeFirmware(fb_bytes=bytes(block)))
    assert result.framebuffer is None
    assert result.framebuffer_match.verdict.kind == "inconclusive"
    assert "CRC" in result.framebuffer_match.verdict.detail


def test_readback_matches_reference_frame(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware(picture=_readback_of(DUMP, 2)))
    match = result.framebuffer_match
    assert match.verdict.kind == "exact"
    assert (match.frame, match.differing_pixels, match.compared_pixels) == (2, 0, 320 * 240)
    assert result.framebuffer == tmp_path / "run" / "framebuffer.png"
    assert result.framebuffer.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert (tmp_path / "run" / "reference-frame.png").is_file()


# the read's time: inside the reference's span or after it ------------------------------------

LATER = _dump(16)  # the design's picture well after DUMP's span (3 whole frames)


def _later_frame() -> Picture:
    return _readback_of(LATER, 10)  # in no frame of DUMP


def test_a_read_inside_the_span_that_matches_a_frame_is_exact(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware(picture=_readback_of(DUMP, 1), state_ms=0))
    assert result.framebuffer_match.verdict.kind == "exact"
    assert result.read.release_ms == 0 and result.read.state_ms == 0
    assert result.read.latest_clocks(CLOCK_HZ) <= CLOCKS


def test_a_read_inside_the_span_that_matches_no_frame_is_a_mismatch(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware(picture=_later_frame(), state_ms=0))
    match = result.framebuffer_match
    assert match.verdict.kind == "mismatch", match.verdict.detail
    assert result.read.latest_clocks(CLOCK_HZ) <= CLOCKS


def test_a_read_after_the_span_that_matches_no_frame_is_outside_reference(
    tmp_path: Path,
) -> None:
    fw = FakeFirmware(picture=_later_frame(), state_ms=200)
    result = checks(tmp_path, fw)
    match = result.framebuffer_match
    assert match.verdict.kind == "outside_reference"
    assert "after the reference's span" in match.verdict.detail
    assert f"spans {CLOCKS}" in match.verdict.detail
    assert result.read.latest_clocks(CLOCK_HZ) > CLOCKS
    assert fw.commands[-2:] == ["state", "fb"], "the read's time is asked just before it"
    # A flagged design's mismatch after the span is not nondeterministic either.
    flagged = checks(tmp_path, FakeFirmware(picture=_later_frame()), flagged=True)
    assert flagged.framebuffer_match.verdict.kind == "outside_reference"
    # ... and an exact read stays exact wherever it was taken.
    still = checks(tmp_path, FakeFirmware(picture=_readback_of(DUMP, 2), state_ms=5000))
    assert still.framebuffer_match.verdict.kind == "exact"


def test_the_release_is_the_last_rst_n_1_line_before_the_read() -> None:
    received = (
        b"state t_ms=0 rst_n=1 source=enable\r\n"
        b"state t_ms=60000 rst_n=0\n"
        b"state t_ms=60002 rst_n=1\n"
        b"state t_ms=60003 gamepad=0xffffff\n"
    )
    assert demo_console.last_release_ms(received) == 60002
    assert demo_console.last_release_ms(b"state t_ms=5 rst_n=0\n") is None


def test_the_read_s_latest_clock_is_an_upper_bound() -> None:
    read = readback.ReadTime(release_ms=10, state_ms=110, wall_s=0.25)
    # 101 ms (the two millisecond counts) and 250 ms, at 1 MHz
    assert read.latest_clocks(1_000_000) == 351_000
    assert read.latest_clocks(Fraction(7_200_000_000, 143)) == -(-351 * 7_200_000_000 // 143_000)


def test_cli_run_demo_outside_reference_exits_0_and_says_why(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(picture=_later_frame()))
    assert cli.main(argv) == 0
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert doc["framebuffer"]["verdict"] == "outside_reference"
    assert doc["framebuffer"]["read"]["state_ms"] == 200
    assert doc["framebuffer"]["extended"] is None
    assert "framebuffer: outside_reference: the read may lie after the reference's span" in err


def test_cli_run_demo_inside_span_mismatch_exits_1(tmp_path: Path, monkeypatch, capsys) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(picture=_later_frame(), state_ms=0))
    assert cli.main(argv) == 1
    assert json.loads(capsys.readouterr().out)["framebuffer"]["verdict"] == "mismatch"


def _fake_simulate(monkeypatch, samples: bytes, calls: list) -> None:
    def simulate(sources, clocks, out_dir, reset_clocks=10):
        calls.append((clocks, reset_clocks))
        out_dir.mkdir(parents=True, exist_ok=True)
        dump = out_dir / "uo_out.bin"
        dump.write_bytes(samples[:clocks])
        return dump

    monkeypatch.setattr(longmatch.reference, "simulate", simulate)


def test_cli_run_demo_extend_reference_matches_the_later_frame(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(picture=_later_frame()))
    calls: list = []
    _fake_simulate(monkeypatch, LATER, calls)
    assert cli.main([*argv, "--extend-reference"]) == 0
    doc = json.loads(capsys.readouterr().out)
    fb = doc["framebuffer"]
    assert fb["verdict"] == "exact", fb["detail"]
    assert fb["frame"] == 10
    latest = fb["extended"]["simulated_clocks"]
    assert calls == [(latest, 10)]
    assert latest >= 200 * CLOCK_HZ // 1000 > CLOCKS  # up to the read's time
    assert fb["extended"]["prefix_equals_shared_reference"] is True
    assert not list((tmp_path / "out").rglob("uo_out.bin")), "the dump is deleted"


def test_extend_reference_refuses_a_simulation_that_is_not_the_reference_s(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list = []
    other = bytearray(LATER)
    other[100] ^= 0x01
    _fake_simulate(monkeypatch, bytes(other), calls)
    found = longmatch.extend_reference(
        _later_frame(), None, reference(), len(LATER), False, tmp_path / "sim"
    )
    assert found.prefix_equal is False
    assert found.match.verdict.kind == "inconclusive"
    assert "not the shared reference's" in found.match.verdict.detail


def test_extend_reference_leaves_other_verdicts_alone(tmp_path: Path, monkeypatch) -> None:
    result = checks(tmp_path, FakeFirmware(picture=_later_frame(), state_ms=0))
    monkeypatch.setattr(longmatch, "extend_reference", lambda *a: pytest.fail("simulated"))
    assert longmatch.extend(result, None, reference(), False, CLOCK_HZ) is result


def test_flagged_design_mismatch_is_nondeterministic(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware(crc=1), flagged=True)
    assert result.atspeed.kind == "nondeterministic"
    assert "pre-screen flagged" in result.atspeed.detail
    result = checks(tmp_path, FakeFirmware(), flagged=True)
    assert result.atspeed.kind == "exact", "a flagged design that matches is exact"


# the protocol --------------------------------------------------------------------------------


def test_the_mode_seg_and_state_answers_are_read(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware())
    assert result.mode == demo_console.Mode(
        t_ms=120,
        status="ok",
        name="640x480@60",
        refresh_decihz=599,
        divider=1,
        h_offset=144,
        v_offset=35,
        h_step=2,
        v_step=2,
        clocks_per_line=800,
        lines_per_frame=525,
        hsync_width=96,
        vsync_lines=2,
        hsync_positive=True,
        vsync_positive=True,
    )
    assert result.sevenseg == demo_console.SevenSeg(duty=(255, 0, 12, 0, 0, 0, 128, 1), error=0)
    assert result.state == demo_console.SlotState(
        t_ms=200,
        ena=1,
        rst_n=1,
        clock_enable=1,
        ui_in=0,
        gamepad_enable=0,
        gamepad=0xFFFFFF,
        locked=1,
        running=1,
    )
    assert result.boot.ok and result.boot.fb_width == 320 and result.boot.errors == ()


def test_lines_before_the_echo_are_the_firmware_s_own(tmp_path: Path) -> None:
    noise = NOISE + "state t_ms=7 ui_in=3\nmode t_ms=9 status=no_signal\nok\nerror msg=old\n"
    result = checks(tmp_path, FakeFirmware(noise=noise))
    assert result.atspeed.kind == "exact"
    assert result.framebuffer_match.verdict.kind == "exact"
    log = result.console_log.read_bytes()  # the framebuffer block is in it: bytes
    assert b"> atspeed" in log and b"state t_ms=7 ui_in=3" in log


def test_an_error_answer_makes_the_atspeed_check_inconclusive(tmp_path: Path) -> None:
    fw = FakeFirmware(errors={"atspeed": "the project clock is not running"})
    result = checks(tmp_path, fw)
    assert result.atspeed.kind == "inconclusive"
    assert result.atspeed_crc is None
    assert "the project clock is not running" in result.atspeed.detail


def test_an_error_answer_to_fb_is_inconclusive(tmp_path: Path) -> None:
    fw = FakeFirmware(errors={"fb": "no frame ended within 200 ms"})
    result = checks(tmp_path, fw)
    assert result.framebuffer is None
    assert result.framebuffer_match.verdict.kind == "inconclusive"
    assert "no frame ended within 200 ms" in result.framebuffer_match.verdict.detail


def test_an_unanswered_command_is_a_console_error() -> None:
    class Silent(FakeFirmware):
        def answer(self, command: str) -> bytes:
            return b""

    console = Console(Silent(), time_scale=1.0)
    console.wait_boot(1.0, 1.0)
    with pytest.raises(ConsoleError, match="no answer"):
        console.seg(0.5)


def test_a_refused_demo_shows_sevenseg_error_and_runs_nothing(tmp_path: Path) -> None:
    fw = FakeFirmware(boot=BOOT_REFUSED, sevenseg_error=ERROR_PATTERN)
    result = checks(tmp_path, fw)
    assert not result.boot.ok
    assert result.boot.errors == (
        'projects[0]: unknown field "colour"',
        "line one\nline two \\ \x01",
    )
    assert result.sevenseg.error == ERROR_PATTERN
    assert result.atspeed.kind == "inconclusive"
    assert "refused demo.json" in result.atspeed.detail
    assert result.framebuffer_match.verdict.kind == "inconclusive"
    assert not any(c.split()[0] in ("atspeed", "fb") for c in fw.commands)


def test_press_sends_the_gamepad_word(tmp_path: Path) -> None:
    fw = FakeFirmware()
    console = Console(fw, time_scale=1.0)
    console.wait_boot(1.0, 1.0)
    pressed = console.press((("a", "start"),), 250, 1.0)
    word = gamepad_bits((("a", "start"),))
    assert fw.commands == [f"press 0x{word:06x} 250"]
    assert pressed == demo_console.Press(gamepad=word, ms=250, until_ms=450)
    with pytest.raises(ValueError, match="ms"):
        console.press((("a",),), 0, 1.0)


def test_fb_reads_the_block_whatever_bytes_it_holds() -> None:
    # Pixel values 10 and 13 are "\n" and "\r": the block is read by length, not by line.
    pic = Picture(320, 240, bytes([10, 13, 0, 63] * (320 * 240 // 4)))
    console = Console(FakeFirmware(picture=pic), time_scale=1.0)
    console.wait_boot(1.0, 1.0)
    assert console.fb(1.0) == pic


# the run on a board host --------------------------------------------------------------------


class FakeDuplex:
    def __init__(self, host: DemoHost, argv: list[str]) -> None:
        self.host, self.argv = host, argv
        self.started = False
        self.closed = False

    def write(self, data: bytes) -> None:
        assert self.host.loaded, "nothing is sent before the bitstream is loaded"
        self.host.firmware.write(data)

    def read(self, timeout_s: float) -> bytes:
        if not self.started:
            self.started = True
            self.host.events.append(("expect", "listening"))
            listening = {"uart": UART, "baud": 115200, "stale_bytes": 0, "pid": self.host.relay_pid}
            return BANNER + f"TTHR listening {json.dumps(listening)}\n".encode()
        return self.host.firmware.read(timeout_s) if self.host.loaded else b""

    def close(self) -> None:
        self.host.events.append(("close",))
        self.closed = True
        self.host.relay_closed()


class DemoHost(FakeHost):
    def __init__(self, firmware: FakeFirmware, **kw) -> None:
        super().__init__(**kw)
        self.firmware = firmware

    def duplex(self, argv):
        argv = list(argv)
        self.events.append(("duplex", argv))
        self.relay_started()
        return FakeDuplex(self, argv)


def test_run_demo_loads_after_the_console_listens_and_cleans_up(tmp_path: Path) -> None:
    host = DemoHost(FakeFirmware())
    result = run.run_demo(
        build_result(tmp_path), BOARD, reference(), out_dir=tmp_path / "run", runner=host
    )
    assert result.atspeed.kind == "exact"
    assert result.framebuffer_match.verdict.kind == "exact"
    console = next(e[1] for e in host.events if e[0] == "duplex")
    assert console[1].endswith("/board_host.py") and console[2] == "console"
    assert console[console.index("--baud") + 1] == "115200"
    kinds = [e[0] for e in host.events]
    assert kinds.index("duplex") < host.index("listening") < host.index("openFPGALoader")
    assert ("close",) in host.events
    assert host.dirs == set(), "the remote directory is removed"
    assert host.files == {}


def test_a_demo_session_keeps_the_console_open_for_more_commands(tmp_path: Path) -> None:
    # The pool run's gamepad check: run_checks, then more commands on the same load.
    host = DemoHost(FakeFirmware())
    with run.demo_session(build_result(tmp_path), BOARD, runner=host) as console:
        result = demo_console.run_checks(console, build_result(tmp_path), reference(), tmp_path)
        assert result.atspeed.kind == "exact"
        pressed = console.press((("a",),), 250, 1.0)
        assert pressed.gamepad == gamepad_bits((("a",),))
        assert ("close",) not in host.events
    assert host.events.count(("close",)) == 1
    assert sum(1 for e in host.events if e[0] == "run" and "openFPGALoader" in e[1]) <= 1
    assert host.dirs == set() and host.files == {}


def test_a_demo_session_cleans_up_when_its_body_fails(tmp_path: Path) -> None:
    host = DemoHost(FakeFirmware())
    with (
        pytest.raises(RuntimeError, match="body"),
        run.demo_session(build_result(tmp_path), BOARD, runner=host),
    ):
        raise RuntimeError("body failed")
    assert ("close",) in host.events and host.dirs == set()


def _session_ends(host: DemoHost, tmp_path: Path) -> None:
    with run.demo_session(build_result(tmp_path), BOARD, runner=host):
        pass


def test_a_session_ends_only_once_its_relay_has_exited_and_the_uart_is_free(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(run.time, "sleep", lambda s: None)
    # The relay is still running for three checks after its session closed it, holding
    # the UART: the session waits, it does not end with our own relay on the UART.
    host = DemoHost(FakeFirmware())
    host.relay_lingers, host.relay_holds_uart = 3, True
    _session_ends(host, tmp_path)
    assert not host.relay_alive
    checks = [e for e in host.events if e[0] == "run" and e[1][0] == "kill"]
    assert [c[1] for c in checks] == [["kill", "-0", "4242"]] * 4  # alive x3, then gone
    # The next load's activity check therefore sees no process of ours: not busy.
    assert not run.board_activity(BOARD, host).busy


def test_a_relay_that_does_not_exit_is_stopped_then_reported(tmp_path: Path, monkeypatch) -> None:
    clock = iter(range(10_000))
    monkeypatch.setattr(run.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(run.time, "sleep", lambda s: None)
    host = DemoHost(FakeFirmware())
    host.relay_lingers = None  # until it is killed
    _session_ends(host, tmp_path)
    assert ("run", ["kill", "4242"]) in host.events and not host.relay_alive

    host = DemoHost(FakeFirmware())
    host.relay_lingers = None
    real_run = host.run

    def deaf(argv, **kw):  # a relay that ignores SIGTERM
        if list(argv)[:1] == ["kill"] and list(argv)[1] != "-0":
            host.events.append(("run", list(argv)))
            return run.Result(0, b"", b"")
        return real_run(argv, **kw)

    host.run = deaf
    with pytest.raises(run.RunError, match=r"our console relay \(pid 4242\) .* did not exit"):
        _session_ends(host, tmp_path)


def test_a_relay_line_without_a_pid_is_refused(tmp_path: Path) -> None:
    host = DemoHost(FakeFirmware())
    host.relay_pid = "4242"  # not a number
    with pytest.raises(run.RunError, match="no pid"):
        _session_ends(host, tmp_path)
    assert host.dirs == set()


def test_run_demo_refuses_a_busy_board(tmp_path: Path) -> None:
    host = DemoHost(FakeFirmware(), probe=probe(terminals=[terminal(30)]))
    with pytest.raises(run.BoardBusy):
        run.run_demo(
            build_result(tmp_path), BOARD, reference(), out_dir=tmp_path / "run", runner=host
        )
    assert not host.ran("mkdir") and not host.ran("openFPGALoader")


def test_the_board_host_console_relays_both_ways(tmp_path: Path) -> None:
    import os

    class Port:
        """A UART: what the board sends comes from a pipe; what is written is kept."""

        def __init__(self) -> None:
            self.r, self.w = os.pipe()
            self.written = bytearray()

        def fileno(self) -> int:
            return self.r

        @property
        def in_waiting(self) -> int:
            return 4096

        def read(self, n: int) -> bytes:
            return os.read(self.r, n)

        def write(self, data: bytes) -> int:
            self.written += data
            return len(data)

    port = Port()
    stdin_r, stdin_w = os.pipe()
    out = bytearray()
    os.write(port.w, b"boot project=x\n\x00\xff")
    os.write(stdin_w, b"seg\n")
    os.close(stdin_w)  # the host closes its end: the relay stops
    board_host.relay(port, stdin_r, out.extend, alive=lambda: True, poll_s=0.05)
    assert bytes(port.written) == b"seg\n"
    assert bytes(out) == b"boot project=x\n\x00\xff"


def test_the_board_host_console_stops_when_its_directory_goes(tmp_path: Path) -> None:
    import os

    stdin_r, _stdin_w = os.pipe()
    port_r, _port_w = os.pipe()

    class Port:
        def fileno(self) -> int:
            return port_r

        in_waiting = 0

        def read(self, n: int) -> bytes:
            return os.read(port_r, n)

        def write(self, data: bytes) -> int:
            return len(data)

    calls = []

    def alive() -> bool:
        calls.append(1)
        return len(calls) < 3

    board_host.relay(Port(), stdin_r, bytearray().extend, alive=alive, poll_s=0.01)
    assert len(calls) == 3


# the sub-command -----------------------------------------------------------------------------


class FakeBroker:
    """The broker's CLI (`broker.broker_cli`): a claim of the board asked for, until an hour
    from now, idle; `events` (shared with the board host's, when given) records each call.
    Never the real broker."""

    def __init__(self, events: list, *, refuse: bool = False, release_fails: bool = False):
        self.events = events
        self.refuse = refuse
        self.release_fails = release_fails

    def __call__(self, args: list[str]) -> dict:
        self.events.append(("broker", args[0]))
        if args[0] == "claim":
            if self.refuse:
                raise broker.BrokerError("the broker refused claim (status 1): in use")
            expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            return {
                "claim_id": "c-7",
                "board": args[1],
                "expires": expires,
                "in_use": {"verdict": "idle"},
            }
        if self.release_fails:
            raise broker.BrokerError("the broker refused release (status 1): boom")
        return {"released": args[1]}


def _cli_env(tmp_path: Path, monkeypatch, firmware: FakeFirmware, **broker_kw):
    from test_cli_run_compare import MANIFEST

    monkeypatch.setenv("TT_VIDEOS_REPO", str(MANIFEST))
    monkeypatch.setattr(cli.verdict, "load_reference", lambda ref_dir, pid: reference())
    monkeypatch.setattr(cli.verdict, "check_matches", lambda ref, project, reset: None)
    monkeypatch.setattr(cli, "_fetch", lambda project, args: None)
    builds = []

    def fake_build(project_id, demo, board, toolchain, out_dir, *, atspeed_clocks, jobs, sources):
        builds.append((project_id, board, toolchain, atspeed_clocks))
        return build_result(tmp_path)

    monkeypatch.setattr(cli.demo_build, "build", fake_build)
    host = DemoHost(firmware)
    hosts = []

    def runner(board, known_hosts):
        hosts.append(board)
        return host

    monkeypatch.setattr(cli.hw, "SshRunner", runner)
    fake = FakeBroker(host.events, **broker_kw)
    monkeypatch.setattr(broker, "broker_cli", fake)
    demo = tmp_path / "demo.json"
    demo.write_text("{}")
    argv = [
        "run-demo",
        ID,
        "--demo",
        str(demo),
        "--board-id",
        "ps1:pi3",
        "--out-dir",
        str(tmp_path / "out"),
    ]
    _cli_env.host, _cli_env.hosts = host, hosts
    return argv, builds


def test_cli_run_demo_prints_the_verdicts(tmp_path: Path, monkeypatch, capsys) -> None:
    argv, builds = _cli_env(tmp_path, monkeypatch, FakeFirmware())
    assert cli.main(argv) == 0
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert builds == [(ID, "arty", "vivado", CLOCKS)]  # N is the reference's clocks
    assert doc["atspeed"]["verdict"] == "exact"
    assert doc["atspeed"]["crc"] == f"0x{zlib.crc32(DUMP):08x}"
    assert doc["framebuffer"]["verdict"] == "exact"
    assert doc["framebuffer"]["png"].endswith("framebuffer.png")
    assert doc["sevenseg"]["error"] == 0
    assert doc["mode"]["name"] == "640x480@60"
    assert "SEVENSEG" not in err
    assert f"run-demo: {ID}: built " in err


def test_cli_run_demo_claims_the_board_id_s_board_before_the_load_and_releases_it(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware())
    assert cli.main(argv) == 0
    host = _cli_env.host
    assert _cli_env.hosts == [
        run.Board(
            host=broker.BOARDS["ps1:pi3"].host, port=10322, uart=broker.BOARDS["ps1:pi3"].uart
        )
    ]
    claim = host.events.index(("broker", "claim"))
    release = host.events.index(("broker", "release"))
    assert claim < host.index("probe") < host.index("openFPGALoader")
    assert host.events.index(("close",)) < release == len(host.events) - 1
    err = capsys.readouterr().err
    assert "claimed ps1:pi3 until " in err and "(c-7)" in err and "released c-7" in err


def test_cli_run_demo_without_a_claim_loads_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(), refuse=True)
    assert cli.main(argv) == 2
    host = _cli_env.host
    assert ("broker", "claim") in host.events
    assert not any(e[0] == "start" or e[0] == "duplex" for e in host.events)
    assert not host.loaded
    err = capsys.readouterr().err
    assert "no claim of ps1:pi3, not loading" in err and "in use" in err


def test_cli_run_demo_releases_the_claim_when_the_run_fails(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware())

    def failed(*a, **k):
        raise run.RunError("the load failed")

    monkeypatch.setattr(cli.hw, "run_demo", failed)
    assert cli.main(argv) == 2
    assert [e for e in _cli_env.host.events if e[0] == "broker"] == [
        ("broker", "claim"),
        ("broker", "release"),
    ]
    assert "run: the load failed" in capsys.readouterr().err


def test_cli_run_demo_warns_loudly_when_the_release_fails(
    tmp_path: Path, monkeypatch, capfd
) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(), release_fails=True)
    assert cli.main(argv) == 0  # the verdicts stand; the claim expires with its minutes
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the claim c-7 was not released" in stream
        assert broker.release_command("c-7") in stream


def test_cli_run_demo_has_one_way_to_name_a_board() -> None:
    parser = cli.build_parser()
    for flag in ("--host", "--port", "--uart"):
        with pytest.raises(SystemExit):
            parser.parse_args(
                ["run-demo", ID, "--demo", "d.json", "--board-id", "ps1:pi3", flag, "x"]
            )


def test_the_claim_covers_the_load_s_worst_case(tmp_path: Path) -> None:
    built = build_result(tmp_path)
    worst = run.SESSION_WORST_S + demo_console.checks_worst_s(built, (320, 240))
    minutes = cli.claim_minutes(built, (320, 240))
    assert worst <= (minutes - 1) * 60 < worst + 60


def test_cli_run_demo_shows_sevenseg_error_loudly(tmp_path: Path, monkeypatch, capsys) -> None:
    fw = FakeFirmware(boot=BOOT_REFUSED, sevenseg_error=ERROR_PATTERN)
    argv, _ = _cli_env(tmp_path, monkeypatch, fw)
    assert cli.main(argv) == 2
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert doc["sevenseg"]["error"] == ERROR_PATTERN
    assert doc["boot"]["errors"][0] == 'projects[0]: unknown field "colour"'
    assert "SEVENSEG ERROR 0x79" in err
    assert "segments a, d, e, f, g" in err
    assert 'projects[0]: unknown field "colour"' in err


def test_cli_run_demo_mismatch_exits_1(tmp_path: Path, monkeypatch, capsys) -> None:
    argv, _ = _cli_env(tmp_path, monkeypatch, FakeFirmware(crc=5))
    assert cli.main(argv) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["atspeed"]["verdict"] == "mismatch"


def test_mode_is_asked_again_until_the_first_steady_measurement(tmp_path, monkeypatch) -> None:
    # The firmware's first `mode` line can come before the design's first frame
    # (`status=no_signal` at the release): run_checks asks again, and keeps the steady answer.
    monkeypatch.setattr(demo_console, "MODE_POLL_S", 0.0)
    fw = FakeFirmware(modes_before=("mode t_ms=1 status=pending", "mode t_ms=2 status=no_signal"))
    result = checks(tmp_path, fw)
    assert fw.commands.count("mode") == 3
    assert result.mode.status == "ok" and result.atspeed.kind == "exact"


def test_a_design_without_a_picture_stays_no_signal(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(demo_console, "MODE_POLL_S", 0.0)
    monkeypatch.setattr(demo_console, "MODE_WAIT_S", 0.05)
    fw = FakeFirmware(modes_before=("mode t_ms=2 status=no_signal",) * 1_000_000)
    result = checks(tmp_path, fw)
    assert result.mode.status == "no_signal"


# fix round 1 -------------------------------------------------------------------------------


def _build(tmp_path: Path, **changes) -> demo_build.DemoBuildResult:
    return dataclasses.replace(build_result(tmp_path), **changes)


def test_a_stopped_clock_makes_both_verdicts_inconclusive(tmp_path: Path) -> None:
    fw = FakeFirmware()
    result = demo_console.run_checks(
        Console(fw, time_scale=1.0),
        _build(tmp_path, clock_hz=0),
        reference(DUMP),
        tmp_path / "run",
    )
    for v in (result.atspeed, result.framebuffer_match.verdict):
        assert v.kind == "inconclusive" and "stopped" in v.detail
    assert not any(c.startswith(("atspeed", "fb")) for c in fw.commands)


def test_a_build_of_another_n_makes_the_atspeed_check_inconclusive(tmp_path: Path) -> None:
    fw = FakeFirmware()
    result = demo_console.run_checks(
        Console(fw, time_scale=1.0),
        _build(tmp_path, atspeed_clocks=CLOCKS - 1),
        reference(DUMP),
        tmp_path / "run",
    )
    assert result.atspeed.kind == "inconclusive"
    assert f"{CLOCKS - 1}" in result.atspeed.detail and f"{CLOCKS}" in result.atspeed.detail
    assert not any(c.startswith("atspeed") for c in fw.commands)


def test_a_board_capture_unlike_the_reference_makes_the_framebuffer_inconclusive(
    tmp_path: Path,
) -> None:
    other = MODE_OK.replace("v_offset=35", "v_offset=36")
    fw = FakeFirmware(modes_before=(other,) * 1000)
    result = checks(tmp_path, fw)
    v = result.framebuffer_match.verdict
    assert v.kind == "inconclusive"
    assert "v_offset=36" in v.detail and "v_offset=35" in v.detail
    assert result.framebuffer is not None  # the read-back is still kept as a PNG


def test_a_board_without_a_known_mode_makes_the_framebuffer_inconclusive(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(demo_console, "MODE_WAIT_S", 0.0)
    fw = FakeFirmware(modes_before=("mode t_ms=2 status=no_signal",) * 1000)
    result = checks(tmp_path, fw)
    v = result.framebuffer_match.verdict
    assert v.kind == "inconclusive" and "no_signal" in v.detail


def test_an_over_long_command_is_refused_before_it_is_sent() -> None:
    fw = FakeFirmware()
    console = Console(fw, time_scale=1.0)
    with pytest.raises(ValueError, match=f"at most {limits.COMMAND_MAX}"):
        console.command("x" * (limits.COMMAND_MAX + 1), 1.0)
    assert fw.commands == []


def test_wait_mode_spaces_its_polls_in_wall_time(monkeypatch) -> None:
    # In the simulation a firmware second is many wall seconds: the deadline is scaled, the
    # pause between polls is not (each poll is itself a UART round trip in firmware time).
    slept = []
    monkeypatch.setattr(demo_console.time, "sleep", slept.append)
    fw = FakeFirmware(modes_before=("mode t_ms=2 status=pending",) * 3)
    fw.out.clear()
    mode = demo_console.wait_mode(Console(fw, time_scale=400.0), 5.0)
    assert mode.status == "ok"
    assert slept == [demo_console.MODE_POLL_S] * 3


# fix round 2 -------------------------------------------------------------------------------


def test_the_boot_line_is_read_within_the_check_s_time_limit(tmp_path: Path) -> None:
    # A long N: the boot line may come up to atspeed_limit_ms after `demo ok`.
    n = 4_000_000_000
    build = _build(tmp_path, atspeed_clocks=n)
    want = limits.atspeed_limit_ms(n, CLOCK_HZ) / 1000 + demo_console.COMMAND_TIMEOUT_S
    assert demo_console.boot_check_wait_s(build) == want
    assert want > 150  # 4e9 clocks at 25.175 MHz is 159 s

    fw = FakeFirmware(boot=boot_ok(f"atspeed t_ms=158900 clocks={n} status=ok crc=0x00000001\n"))
    boot = Console(fw, time_scale=1.0).wait_boot(1.0, want)
    assert boot.check == demo_console.BootCheck(158900, n, "ok", 1, None)


# The 91 bytes the UART carried before the boot line on ps1:pi3, 2026-12-03 (the FPGA being
# configured), with no newline after them.
CONFIG_NOISE = bytes.fromhex(
    "e77b6b5b6c78804204a318eca204a28c6231e423678c6631e42310878b1b1b97b9e703996c179c40098423"
    "10e7636b1bde9c40c164a38c631974a318e39a0422388b1303d9def42d038b99c17098e31bc88c2d0b689c"
    "40f9f39bc1"
)


@pytest.mark.parametrize(
    "noise", [CONFIG_NOISE, CONFIG_NOISE[:40] + b"\n" + CONFIG_NOISE[40:]], ids=["one", "two"]
)
def test_the_boot_line_is_found_after_configuration_noise(tmp_path: Path, noise) -> None:
    assert len(CONFIG_NOISE) == 91 and b"\n" not in CONFIG_NOISE
    fw = FakeFirmware()
    fw.out[:0] = noise  # in one line with the boot line, or with a line of its own before
    result = checks(tmp_path, fw)
    assert result.boot.project == ID and result.boot.check.status == "ok"
    assert result.atspeed.kind == "exact"


def test_a_boot_line_that_never_comes_is_a_console_error() -> None:
    fw = FakeFirmware(boot=BOOT_HEAD)  # `demo ok` and then nothing
    with pytest.raises(ConsoleError, match="no boot at-speed report"):
        Console(fw, time_scale=1.0).wait_boot(1.0, 0.05)


def test_the_boot_line_and_the_answer_agree_exact(tmp_path: Path) -> None:
    result = checks(tmp_path, FakeFirmware())
    assert result.boot.check.status == "ok"
    assert result.atspeed.kind == "exact"


def test_a_boot_crc_unlike_the_answer_is_inconclusive_with_both(tmp_path: Path) -> None:
    fw = FakeFirmware(boot=boot_ok(check_ok(DUMP, crc=0x12345678)))
    result = checks(tmp_path, fw)
    v = result.atspeed
    assert v.kind == "inconclusive" and "disagree" in v.detail
    assert "crc=0x12345678" in v.detail and f"crc=0x{zlib.crc32(DUMP):08x}" in v.detail


def test_a_boot_check_that_did_not_run_is_inconclusive_with_its_reason(tmp_path: Path) -> None:
    why = "no at-speed check: project has run since configuration"
    line = f"atspeed t_ms=1 clocks={CLOCKS} status=not_run\nerror msg={why}\n"
    fw = FakeFirmware(boot=boot_ok(line), errors={"atspeed": why})
    result = checks(tmp_path, fw)
    assert result.boot.check == demo_console.BootCheck(1, CLOCKS, "not_run", None, why)
    v = result.atspeed
    assert v.kind == "inconclusive" and v.detail == f"the boot at-speed check did not run: {why}"


def test_a_not_run_boot_line_against_a_crc_answer_is_inconclusive(tmp_path: Path) -> None:
    line = f"atspeed t_ms=1 clocks={CLOCKS} status=not_run\nerror msg=it did not finish\n"
    result = checks(tmp_path, FakeFirmware(boot=boot_ok(line)))
    v = result.atspeed
    assert v.kind == "inconclusive" and "disagree" in v.detail
    assert "it did not finish" in v.detail and "answered crc=0x" in v.detail


def test_another_reason_in_the_answer_is_inconclusive_with_both(tmp_path: Path) -> None:
    line = f"atspeed t_ms=1 clocks={CLOCKS} status=not_run\nerror msg=reason one\n"
    fw = FakeFirmware(boot=boot_ok(line), errors={"atspeed": "reason two"})
    v = checks(tmp_path, fw).atspeed
    assert v.kind == "inconclusive" and "reason one" in v.detail and "reason two" in v.detail
