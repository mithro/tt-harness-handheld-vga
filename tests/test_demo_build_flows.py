# SPDX-License-Identifier: Apache-2.0
"""Both demo build flows call every gate (`tt_harness.demo_build`): the tools and the gates
are replaced by recorders, so deleting a gate's call from a flow fails here. What the gates
decide is tested on real report fragments in `tests/test_demo_build.py`."""

from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from tt_harness import demo_build, input_gate
from tt_harness.build import VERILOG

DVD_ACHIEVED = Fraction(100_000_000 * 9 * 4, 143)


class Calls:
    def __init__(self, monkeypatch) -> None:
        self.names: list[str] = []
        self.monkeypatch = monkeypatch

    def record(self, target, name: str, result=None) -> None:
        def call(*args, **kwargs):
            self.names.append(name)
            return result(*args, **kwargs) if callable(result) else result

        self.monkeypatch.setattr(target, name, call)


def _job(tmp_path: Path, toolchain: str, achieved: Fraction) -> demo_build._Job:
    out = tmp_path / toolchain
    out.mkdir()
    gateware = out / "litex" / "gateware"
    gateware.mkdir(parents=True)
    top_v = gateware / "arty_demo.v"
    top_v.write_text("// not read: the gates are recorders\n")
    log = out / "build.log"
    log.write_text("")
    gen = SimpleNamespace(
        top_v=top_v,
        sources=[],
        gateware=gateware,
        pins_xdc=out / "pins.xdc",
        project_clock_net="project_clk",
    )
    return demo_build._Job(
        project=SimpleNamespace(id="tt07/tt_um_x"),
        sources=None,
        toolchain=toolchain,
        part="xc7a35tcsg324-1",
        out_dir=out,
        gen=gen,
        achieved=achieved,
        jobs=4,
        log=log,
        language=VERILOG,
    )


def _no_tools(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(demo_build, "_project_files", lambda job: ([], []))
    monkeypatch.setattr(demo_build, "_tool", lambda name: Path(name))
    monkeypatch.setattr(demo_build, "_input_nets", lambda job: {"ui_in": "slot_pin_ui_in"})
    monkeypatch.setattr(demo_build.verilate, "run", lambda *a, **k: 0)
    chipdb = tmp_path / "chipdb"
    chipdb.mkdir()
    (chipdb / "xc7a35tcsg324-1.bin").write_bytes(b"")
    monkeypatch.setattr(demo_build, "CHIPDB", chipdb)

    def step(job, what, cmd, cwd, **kwargs) -> str:
        if what == "synthesis (yosys)":
            (job.out_dir / "arty_demo.json").write_text('{"modules": {}}')
            (job.out_dir / "utilization-yosys.txt").write_text("")
        return ""

    monkeypatch.setattr(demo_build, "_step", step)


@pytest.mark.parametrize("achieved", [DVD_ACHIEVED, Fraction(0)], ids=["running", "stopped"])
def test_the_openxc7_flow_calls_every_gate(tmp_path: Path, monkeypatch, achieved) -> None:
    _no_tools(monkeypatch, tmp_path)
    calls = Calls(monkeypatch)
    calls.record(demo_build, "check_part", 0.0)
    calls.record(demo_build, "netlist_crossings")
    calls.record(demo_build, "check_netlist_crossings", {})
    calls.record(demo_build, "gate_inputs", ())
    calls.record(demo_build, "parse_nextpnr", {})
    calls.record(input_gate, "yosys_drivers", {})
    calls.record(input_gate, "yosys_driver_clocks", {})
    calls.record(input_gate, "yosys_constant_clocks", {})
    demo_build._openxc7(_job(tmp_path, "openxc7", achieved))
    clock_walk = "yosys_driver_clocks" if achieved else "yosys_constant_clocks"
    assert calls.names == [
        "check_part",  # Yosys's mapped cells
        "netlist_crossings",
        "check_netlist_crossings",
        "yosys_drivers",
        clock_walk,
        "gate_inputs",
        "parse_nextpnr",
        "check_part",  # nextpnr-xilinx's placed bels
    ]


@pytest.mark.parametrize("achieved", [DVD_ACHIEVED, Fraction(0)], ids=["running", "stopped"])
def test_the_vivado_flow_calls_every_gate(tmp_path: Path, monkeypatch, achieved) -> None:
    _no_tools(monkeypatch, tmp_path)
    monkeypatch.setattr(demo_build.tools, "vivado_settings", lambda: Path("settings64.sh"))
    calls = Calls(monkeypatch)
    verify = demo_build.vivado_verify
    calls.record(demo_build, "vivado_verify", lambda *a: "verified")
    job = _job(tmp_path, "vivado", achieved)
    assert demo_build._vivado(job) == "verified"
    assert calls.names == ["vivado_verify"]

    # vivado_verify: the gates on the finished run.
    calls.names.clear()
    for name in ("check_timing.rpt", input_gate.REPORT_NAME, "utilization.rpt"):
        (job.out_dir / name).write_text("")
    monkeypatch.setattr(input_gate, "input_nets", lambda top_v, instance: {})
    calls.record(demo_build, "vivado_mmcm", achieved)
    calls.record(demo_build, "vivado_project_net", "project_clk")
    calls.record(demo_build, "vivado_no_mmcm")
    calls.record(demo_build, "parse_vivado", ({}, {}))
    calls.record(input_gate, "parse_vivado", {})
    calls.record(input_gate, "parse_vivado_clocks", {})
    calls.record(demo_build, "gate_inputs", ())
    calls.record(demo_build, "check_part", 0.0)
    verify(job.out_dir, "", "", achieved, job.log)
    clock = ["vivado_mmcm", "vivado_project_net"] if achieved else ["vivado_no_mmcm"]
    assert calls.names == [
        *clock,
        "parse_vivado",
        "parse_vivado",  # input_gate's, on the input report
        "parse_vivado_clocks",
        "gate_inputs",
        "check_part",
    ]


def _stopped_build(tmp_path: Path, monkeypatch, toolchain: str, readback, calls: Calls):
    """`demo_build.build` of a stopped-clock design with the flow, the pre-screen and the
    generator replaced; the bitstream gate (recorded in `calls`) writes `arty_demo.bit`."""
    monkeypatch.setattr(
        demo_build.prescreen,
        "check",
        lambda sources, out: SimpleNamespace(sv_retried=False, derived_clocks=0, flagged=True),
    )
    top_v = tmp_path / "arty_demo.v"
    top_v.write_text("assign project_clk = 1'd0;\n")
    firmware = tmp_path / "firmware.bin"
    firmware.write_bytes(b"fw")
    gen = SimpleNamespace(
        top_v=top_v,
        project_clock_net="project_clk",
        firmware_image=firmware,
        soc=SimpleNamespace(core=SimpleNamespace(slot=SimpleNamespace(clock=None))),
    )
    monkeypatch.setattr(demo_build.arty_demo, "generate", lambda *a: gen)
    monkeypatch.setattr(demo_build.core, "achieved_clock", lambda slot: (0, 1))
    found = demo_build.FlowResult({}, {}, (), {}, readback)
    monkeypatch.setitem(demo_build._FLOWS, toolchain, lambda job: found)

    def release(unchecked, out_dir, log, want):
        assert want.setting is None
        bit = out_dir / "arty_demo.bit"
        bit.write_bytes(b"bits")
        return bit, demo_build.NO_MMCM

    calls.record(demo_build, "release_bitstream", release)
    sources = SimpleNamespace(
        project=SimpleNamespace(
            id="tt07/tt_um_tinytapeout_dvd_screensaver", shuttle="tt07", commit="0" * 40
        ),
        needs_sv=False,
    )
    demo = Path(__file__).parent / "data" / "demo_build" / "tt07-dvd-screensaver-0.json"
    return demo_build.build(
        "tt07/tt_um_tinytapeout_dvd_screensaver",
        demo,
        "arty",
        toolchain,
        tmp_path / "out",
        atspeed_clocks=6_000_000,
        sources=sources,
    )


@pytest.mark.parametrize("readback", [None, {"COMPENSATION": "INTERNAL"}])
@pytest.mark.parametrize("toolchain", demo_build.TOOLCHAINS)
def test_the_build_releases_the_bitstream_only_through_its_gate(
    tmp_path: Path, monkeypatch, toolchain: str, readback: dict[str, str] | None
) -> None:
    # build(): after the flow, the bitstream gate (release_bitstream) in both flows.
    calls = Calls(monkeypatch)
    result = _stopped_build(tmp_path, monkeypatch, toolchain, readback, calls)
    assert calls.names == ["release_bitstream"]
    assert result.feedback_source == demo_build.NO_MMCM
    assert demo_build.LIMIT_STOPPED_CLOCK in result.limitations
    assert demo_build.LIMIT_STOPPED_BUDGET in result.limitations
    # The record has `mmcm_readback` only when the flow read one back (a running Vivado build).
    record = json.loads(demo_build.record_path(result.bitstream.parent).read_text())
    assert record.get("mmcm_readback") == readback
    assert ("mmcm_readback" in record) == (readback is not None)
    # The pre-screen's flag reaches the result and the record (the run's verdicts use it).
    assert result.prescreen_flagged is True and record["prescreen_flagged"] is True
    assert result.atspeed_clocks == record["atspeed_clocks"] == 6_000_000


@pytest.mark.parametrize("toolchain", demo_build.TOOLCHAINS)
def test_no_bitstream_is_left_when_the_record_cannot_be_written(
    tmp_path: Path, monkeypatch, toolchain: str
) -> None:
    def full_disk(out_dir, record):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(demo_build, "write_record", full_disk)
    with pytest.raises(OSError, match="No space left"):
        _stopped_build(tmp_path, monkeypatch, toolchain, None, Calls(monkeypatch))
    assert not list((tmp_path / "out").glob("*.bit"))
    assert not demo_build.record_path(tmp_path / "out").exists()


def test_a_record_write_that_fails_leaves_no_partial_file(tmp_path: Path) -> None:
    # A real failure: the rename onto the record path fails (it is a directory with a file in
    # it), after the partial file was written whole.
    out = tmp_path / "out"
    blocker = demo_build.record_path(out)
    blocker.mkdir(parents=True)
    (blocker / "keep").write_text("x")
    with pytest.raises(OSError):
        demo_build.write_record(out, {"a": 1})
    assert sorted(p.name for p in out.iterdir()) == [blocker.name]


@pytest.mark.skipif(
    os.geteuid() == 0,
    reason="root ignores the directory's permissions, so the write would not fail",
)
def test_a_record_write_into_an_unwritable_directory_leaves_nothing(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            demo_build.write_record(out, {"a": 1})
        assert list(out.iterdir()) == []
    finally:
        out.chmod(0o700)
