# SPDX-License-Identifier: Apache-2.0
"""The console protocol end to end: the firmware on the whole SoC in Verilator
(`tt_harness.soc.sim.start`), the host's `tt_harness.host.demo_console.Console` writing
commands to its UART input and reading the answers.

The design is `tt07/tt_um_tinytapeout_dvd_screensaver` with one line added to its copy
(`_reset_prev_y`): `prev_y <= 0` under `rst_n`. The original never resets `prev_y`, so after
a reset it holds the `pix_y` of the clock before the reset, and unless that was line 0 the
logo moves one step at the first clock: the outputs after a reset depend on when the reset
came, and an at-speed check started after the design has run differs from the reference
(which starts at power-up, `prev_y` 0). With the line the design behaves as the reference
from any reset, so the tests check the harness, not the timing of the reset.

- `test_sim_console_atspeed_crc_equals_the_reference`: `tt07/tt_um_tinytapeout_dvd_screensaver`
  boots; `seg`, `state` and `mode` answer (640x480@60 once the firmware has classified it);
  `atspeed N` answers with the CRC-32 of the first N bytes of the shared reference, so
  `compare_crc` gives `exact`; the design is put through a reset pulse afterwards and keeps
  running; a second check gives the same CRC; `press` on a design without the gamepad Pmod and
  an unknown command are refused with `error msg=...` and the console goes on.

- `test_sim_run_checks_whole_path_with_the_framebuffer` (slow): `run_checks` over the simulated
  console: the at-speed check over the reference's whole span is `exact`, and the framebuffer
  block arrives whole (its CRC-32, computed bit by bit in the firmware, checks) and is matched
  against the reference's 13 frames. The match is not `exact` here: the simulation slot
  (`ProjectSlot(sim_clock=True)`) does not apply `clock_enable`, so the project clock keeps
  running while the block is sent, and the moving logo is read back sheared and squashed (one
  row every 28 ms of a 6.7 s transfer). On a board `clock_enable` stops the clock first.

The first test does not run `fb`: its 76 813 bytes take 6.7 s of simulated time at
115200 baud (over 300 million system cycles). Its block format and the host's decoder are
tested without the SoC in `tests/test_readback.py` and `tests/test_demo_console.py`.
"""

from __future__ import annotations

import dataclasses
import shutil
import zlib
from pathlib import Path

import pytest
from source_cache import load_or_skip
from test_demo_console import build_result
from test_firmware_sim import DVD, demo

from tt_harness import tools, verdict
from tt_harness.fetch import Sources
from tt_harness.host import demo_console
from tt_harness.soc import firmware, sim

N = 100_000  # project clocks: about 4 ms at 25.175 MHz
# Wall seconds per simulated second, with room: this simulation ran 120 ms in about 10 s.
SIM_SLOWDOWN = 400.0

pytestmark = [
    pytest.mark.toolchain,
    pytest.mark.xdist_group("work-sources"),  # fetches into the shared work/sources cache
    pytest.mark.skipif(tools.find("verilator") is None, reason="verilator not installed"),
    pytest.mark.skipif(
        not (firmware.RISCV_GCC / f"{firmware.GCC_TRIPLE}-gcc").is_file(), reason="no RISC-V GCC"
    ),
]


def _reference(project_id: str) -> verdict.Reference:
    ref_dir = verdict.default_reference_dir()
    if not ref_dir.is_dir():
        pytest.skip(f"no shared reference directory {ref_dir} (set TT_REFERENCE_DIR)")
    ref_file = verdict.reference_path(ref_dir, project_id)
    assert ref_file.is_file(), f"no shared reference for {project_id}: {ref_file} is missing"
    return verdict.load_reference(ref_dir, project_id)


def _reset_prev_y(src: Sources, out: Path) -> Sources:
    """A copy of the DVD screensaver's sources whose `prev_y` is also cleared by `rst_n`."""
    copy = out / "src"
    shutil.copytree(src.root, copy)
    top = copy / "src" / "tt_um_tinytapeout_dvd_screensaver.v"
    text = top.read_text()
    anchor = "      logo_left <= 200;\n"
    assert text.count(anchor) == 1, "the design's reset block changed"
    top.write_text(text.replace(anchor, "      prev_y <= 0;\n" + anchor))
    files = tuple(copy / f.relative_to(src.root) for f in src.files)
    return dataclasses.replace(src, root=copy, files=files)


def test_sim_console_atspeed_crc_equals_the_reference(tmp_path: Path) -> None:
    ref = _reference(DVD)
    # skips only with no videos checkout or no network
    src = _reset_prev_y(load_or_skip(DVD), tmp_path)
    project = src.project
    with sim.start(src, demo(project), max_cycles=400_000_000, out_dir=tmp_path) as session:
        console = demo_console.Console(session, time_scale=SIM_SLOWDOWN)
        try:
            boot = console.wait_boot(1.0)
            assert boot.ok and boot.project == project.id
            assert (boot.clock_hz, boot.fb_width, boot.fb_height) == (25_175_000, 320, 240)

            seg = console.seg(0.5)
            assert seg.error == 0 and len(seg.duty) == 8

            state = console.state(0.5)
            assert (state.ena, state.rst_n, state.clock_enable, state.ui_in) == (1, 1, 1, 0)
            assert state.gamepad_enable == 0

            mode = demo_console.wait_mode(console, 1.0)
            assert mode.status == "ok", mode
            assert mode.name == "640x480@60" and (mode.h_step, mode.v_step) == (2, 2)

            crc = console.atspeed(N, 0.5)
            assert crc == zlib.crc32(ref.samples[:N])
            assert demo_console.compare_crc(crc, ref.samples[:N], False).kind == "exact"
            # the design was reset after the check and runs on: the same check again
            assert console.atspeed(N, 0.5) == crc
            after = console.state(0.5)
            assert (after.rst_n, after.running) == (1, 1)

            with pytest.raises(demo_console.CommandError, match="no gamepad Pmod"):
                console.press((("a",),), 10, 0.5)
            with pytest.raises(demo_console.CommandError, match="unknown command"):
                console.command("frobnicate", 0.5)
            assert console.seg(0.5).error == 0  # the console goes on
        finally:
            (tmp_path / "console.log").write_bytes(bytes(console.received))


@pytest.mark.slow  # about ten minutes: the block is 6.7 s of simulated time
def test_sim_run_checks_whole_path_with_the_framebuffer(tmp_path: Path) -> None:
    """`run_checks` against the simulated SoC: the at-speed check over the reference's whole
    span, and the framebuffer read back over the UART matched against the reference's frames."""
    ref = _reference(DVD)
    src = _reset_prev_y(load_or_skip(DVD), tmp_path)
    project = src.project
    build = build_result(tmp_path)
    assert build.project == project.id and build.clock_hz == ref.clock_hz
    with sim.start(src, demo(project), max_cycles=2_000_000_000, out_dir=tmp_path) as session:
        result = demo_console.run_checks(
            demo_console.Console(session, time_scale=SIM_SLOWDOWN), build, ref, tmp_path / "run"
        )
    assert result.boot.ok and result.sevenseg.error == 0
    assert result.mode.status == "ok" and result.mode.name == "640x480@60"
    assert result.atspeed_clocks == ref.clocks
    assert result.atspeed.kind == "exact", result.atspeed.detail
    match = result.framebuffer_match
    # The block arrived whole and its CRC checked (else no PNG and `inconclusive`).
    assert result.framebuffer is not None and result.framebuffer.is_file()
    assert match.verdict.kind == "mismatch", match.verdict.detail  # the clock ran on: see above
    assert match.compared_pixels == 320 * 240 and match.reference_frames == 13
    assert match.capture.name == "640x480@60"
    assert (match.capture.h_step, match.capture.v_step) == (2, 2)
