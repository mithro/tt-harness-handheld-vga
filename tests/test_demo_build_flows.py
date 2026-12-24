# SPDX-License-Identifier: Apache-2.0
"""Both demo build flows call every gate (`tt_harness.demo_build`): the tools and the gates
are replaced by recorders, so deleting a gate's call from a flow fails here. What the gates
decide is tested on real report fragments in `tests/test_demo_build.py`."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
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


def test_nextpnr_runs_with_at_most_the_build_s_jobs_threads(tmp_path: Path, monkeypatch) -> None:
    # nextpnr-xilinx 0.8.2 has no thread option; OpenMP takes one thread per CPU by default.
    _no_tools(monkeypatch, tmp_path)
    for name in ("check_part", "netlist_crossings", "parse_nextpnr"):
        monkeypatch.setattr(demo_build, name, lambda *a, **k: {})
    monkeypatch.setattr(demo_build, "gate_inputs", lambda *a, **k: ())
    monkeypatch.setattr(demo_build, "check_netlist_crossings", lambda *a: {})
    for name in ("yosys_drivers", "yosys_driver_clocks", "yosys_constant_clocks"):
        monkeypatch.setattr(input_gate, name, lambda *a, **k: {})
    runs = []
    monkeypatch.setattr(
        demo_build.verilate, "run", lambda cmd, *a, **k: runs.append((cmd, k.get("env"))) or 0
    )
    job = _job(tmp_path, "openxc7", DVD_ACHIEVED)  # jobs=4
    demo_build._openxc7(job)
    nextpnr = [env for cmd, env in runs if Path(cmd[0]).name == "nextpnr-xilinx"]
    assert nextpnr and all(env["OMP_NUM_THREADS"] == "4" for env in nextpnr)
    assert demo_build.tools.nextpnr_env(16)["OMP_NUM_THREADS"] == "16"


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


DEMO_STOPPED = Path(__file__).parent / "data" / "demo_build" / "tt07-dvd-screensaver-0.json"
GIT = shutil.which("git") or "git"


def _identity(project, sources, text, board, toolchain, atspeed_clocks, *, jobs) -> dict:
    """A stand-in for `demo_build.build_identity` (which asks the real tools their versions)."""
    return {
        "project": project.id,
        "demo_json_sha256": hashlib.sha256(text).hexdigest(),
        "board": board,
        "toolchain": toolchain,
        "part": demo_build.arty_demo.PARTS[toolchain],
        "atspeed_clocks": atspeed_clocks,
        "jobs": jobs,
    }


def _stopped_build(
    tmp_path: Path,
    monkeypatch,
    toolchain: str,
    readback,
    calls: Calls,
    demo: Path = DEMO_STOPPED,
    timing: dict | None = None,
):
    """`demo_build.build` of a stopped-clock design with the flow, the pre-screen, the
    generator and the identity replaced; the bitstream gate (recorded in `calls`) writes
    `arty_demo.bit`, and the flow is recorded in `calls` as `flow`."""
    monkeypatch.setattr(demo_build, "build_identity", _identity)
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
    found = demo_build.FlowResult(timing or {}, {}, (), {}, readback)

    def flow(job):
        calls.names.append("flow")
        return found

    monkeypatch.setitem(demo_build._FLOWS, toolchain, flow)

    def release(unchecked, out_dir, log, want):
        assert want.setting is None
        bit = out_dir / "arty_demo.bit"
        bit.write_bytes(b"bits")
        return bit, demo_build.NO_MMCM

    calls.record(demo_build, "release_bitstream", release)
    sources = SimpleNamespace(
        project=SimpleNamespace(
            id="tt07/tt_um_tinytapeout_dvd_screensaver", shuttle="tt07", commit="0" * 40, uio_in=0
        ),
        needs_sv=False,
    )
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
    assert calls.names == ["flow", "release_bitstream"]
    assert result.reused is False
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
@pytest.mark.parametrize("root", [True, False], ids=["derived clock", "no derived clock"])
def test_an_openxc7_build_with_a_derived_clock_records_its_limitation(
    tmp_path: Path, monkeypatch, toolchain: str, root: bool
) -> None:
    domain = demo_build.TimingDomain(25.0, 30.0, True, "clock")
    timing = {"project": domain}
    if root:
        timing["project_clk0"] = dataclasses.replace(domain, root_kind="register")
    calls = Calls(monkeypatch)
    result = _stopped_build(tmp_path, monkeypatch, toolchain, None, calls, timing=timing)
    record = json.loads(demo_build.record_path(result.bitstream.parent).read_text())
    expected = root and toolchain == "openxc7"  # Vivado times the root's generated clock
    assert (demo_build.LIMIT_DERIVED_CLOCK in result.limitations) == expected
    assert (demo_build.LIMIT_DERIVED_CLOCK in record["limitations"]) == expected
    assert demo_build.LIMIT_DERIVED_CLOCK == (
        "openXC7: derived clock on general routing: root insertion delay and skew not included "
        "in the family-path budget; hold not checked"
    )


def test_the_cdc_doc_quotes_the_derived_clock_limitation_exactly() -> None:
    doc = Path(__file__).resolve().parent.parent / "docs" / "cdc-constraints.md"
    assert f'"{demo_build.LIMIT_DERIVED_CLOCK}"' in " ".join(doc.read_text().split())


@pytest.mark.parametrize("toolchain", demo_build.TOOLCHAINS)
def test_a_second_build_with_the_same_identity_builds_nothing(
    tmp_path: Path, monkeypatch, toolchain: str
) -> None:
    # The run-demo path: build() again with the same inputs reuses the recorded build.
    calls = Calls(monkeypatch)
    first = _stopped_build(tmp_path, monkeypatch, toolchain, None, calls)
    out = first.bitstream.parent
    before = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}
    calls.names.clear()
    again = _stopped_build(tmp_path, monkeypatch, toolchain, None, calls)
    assert calls.names == []  # no flow, no bitstream gate: nothing built
    assert again.reused is True
    assert again == dataclasses.replace(first, reused=True)
    assert {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("change", ["demo.json", "identity", "bitstream", "record"])
def test_a_different_identity_or_a_changed_build_builds_again(
    tmp_path: Path, monkeypatch, change: str
) -> None:
    calls = Calls(monkeypatch)
    first = _stopped_build(tmp_path, monkeypatch, "vivado", None, calls)
    out = first.bitstream.parent
    demo = DEMO_STOPPED
    if change == "demo.json":
        demo = tmp_path / "longer.json"
        demo.write_text(DEMO_STOPPED.read_text().replace("60000", "60001"))
    elif change == "bitstream":
        first.bitstream.write_bytes(b"other bits")
    elif change == "record":
        demo_build.record_path(out).write_text("{not json")
    calls.names.clear()
    if change == "identity":
        # Any field of the identity: here a tool version that is not the recorded one.
        monkeypatch.setattr(
            demo_build,
            "build_identity",
            lambda *a, **k: {**_identity(*a, **k), "tool_versions": {"vivado": "Vivado v2099.1"}},
        )
        found = demo_build.FlowResult({}, {}, (), {}, None)
        monkeypatch.setitem(
            demo_build._FLOWS, "vivado", lambda job: calls.names.append("flow") or found
        )
        again = demo_build.build(
            first.project,
            demo,
            "arty",
            "vivado",
            out,
            atspeed_clocks=6_000_000,
            sources=SimpleNamespace(
                project=SimpleNamespace(
                    id=first.project, shuttle="tt07", commit="0" * 40, uio_in=0
                ),
                needs_sv=False,
            ),
        )
    else:
        again = _stopped_build(tmp_path, monkeypatch, "vivado", None, calls, demo)
    assert calls.names == ["flow", "release_bitstream"]
    assert again.reused is False
    assert again.bitstream.read_bytes() == b"bits"


def test_a_project_with_a_nonzero_uio_in_is_refused_before_anything_is_built(
    tmp_path: Path,
) -> None:
    """The slot drives uio_in 0, so a manifest uio_in other than 0 would make both verdicts
    compare against a reference made under another input."""
    sources = SimpleNamespace(
        project=SimpleNamespace(
            id="tt07/tt_um_tinytapeout_dvd_screensaver", shuttle="tt07", commit="0" * 40, uio_in=4
        ),
        needs_sv=False,
    )
    with pytest.raises(ValueError, match="uio_in is 0x04, but the demo build drives uio_in 0"):
        demo_build.build(
            "tt07/tt_um_tinytapeout_dvd_screensaver",
            DEMO_STOPPED,
            "arty",
            "vivado",
            tmp_path / "out",
            atspeed_clocks=6_000_000,
            sources=sources,
        )
    assert not (tmp_path / "out").exists()


def _vcs(cwd: Path, *args: str) -> None:
    subprocess.run([GIT, "-C", str(cwd), *args], check=True, capture_output=True)


def _repo(top: Path) -> Path:
    """A checkout at `top` with `pkg/host/run.py` and `pkg/core/slot.py` tracked and caches
    ignored; `pkg` is the tree hashed."""
    top.mkdir(parents=True, exist_ok=True)
    _vcs(top, "init", "-q")
    (top / ".gitignore").write_text("__pycache__/\n")
    root = top / "pkg"
    (root / "host").mkdir(parents=True)
    (root / "core" / "__pycache__").mkdir(parents=True)
    (root / "host" / "run.py").write_text("a")
    (root / "core" / "slot.py").write_text("b")
    _vcs(top, "add", ".gitignore", "pkg")
    return root


def test_the_identity_hashes_the_harness_but_not_its_run_side(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    base = demo_build.tree_sha256(root, demo_build.RUN_SIDE)
    (root / "host" / "run.py").write_text("changed")
    (root / "core" / "__pycache__" / "slot.pyc").write_bytes(b"cache")  # ignored
    assert demo_build.tree_sha256(root, demo_build.RUN_SIDE) == base
    (root / "core" / "slot.py").write_text("changed")  # tracked: hashed as it is on disk
    assert demo_build.tree_sha256(root, demo_build.RUN_SIDE) != base
    assert demo_build.tree_sha256(root) != demo_build.tree_sha256(root, demo_build.RUN_SIDE)
    # The run side is the host side of a run, and the build does not reach it.
    assert demo_build.RUN_SIDE == ("host",)


def test_the_identity_refuses_a_stray_file_and_a_tree_outside_a_checkout(
    tmp_path: Path, monkeypatch
) -> None:
    root = _repo(tmp_path / "repo")
    (root / "core" / "new.py").write_text("untracked")  # neither tracked nor ignored
    with pytest.raises(demo_build.IdentityError, match=r"neither tracks nor ignores.*core/new"):
        demo_build.tree_sha256(root)
    (root / "core" / "new.py").unlink()
    (root / "host" / "scratch.py").write_text("untracked, on the run side")
    demo_build.tree_sha256(root, demo_build.RUN_SIDE)  # the run side is left out
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("a")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(demo_build.IdentityError, match="is not in a git checkout"):
        demo_build.tree_sha256(plain)


def test_the_identity_has_the_openxc7_chip_database(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(demo_build, "CHIPDB", tmp_path)
    part = demo_build.arty_demo.PARTS["openxc7"]
    (tmp_path / f"{part}.bin").write_bytes(b"chipdb")
    assert demo_build.chipdb_sha256("openxc7", part) == hashlib.sha256(b"chipdb").hexdigest()
    assert demo_build.chipdb_sha256("vivado", demo_build.arty_demo.PARTS["vivado"]) is None
    (tmp_path / f"{part}.bin").unlink()
    with pytest.raises(FileNotFoundError, match="no nextpnr-xilinx chip database"):
        demo_build.chipdb_sha256("openxc7", part)


def test_the_identity_names_everything_the_bitstream_is_made_from(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(demo_build.compare_build, "tool_versions", lambda t: {"vivado": "v"})
    monkeypatch.setattr(demo_build, "riscv_gcc_version", lambda: "gcc 14.2.0")
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.v").write_text("module a; endmodule\n")
    project = SimpleNamespace(
        id="tt07/tt_um_x", repo="https://example.invalid/x", commit="1" * 40, patch=None
    )
    sources = SimpleNamespace(project=project, root=tmp_path, files=(src / "a.v",))
    identity = demo_build.build_identity(
        project, sources, b"{}", "arty", "vivado", 6_000_000, jobs=7
    )
    assert identity["jobs"] == 7 and identity["chipdb_sha256"] is None
    assert identity["inputs"] == {"src/a.v": hashlib.sha256(b"module a; endmodule\n").hexdigest()}
    assert identity["demo_json_sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert identity["tool_versions"] == {"vivado": "v", "riscv-gcc": "gcc 14.2.0"}
    assert identity["firmware_sources_sha256"] == demo_build.tree_sha256(
        demo_build.firmware.FIRMWARE_DIR
    )
    assert {"migen", "litex", "litex-boards", "pythondata-cpu-vexriscv"} <= set(
        identity["python_packages"]
    )
    assert identity["part"] == demo_build.arty_demo.PARTS["vivado"]
    assert identity["atspeed_clocks"] == 6_000_000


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
