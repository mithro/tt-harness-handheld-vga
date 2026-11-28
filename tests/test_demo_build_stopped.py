# SPDX-License-Identifier: Apache-2.0
"""The demo build with the project clock stopped (`clock_hz` 0), on fragments of the real
dvd_screensaver builds at `clock_hz` 0 in both flows (`tests/data/demo_build/stopped-*`, cut
by `scripts/demo_build_fragments.py --prefix stopped-`)."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest

from tt_harness import demo_build, input_gate
from tt_harness.build import InputDriverError, TimingError
from tt_harness.demo_build import ProjectClockError

DATA = Path(__file__).parent / "data" / "demo_build"
STOPPED = Fraction(0)
LOG = Path("build.log")


@pytest.fixture(autouse=True)
def _in_tmp_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)


def _text(name: str) -> str:
    return (DATA / name).read_text()


def _vivado_out(tmp_path: Path, **reports: str) -> Path:
    out = tmp_path / "vivado"
    out.mkdir(parents=True)
    files = {
        "check_timing.rpt": _text("stopped-vivado-check-timing.rpt"),
        "project-inputs.rpt": _text("stopped-vivado-project-inputs.rpt"),
        "utilization.rpt": _text("stopped-vivado-utilization.rpt"),
    }
    files.update(reports)
    for name, text in files.items():
        (out / name).write_text(text)
    return out


def _verify(out: Path, facts: str | None = None):
    return demo_build.vivado_verify(
        out,
        _text("stopped-vivado-facts.log") if facts is None else facts,
        _text("stopped-dvd-top-instance.v"),
        STOPPED,
        LOG,
    )


def test_the_stopped_vivado_build_passes_its_gates(tmp_path: Path) -> None:
    found = _verify(_vivado_out(tmp_path))
    assert set(found.timing) == {"sys", "sys->osc"}
    assert found.crossings == {}
    assert found.mmcm_readback is None
    drivers = dict(found.input_drivers)
    assert drivers["rst_n"] == "FDCE" and drivers["ena"] == "FDSE"
    assert "21 endpoint(s) on the stopped project clock, untimed" in LOG.read_text()


def test_the_stopped_vivado_build_refuses_what_a_stopped_clock_cannot_have(
    tmp_path: Path,
) -> None:
    facts = _text("stopped-vivado-facts.log")
    check = _text("stopped-vivado-check-timing.rpt")
    # An unconstrained endpoint that is not on the constant clock.
    more = check.replace(
        "checking unconstrained_internal_endpoints (21)",
        "checking unconstrained_internal_endpoints (22)",
    )
    assert more != check
    with pytest.raises(TimingError, match="unconstrained_internal_endpoints"):
        _verify(_vivado_out(tmp_path / "a", **{"check_timing.rpt": more}))
    # A project clock, or an MMCM, in the routed design.
    project = facts + "tt-harness clock: project period 39.722 generated 1\n"
    with pytest.raises(TimingError, match="the project clock is stopped"):
        _verify(_vivado_out(tmp_path / "b"), project)
    mmcm = facts.replace("tt-harness mmcm: none", "tt-harness mmcm: DIVCLK_DIVIDE 1")
    with pytest.raises(ProjectClockError, match="has an MMCM"):
        _verify(_vivado_out(tmp_path / "c"), mmcm)
    # A crossing: there is no budget for one.
    cross = facts.replace(
        "tt-harness cross: end",
        "tt-harness cross: sys -> project start a role tt_cdc_source end b role tt_cdc_sync "
        "slack 1.0 requirement 20.0\ntt-harness cross: end",
    )
    with pytest.raises(TimingError):
        _verify(_vivado_out(tmp_path / "d"), cross)
    # A project input on a running clock.
    inputs = _text("stopped-vivado-project-inputs.rpt")
    on_sys = inputs.replace("clock <const0>", "clock sys_clk", 1)
    with pytest.raises(InputDriverError, match="not <const0>"):
        _verify(_vivado_out(tmp_path / "e", **{"project-inputs.rpt": on_sys}))
    # The real report's polarities as the current Tcl prints them: `unset` for the inferred
    # flops and `1'b0` for FDCE_1; one inverted, or one unreadable, is refused.
    assert inputs.count(" inverted unset ") == 9 and inputs.count(" inverted 1'b0 ") == 1
    for value, name in (("1'b1", "f"), ("x", "g")):
        flipped = inputs.replace(" inverted 1'b0 ", f" inverted {value} ")
        with pytest.raises(InputDriverError, match="rst_n"):
            _verify(_vivado_out(tmp_path / name, **{"project-inputs.rpt": flipped}))


def test_the_stopped_openxc7_build_passes_its_gates() -> None:
    log = _text("stopped-nextpnr.log")
    timing = demo_build.parse_nextpnr(log, STOPPED, LOG)
    assert set(timing) == {"sys", "osc"}
    # nextpnr-xilinx's constant net carries the stopped clock: its lines are written, untimed.
    assert "on the stopped project clock, not timed" in LOG.read_text()
    # The same line in a running build is a clock timed at nextpnr's default.
    running = _text("nextpnr.log").replace(
        "Info: Routing complete.\n",
        "Info: Routing complete.\nInfo: Max frequency for clock '$PACKER_VCC_NET': 1096.49 MHz "
        "(PASS at 12.00 MHz)\n",
    )
    with pytest.raises(TimingError, match="PACKER_VCC_NET' was timed at nextpnr's default"):
        demo_build.parse_nextpnr(running, Fraction(100_000_000 * 9 * 4, 143), LOG)
    # The part, from both of its sources.
    yosys = demo_build.yosys_resources(_text("stopped-yosys-utilization.txt"))
    demo_build.check_part(demo_build.yosys_part_use(yosys), "Yosys (mapped)", LOG)
    placed = demo_build.nextpnr_part_use(demo_build.nextpnr_resources(log))
    demo_build.check_part(placed, "nextpnr (placed)", LOG, demo_build.NEXTPNR_PART_KEYS)


def test_the_stopped_openxc7_inputs_are_on_the_constant_clock() -> None:
    top_v = _text("stopped-dvd-top-instance.v")
    netlist = json.loads(_text("stopped-yosys-project-inputs.json"))
    nets = input_gate.input_nets(top_v, "project")
    drivers = input_gate.yosys_drivers(netlist, "arty_demo", nets)
    stopped = input_gate.yosys_constant_clocks(netlist, "arty_demo", nets)
    summary = demo_build.gate_inputs(
        top_v, drivers, stopped, demo_build.STOPPED_CLOCK_NET, (), None, LOG, "openXC7"
    )
    assert dict(summary)["rst_n"] == "FDCE"
    # The running check refuses the same flip-flop: its clock comes from no MMCM.
    running = input_gate.yosys_driver_clocks(
        netlist, "arty_demo", nets, clock_sources=(("MMCME2_ADV", "CLKOUT0"),)
    )
    with pytest.raises(InputDriverError, match="rst_n"):
        demo_build.gate_inputs(
            top_v,
            drivers,
            running,
            "project_clk",
            ("BUFGCE",),
            ("MMCME2_ADV", "CLKOUT0"),
            LOG,
            "openXC7",
        )
    # The generated top ties the project clock to 0, which the build requires.
    demo_build.check_stopped_clock(top_v, "project_clk", LOG)
    with pytest.raises(ProjectClockError, match="does not tie project_clk to 0"):
        demo_build.check_stopped_clock(
            top_v.replace("assign project_clk = 1'd0;", "assign project_clk = x;"),
            "project_clk",
            LOG,
        )


def test_the_stopped_bitstream_has_no_mmcm() -> None:
    want = demo_build.BitstreamClock(None, nextpnr_dividers=True)
    fasm = _text("stopped-cmt.fasm")
    assert demo_build.gate_bitstream_clock(fasm, want, LOG) == demo_build.NO_MMCM
    with pytest.raises(demo_build.BuildError, match="an MMCM in use"):
        demo_build.gate_bitstream_clock(_text("openxc7-dvd-mmcm.fasm"), want, LOG)
