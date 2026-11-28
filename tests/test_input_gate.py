# SPDX-License-Identifier: Apache-2.0
"""The gate on the implemented netlist: every net into the project is a constant or comes
straight from a flip-flop (`tt_harness.input_gate`, used by both build flows).

Saved cases under tests/data/input_gate/, all from real builds of the test counter design:
`*-registered*` with the compare top as it is, `*-comparator*` with `rst_n` made as before
Task 9c (`clock_index >= reset_clocks`, combinational). The Yosys ones are excerpts
(`scripts/input_gate_fixtures.py`); the Vivado ones are the reports the flow wrote.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import re
from pathlib import Path

import pytest
from test_build import NEXTPNR_PASS, PLAN, VIVADO_PASS, _counter, _fake_flow

from tt_harness import build, input_gate
from tt_harness.boards import arty
from tt_harness.compare.top import PROJECT_INSTANCE

DATA = Path(__file__).resolve().parent / "data" / "input_gate"
NETS = {
    "ui_in": "stimulus_ui_in",
    "uio_in": "stimulus_uio_in",
    "ena": "stimulus_ena",
    "rst_n": "stimulus_rst_n",
}
GOOD = {
    "ena": ("constant",),
    "rst_n": ("FDRE",),
    "ui_in": ("constant",) * 8,
    "uio_in": ("constant",) * 8,
}


def _yosys(name: str) -> dict:
    return json.loads((DATA / f"yosys-counter-{name}.json").read_text())


def _vivado(name: str) -> str:
    return (DATA / f"vivado-counter-{name}.rpt").read_text()


# The generated top ---------------------------------------------------------------------------


def _top_verilog(tmp_path: Path) -> str:
    s = _counter()
    return arty.to_verilog(arty.Top(s.project, 1_000_000, 100), tmp_path / "t.v").read_text()


def test_generated_top_connects_each_project_input_to_one_named_net(tmp_path: Path) -> None:
    text = _top_verilog(tmp_path)
    assert input_gate.input_nets(text, PROJECT_INSTANCE) == NETS
    connections = input_gate.instance_connections(text, PROJECT_INSTANCE)
    assert set(connections) == {"clk", *input_gate.INPUT_PORTS, *input_gate.OUTPUT_PORTS}
    # The register output is marked keep, so both tools preserve the net under its name.
    # The constants are not (it would stop Vivado propagating them into the project); they
    # are recognised from the literals the top assigns them.
    kept = [ln.split()[-1].rstrip(";") for ln in text.splitlines() if ln.startswith("(* keep")]
    kept = [
        ln.split(" = 1'd")[0].split()[-1] for ln in text.splitlines() if ln.startswith("(* keep")
    ]
    assert kept == ["stimulus_rst_n"]
    assert input_gate.source_constants(text, NETS) == {"ena", "ui_in", "uio_in"}


def test_litex_layout_comment_lines_and_aligned_ports_are_read(tmp_path: Path) -> None:
    # LiteX's Verilog printer heads the connections with "// Inputs." and "// Outputs." and
    # pads each port name to line up the parentheses: ".clk     (project_clk),".
    text = _top_verilog(tmp_path)
    commented = (
        text.replace(f"{PROJECT_INSTANCE}(\n", f"{PROJECT_INSTANCE}(\n\t// Inputs.\n", 1)
        .replace("\n);", "\n\n\t// Outputs.\n);", 1)
        .replace(".rst_n(stimulus_rst_n)", ".rst_n   ( stimulus_rst_n )")
    )
    assert commented != text
    assert input_gate.input_nets(commented, PROJECT_INSTANCE) == NETS
    # A connection hidden behind a comment on the same line is still refused.
    with pytest.raises(ValueError, match="cannot read the connection"):
        input_gate.input_nets(
            text.replace(".rst_n(stimulus_rst_n)", ".rst_n(stimulus_rst_n) // x"),
            PROJECT_INSTANCE,
        )


def test_an_unknown_project_port_is_refused(tmp_path: Path) -> None:
    text = _top_verilog(tmp_path).replace(".ena(stimulus_ena),", ".ena(stimulus_ena),\n\t.pad(x),")
    with pytest.raises(ValueError, match=r"unknown port\(s\) \['pad'\]"):
        input_gate.input_nets(text, PROJECT_INSTANCE)


def test_a_missing_or_expression_connection_is_refused(tmp_path: Path) -> None:
    text = _top_verilog(tmp_path)
    with pytest.raises(ValueError, match=r"unconnected input\(s\) \['rst_n'\]"):
        input_gate.input_nets(text.replace("\t.rst_n(stimulus_rst_n),\n", ""), PROJECT_INSTANCE)
    with pytest.raises(ValueError, match="cannot read the connection"):
        input_gate.input_nets(
            text.replace(".rst_n(stimulus_rst_n)", ".rst_n(a >= b)"), PROJECT_INSTANCE
        )
    with pytest.raises(ValueError, match="expected one instance"):
        input_gate.input_nets(text, "absent")


# openXC7: the netlist Yosys wrote ------------------------------------------------------------


def test_yosys_registered_reset_passes() -> None:
    case = _yosys("registered")
    assert case["nets"] == NETS
    drivers = input_gate.yosys_drivers(case, "arty_compare", NETS)
    # Yosys folds the constants into the project and drops their nets, as Vivado does.
    assert drivers == {
        "ena": ("missing",),
        "rst_n": ("FDRE",),
        "ui_in": ("missing",),
        "uio_in": ("missing",),
    }
    folded = input_gate.fold_constants(drivers, frozenset({"ena", "ui_in", "uio_in"}))
    assert input_gate.offenders(folded) == []
    assert input_gate.summary(folded) == (
        ("ena", input_gate.FOLDED),
        ("rst_n", "FDRE"),
        ("ui_in", input_gate.FOLDED),
        ("uio_in", input_gate.FOLDED),
    )
    # A constant net that is still there (tied off) is a constant too.
    case["modules"]["arty_compare"]["netnames"]["stimulus_ui_in"] = {"bits": ["0", "1"] * 4}
    assert input_gate.yosys_drivers(case, "arty_compare", NETS)["ui_in"] == ("constant",) * 8


def test_yosys_comparator_reset_fails() -> None:
    drivers = input_gate.yosys_drivers(_yosys("comparator"), "arty_compare", NETS)
    assert drivers["rst_n"] == ("CARRY4",)
    assert _only_rst_n(_yosys("comparator")) == ["rst_n is driven by CARRY4"]


@pytest.mark.parametrize(
    "kind", ["LUT1", "LUT2", "INV", "MUXF7", "CARRY4", "LDCE", "DSP48E1", "BUFG"]
)
def test_yosys_any_driver_but_a_flip_flop_fails(kind: str) -> None:
    # A LUT used as a buffer and an inverter folded into a LUT are LUTs here.
    case = _yosys("registered")
    (cell,) = case["modules"]["arty_compare"]["cells"].values()
    cell["type"] = kind
    assert _only_rst_n(case) == [f"rst_n is driven by {kind}"]


@pytest.mark.parametrize("kind", input_gate.FLIP_FLOPS)
def test_yosys_every_flip_flop_type_passes(kind: str) -> None:
    case = _yosys("registered")
    (cell,) = case["modules"]["arty_compare"]["cells"].values()
    cell["type"] = kind
    pin = input_gate.ASYNC_PINS.get(kind)
    if pin is None:
        assert _only_rst_n(case) == []
        return
    # A flip-flop with an asynchronous pin passes only with that pin glitch-free: the
    # excerpt has no connection for it, which is refused; tied to a constant it passes.
    assert _only_rst_n(case) == [f"rst_n is driven by {kind} driver0: {pin} is unconnected"]
    cell["connections"][pin] = ["0"]
    assert _only_rst_n(case) == []


def _only_rst_n(case: dict) -> list[str]:
    drivers = input_gate.yosys_drivers(case, "arty_compare", NETS)
    folded = input_gate.fold_constants(drivers, frozenset({"ena", "ui_in", "uio_in"}))
    return input_gate.offenders(folded)


def test_yosys_missing_net_undriven_bit_and_non_q_pin_fail() -> None:
    case = _yosys("registered")
    assert _only_rst_n(case) == []
    missing = copy.deepcopy(case)
    del missing["modules"]["arty_compare"]["netnames"]["stimulus_rst_n"]
    assert _only_rst_n(missing) == ["rst_n is driven by missing"]
    undriven = copy.deepcopy(case)
    undriven["modules"]["arty_compare"]["cells"].clear()
    assert _only_rst_n(undriven) == ["rst_n is driven by undriven"]
    # One bit of a constant bus that is not a constant after all.
    one_bit = copy.deepcopy(case)
    one_bit["modules"]["arty_compare"]["netnames"]["stimulus_ui_in"] = {"bits": ["0"] * 7 + [9999]}
    assert _only_rst_n(one_bit) == ["ui_in is driven by undriven"]
    # A flip-flop, but not from its Q pin.
    not_q = copy.deepcopy(case)
    (cell,) = not_q["modules"]["arty_compare"]["cells"].values()
    cell["connections"] = {"QN": cell["connections"]["Q"]}
    cell["port_directions"]["QN"] = cell["port_directions"].pop("Q")
    assert _only_rst_n(not_q) == ["rst_n is driven by FDRE.QN"]


# Vivado: the report from the routed design ---------------------------------------------------


CONSTANTS = frozenset({"ena", "ui_in", "uio_in"})


def test_vivado_registered_reset_passes() -> None:
    drivers = input_gate.parse_vivado(_vivado("registered"), NETS)
    assert drivers["rst_n"] == ("FDRE",)
    # Vivado removes a net tied to a constant when it propagates the constant, `keep` or
    # not: the three constant inputs are not in the routed design.
    assert drivers["ena"] == drivers["ui_in"] == drivers["uio_in"] == ("missing",)
    # That is accepted only for a net the generated top assigns a literal ...
    folded = input_gate.fold_constants(drivers, CONSTANTS)
    assert folded["ena"] == (input_gate.FOLDED,) and folded["rst_n"] == ("FDRE",)
    assert input_gate.offenders(folded) == []
    # ... and for no other: a missing net that is not a source constant fails.
    assert input_gate.offenders(drivers) == [
        "ena is driven by missing",
        "ui_in is driven by missing",
        "uio_in is driven by missing",
    ]
    gone = input_gate.fold_constants(drivers | {"rst_n": ("missing",)}, CONSTANTS)
    assert input_gate.offenders(gone) == ["rst_n is driven by missing"]


def test_source_constants_are_the_nets_assigned_a_literal(tmp_path: Path) -> None:
    text = _top_verilog(tmp_path)
    assert input_gate.source_constants(text, NETS) == CONSTANTS
    # The register is not one, and neither is a net assigned an expression or twice.
    expr = text.replace("assign stimulus_ena = 1'd1;", "assign stimulus_ena = (a & b);")
    assert input_gate.source_constants(expr, NETS) == CONSTANTS - {"ena"}
    twice = text.replace(
        "assign stimulus_ena = 1'd1;", "assign stimulus_ena = 1'd1;\nassign stimulus_ena = 1'd0;"
    )
    assert input_gate.source_constants(twice, NETS) == CONSTANTS - {"ena"}


def test_a_source_constant_with_a_real_driver_still_fails() -> None:
    drivers = input_gate.fold_constants({"ena": ("LUT1",), "rst_n": ("FDRE",)}, CONSTANTS)
    assert input_gate.offenders(drivers) == ["ena is driven by LUT1"]


def test_vivado_comparator_reset_fails() -> None:
    drivers = input_gate.fold_constants(
        input_gate.parse_vivado(_vivado("comparator"), NETS), CONSTANTS
    )
    assert drivers["rst_n"] == ("LUT6.O",)
    assert input_gate.offenders(drivers) == ["rst_n is driven by LUT6.O"]


def test_vivado_incomplete_or_foreign_report_is_refused() -> None:
    text = _vivado("registered")
    lines = text.splitlines()
    assert lines[-1] == "tt-harness project inputs: end"
    with pytest.raises(ValueError, match="incomplete"):
        input_gate.parse_vivado("\n".join(lines[:-1]) + "\n", NETS)
    with pytest.raises(ValueError, match="incomplete"):
        input_gate.parse_vivado("", NETS)
    with pytest.raises(ValueError, match="unknown port pad"):
        input_gate.parse_vivado("tt-harness project input: pad net x driver FDRE\n" + text, NETS)


def test_vivado_port_without_a_line_is_refused() -> None:
    """The Tcl writes a line for every port (`driver missing` when the net is gone), so a
    port with no line at all is a broken report, whether or not the port is a source constant."""
    for port in ("rst_n", "ui_in"):
        text = "\n".join(ln for ln in _vivado("registered").splitlines() if f" {port} " not in ln)
        with pytest.raises(ValueError, match=f"0 line.s. for {port}"):
            input_gate.parse_vivado(text + "\n", NETS)


@pytest.mark.parametrize("driver", ["LUT2", "LUT1", "CARRY4", "FDRE.QN", "undriven", "missing"])
def test_vivado_any_driver_but_a_flip_flop_q_fails(driver: str) -> None:
    text = _vivado("registered").replace(
        "rst_n net stimulus_rst_n driver FDRE", f"rst_n net stimulus_rst_n driver {driver}"
    )
    drivers = input_gate.fold_constants(input_gate.parse_vivado(text, NETS), CONSTANTS)
    assert input_gate.offenders(drivers) == [f"rst_n is driven by {driver}"]


def test_vivado_tcl_asks_about_every_net_and_ends_the_report() -> None:
    tcl = input_gate.vivado_tcl(NETS, "/out/project-inputs.rpt")
    assert "set tt_inputs [open {/out/project-inputs.rpt} w]" in tcl
    for port, net in NETS.items():
        assert f"tt_input {port} {net}\n" in tcl
    assert tcl.index("tt_input rst_n") < tcl.index(
        'puts $tt_inputs "tt-harness project inputs: end"'
    )
    assert tcl.rstrip().endswith("close $tt_inputs")
    assert "-leaf" in tcl and "REF_NAME" in tcl


# In the build --------------------------------------------------------------------------------


def _job(tmp_path: Path, toolchain: str) -> build._Job:
    s = _counter()
    top_v = arty.to_verilog(arty.Top(s.project, 1_000_000, 100), tmp_path / "arty_compare.v")
    return build._Job(
        sources=s,
        board=arty,
        toolchain=toolchain,
        part=arty.PARTS[toolchain],
        out_dir=tmp_path,
        top_v=top_v,
        pins_xdc=tmp_path / "pins.xdc",
        plan=PLAN,
        jobs=1,
        log=tmp_path / "build.log",
        language=build.VERILOG,
    )


def test_gate_records_the_drivers_and_passes(tmp_path: Path) -> None:
    job = _job(tmp_path, "openxc7")
    job.log.write_text("")
    build._gate_inputs(job, GOOD)
    assert job.input_drivers == [
        ("ena", "constant"),
        ("rst_n", "FDRE"),
        ("ui_in", "constant"),
        ("uio_in", "constant"),
    ]
    assert "tt-harness project input: rst_n driven by FDRE\n" in job.log.read_text()


@pytest.mark.parametrize("toolchain, tool", [("openxc7", "openXC7"), ("vivado", "Vivado")])
def test_gate_fails_the_build_on_a_combinational_driver(
    tmp_path: Path, toolchain: str, tool: str
) -> None:
    job = _job(tmp_path, toolchain)
    job.log.write_text("")
    with pytest.raises(build.InputDriverError) as info:
        build._gate_inputs(job, GOOD | {"rst_n": ("CARRY4",)})
    text = str(info.value)
    assert f"project input not glitch-free in the {tool} netlist: rst_n is driven by CARRY4" in text
    assert isinstance(info.value, build.BuildError)
    # What was found is in the log and on the job even though the build fails.
    assert "tt-harness project input: rst_n driven by CARRY4\n" in job.log.read_text()


def test_vivado_script_writes_the_report_after_routing(tmp_path: Path) -> None:
    job = _job(tmp_path, "vivado")
    text = build._vivado_script(job, list(job.sources.files), []).read_text()
    assert text.index("route_design") < text.index("tt_input rst_n stimulus_rst_n")
    assert text.index("tt_input rst_n stimulus_rst_n") < text.index("write_bitstream")
    assert f"open {{{tmp_path / input_gate.REPORT_NAME}}} w" in text


def test_a_build_without_the_report_or_with_a_bad_one_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The Vivado run is replaced by one that "succeeds" and leaves the given report.
    def run_with(report: str | None):
        out = tmp_path / ("none" if report is None else str(abs(hash(report))))
        out.mkdir()
        job = dataclasses.replace(_job(out, "vivado"), out_dir=out, log=out / "build.log")
        job.log.write_text("")

        def fake_run(cmd, log, cwd, timeout, **kwargs):
            (out / "timing.rpt").write_text(VIVADO_PASS)
            if report is not None:
                (out / input_gate.REPORT_NAME).write_text(report)
            return 0

        monkeypatch.setattr(build.verilate, "run", fake_run)
        monkeypatch.setattr(build.tools, "vivado_settings", lambda: Path("/opt/settings64.sh"))
        return build._vivado_implement(job), job

    _, job = run_with(_vivado("registered"))
    assert ("rst_n", "FDRE") in job.input_drivers
    assert ("ena", input_gate.FOLDED) in job.input_drivers
    with pytest.raises(
        build.InputDriverError, match="cannot tell what drives the project's inputs"
    ):
        run_with(None)
    with pytest.raises(build.InputDriverError, match="incomplete"):
        run_with("tt-harness project input: rst_n net stimulus_rst_n driver FDRE\n")
    with pytest.raises(build.InputDriverError, match="not glitch-free in the Vivado netlist"):
        run_with(_vivado("comparator"))


def test_build_result_carries_the_input_drivers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # With the flow replaced nothing is checked, and the result says so by being empty.
    _fake_flow(monkeypatch, "openxc7", NEXTPNR_PASS)
    s = _counter()
    result = build.build_compare(s.project, s, "arty", "openxc7", tmp_path, clocks=100)
    assert result.input_drivers == ()


# Which clock the driving flip-flop is on -------------------------------------------------------
#
# The Yosys case is a real netlist (scripts/input_gate_clock_fixtures.py: a tiny Migen design,
# `rst_n` and `ui_in` registered in the project clock domain, `ena` in the other one). The Vivado
# report is HAND-WRITTEN in the format `vivado_tcl` emits: Vivado was not available when this
# was written, so the Tcl's clock lines are not verified against a real run.
# The check fails closed: a flip-flop driver needs a clock entry for every bit, equal to the
# expected net; anything missing, short, long or None is an offender.

CLOCK_NETS = {
    "ui_in": "pin_ui_in",
    "ena": "pin_ena",
    "rst_n": "pin_rst_n",
}
CLOCK_TOP = "clock_domains_fixture"
Trace = input_gate.ClockTrace
# The exact chain and source every clock check must be given. A hand-made or Vivado trace has
# no walk; the Yosys fixture's clocks come from an input port through IBUF and BUFG.
NO_WALK = {"allowed_trace": (), "allowed_source": None}
FIXTURE_PROJECT = {"allowed_trace": ("BUFG", "IBUF"), "allowed_source": ("port", "project_clk")}
FIXTURE_SYS = {"allowed_trace": ("BUFG", "IBUF"), "allowed_source": ("port", "sys_clk")}


def _clock_case() -> dict:
    return json.loads((DATA / "yosys-clock-domains.json").read_text())


def _good(net: str = "project_clk") -> Trace:
    return Trace((net,), ())


def _ok_inputs() -> tuple[dict, dict]:
    drivers = {"ena": ("FDRE",), "ui_in": ("FDRE",) * 2, "uio_in": (input_gate.FOLDED,)}
    clocks = {"ena": (_good(),), "ui_in": (_good(),) * 2}
    return drivers, clocks


def test_clock_check_all_good_passes_and_constants_need_no_clock() -> None:
    drivers, clocks = _ok_inputs()
    assert input_gate.clock_offenders(drivers, clocks, "project_clk", **NO_WALK) == []
    drivers = drivers | {"rst_n": (input_gate.CONSTANT,)}
    assert input_gate.clock_offenders(drivers, clocks, "project_clk", **NO_WALK) == []


@pytest.mark.parametrize(
    "mutate, expect",
    [
        (lambda d, c: c.pop("ena"), "ena[0]: no clock data"),  # missing port
        (lambda d, c: c.__setitem__("ui_in", (_good(),)), "ui_in: 2 bits but 1 clock entries"),
        (lambda d, c: c.__setitem__("ui_in", (_good(),)), "ui_in[1]: unchecked"),
        (lambda d, c: c.__setitem__("ui_in", (_good(),)), "ui_in[0]: unchecked"),
        (lambda d, c: c.__setitem__("ui_in", (_good(),) * 3), "ui_in: 2 bits but 3 clock entries"),
        (lambda d, c: c.__setitem__("ui_in", (_good(),) * 3), "ui_in[1]: unchecked"),
        (lambda d, c: c.__setitem__("ena", (None,)), "ena[0]: no clock net"),
        (lambda d, c: c.__setitem__("ui_in", (_good(), None)), "ui_in[1]: no clock net"),
        (lambda d, c: c.__setitem__("ena", (_good("sys_clk"),)), "ena[0]: clocked by sys_clk"),
        (lambda d, c: c.clear(), "ena[0]: no clock data"),
        (lambda d, c: d.__setitem__("ena", ("LUT2",)), "ena[0]: driven by LUT2"),
        (lambda d, c: d.__setitem__("ena", (input_gate.MISSING,)), "ena[0]: driven by missing"),
    ],
)
def test_clock_check_fails_closed(mutate, expect: str) -> None:
    drivers, clocks = _ok_inputs()
    mutate(drivers, clocks)
    out = input_gate.clock_offenders(drivers, clocks, "project_clk", **NO_WALK)
    assert out, "the gate passed with missing or wrong clock data"
    assert any(expect in line for line in out), out


def test_a_clock_trace_through_a_gate_is_reported_and_can_be_pinned() -> None:
    drivers = {"ena": ("FDRE",)}
    gated = {"ena": (Trace(("project_clk",), ("BUFGCE", "BUFG")),)}

    def check(clocks: dict, chain: tuple, source=None) -> list[str]:
        return input_gate.clock_offenders(
            drivers, clocks, "project_clk", allowed_trace=chain, allowed_source=source
        )

    assert check(gated, ("BUFGCE", "BUFG")) == []  # the caller's choice, stated exactly
    assert check(gated, ("BUFG",)) == ["ena[0]: clock passes through BUFGCE/BUFG, not BUFG"]
    assert check(gated, ()) == ["ena[0]: clock passes through BUFGCE/BUFG, not nothing"]
    exact = {"ena": (Trace(("project_clk",), ("BUFG",)),)}
    assert check(exact, ("BUFG",)) == []
    # The source is exact too: a trace with no source against a named one, and the reverse.
    assert check(exact, ("BUFG",), ("MMCME2_ADV", "CLKOUT0")) == [
        "ena[0]: clock comes from no walk, not MMCME2_ADV.CLKOUT0"
    ]
    sourced = {"ena": (Trace(("project_clk",), ("BUFG",), source=("port", "clk")),)}
    assert check(sourced, ("BUFG",)) == ["ena[0]: clock comes from port.clk, not no walk"]
    assert check(sourced, ("BUFG",), ("port", "clk")) == []


def test_the_clock_chain_and_source_are_required_arguments() -> None:
    """No default can leave the chain or the source unchecked."""
    drivers, clocks = _ok_inputs()
    with pytest.raises(TypeError):
        input_gate.clock_offenders(drivers, clocks, "project_clk")
    with pytest.raises(TypeError):
        input_gate.clock_offenders(drivers, clocks, "project_clk", allowed_trace=())
    with pytest.raises(TypeError):
        input_gate.clock_offenders(drivers, clocks, "project_clk", allowed_source=None)
    with pytest.raises(TypeError):
        input_gate.yosys_driver_clocks(_clock_case(), CLOCK_TOP, CLOCK_NETS)


def test_yosys_clock_domains() -> None:
    case = _clock_case()
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)
    assert drivers["ena"] == ("FDRE",) and drivers["rst_n"] == ("FDRE",)
    assert input_gate.offenders(drivers) == []  # glitch-free drivers, but in which domain?
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, CLOCK_NETS, ())
    # The clock buffer's output net (the net on the flip-flops' clock pins) is renamed by the
    # tool here; the port name is further back, in front of the buffers.
    (project_net,) = clocks["rst_n"][0].names
    (sys_net,) = clocks["ena"][0].names
    assert project_net != sys_net and "project_clk" not in (project_net, sys_net)
    assert clocks["ui_in"][0].names == (project_net,)
    assert "project_clk" in clocks["rst_n"][0].upstream
    assert "project_clk" in clocks["ui_in"][0].upstream and "sys_clk" in clocks["ena"][0].upstream
    assert clocks["rst_n"][0].cells == ("BUFG", "IBUF")
    assert clocks["rst_n"][0].source == ("port", "project_clk")
    assert clocks["ena"][0].source == ("port", "sys_clk")
    assert clocks["rst_n"][0].inverted is False
    (bad,) = input_gate.clock_offenders(drivers, clocks, project_net, **FIXTURE_PROJECT)
    assert bad == f"ena[0]: clocked by {sys_net}, not {project_net}"
    wrong = input_gate.clock_offenders(drivers, clocks, sys_net, **FIXTURE_SYS)
    assert {w.split("[")[0].split(":")[0] for w in wrong} == {"rst_n", "ui_in"}
    assert len(clocks["ui_in"]) == 8
    # The name of a net further back is refused for every bit: it is not the net on the pin.
    upstream = input_gate.clock_offenders(drivers, clocks, "project_clk", **FIXTURE_PROJECT)
    assert len(upstream) == 1 + 1 + 8
    assert (
        f"rst_n[0]: clocked by {project_net}, not project_clk "
        "(project_clk is further back, in front of BUFG: another net)"
    ) in upstream


def test_yosys_missing_net_and_missing_clock_pin_are_offenders() -> None:
    case = _clock_case()
    nets = CLOCK_NETS | {"absent": "no_such_net"}
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, nets)
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, nets, ())
    assert drivers["absent"] == (input_gate.MISSING,) and clocks["absent"] == (None,)
    assert any(
        line.startswith("absent[0]")
        for line in input_gate.clock_offenders(drivers, clocks, "project_clk", **FIXTURE_PROJECT)
    )
    for cell in case["modules"][CLOCK_TOP]["cells"].values():
        if cell["type"] == "FDRE":
            cell["connections"].pop("C", None)
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, CLOCK_NETS, ())
    out = input_gate.clock_offenders(drivers, clocks, "project_clk", **FIXTURE_PROJECT)
    assert len(out) == 1 + 1 + 8 and all("no clock net" in line for line in out)


def _lut_gated(case: dict, kind: str) -> dict:
    """The fixture with the `ena` flip-flop's clock driven through a cell of type `kind`."""
    module = case["modules"][CLOCK_TOP]
    cells = module["cells"]
    ena_bit = module["netnames"]["pin_ena"]["bits"][0]
    flop = next(
        c for c in cells.values() if c["type"] == "FDRE" and ena_bit in c["connections"]["Q"]
    )
    source = flop["connections"]["C"][0]
    gated = 99999
    flop["connections"]["C"] = [gated]
    module["netnames"]["gated_clk"] = {"bits": [gated]}
    if kind.startswith("LUT"):
        pins = {"I0": "input", "I1": "input", "O": "output"}
        conns = {"I0": [source], "I1": [source]}
    else:
        pins = {"I": "input", "CE": "input", "O": "output"}
        conns = {"I": [source], "CE": ["1"]}
    cells["gate"] = {"type": kind, "port_directions": pins, "connections": conns | {"O": [gated]}}
    return case


def test_a_clock_gated_by_a_lut_stops_at_the_lut_and_fails() -> None:
    case = _lut_gated(_clock_case(), "LUT2")
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, CLOCK_NETS, ())
    assert clocks["ena"][0].stopped_at == "LUT2"
    # Asked for the gated net itself or for the clock the gate is fed from: refused.
    for expected in ("gated_clk", "sys_clk"):
        out = input_gate.clock_offenders(drivers, clocks, expected, **FIXTURE_SYS)
        assert "ena[0]: clock not a plain buffer chain: LUT2" in out


def test_a_clock_gated_by_a_bufgce_is_reported_with_the_bufgce_in_the_trace() -> None:
    case = _lut_gated(_clock_case(), "BUFGCE")
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, CLOCK_NETS, ())
    trace = clocks["ena"][0]
    assert trace.cells[0] == "BUFGCE" and trace.names == ("gated_clk",)
    assert "sys_clk" in trace.upstream
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)

    def ena(out: list[str]) -> list[str]:
        return [line for line in out if line.startswith("ena[0]")]

    sys_port = ("port", "sys_clk")
    assert trace.cells == ("BUFGCE", "BUFG", "IBUF") and trace.source == sys_port

    def check(expected: str, chain: tuple) -> list[str]:
        return ena(
            input_gate.clock_offenders(
                drivers, clocks, expected, allowed_trace=chain, allowed_source=sys_port
            )
        )

    assert check("gated_clk", trace.cells) == []
    # The caller decides: pinned to another buffer chain, the BUFGCE fails.
    assert check("gated_clk", trace.cells[1:]) == [
        "ena[0]: clock passes through BUFGCE/BUFG/IBUF, not BUFG/IBUF"
    ]
    # The clock in front of the BUFGCE is not the gated clock.
    (line,) = check("sys_clk", trace.cells)
    assert "not sys_clk (sys_clk is further back, in front of BUFGCE: another net)" in line


def test_gate_rejects_register_in_the_wrong_domain_vivado() -> None:
    text = (DATA / "vivado-clock-domains.rpt").read_text()
    nets = CLOCK_NETS | {"uio_in": "stimulus_uio_in"}
    drivers = input_gate.parse_vivado(text, nets)
    assert drivers["rst_n"] == ("FDCE",) and drivers["ui_in"] == ("FDRE",) * 8
    clocks = input_gate.parse_vivado_clocks(text, nets)
    assert clocks["rst_n"] == (Trace(("project_clk",), ()),)
    assert clocks["rst_n"][0].inverted is False
    assert clocks["ui_in"] == (Trace(("project_clk",)),) * 8
    assert clocks["uio_in"] == (None,)
    folded = input_gate.fold_constants(drivers, frozenset({"uio_in"}))
    assert input_gate.offenders(folded) == []
    out = input_gate.clock_offenders(folded, clocks, "project_clk", **NO_WALK)
    assert out == ["ena[0]: clocked by sys_clk, not project_clk"]


def test_vivado_report_gaps_are_offenders() -> None:
    text = (DATA / "vivado-clock-domains.rpt").read_text()
    nets = CLOCK_NETS | {"uio_in": "stimulus_uio_in"}
    consts = frozenset({"uio_in"})

    def run(report: str) -> list[str]:
        drivers = input_gate.fold_constants(input_gate.parse_vivado(report, nets), consts)
        clocks = input_gate.parse_vivado_clocks(report, nets)
        return input_gate.clock_offenders(drivers, clocks, "project_clk", **NO_WALK)

    # a flip-flop line with no clock field
    assert run(text.replace(" clock project_clk", "", 1)) == [
        "ena[0]: clocked by sys_clk, not project_clk",
        "ui_in[0]: no clock net",
    ]
    # a clock field without the polarity field
    assert "ui_in[0]: no clock polarity data (IS_C_INVERTED)" in run(
        text.replace(" inverted 0", "", 1)
    )
    # a port the report does not mention at all: the report is refused
    lines = [ln for ln in text.splitlines() if " rst_n " not in ln]
    with pytest.raises(ValueError, match="0 line.s. for rst_n"):
        run("\n".join(lines) + "\n")
    # the old report format still parses; its flip-flop has no clock, so the check fails
    old = _vivado("registered")
    old_drivers = input_gate.fold_constants(input_gate.parse_vivado(old, NETS), CONSTANTS)
    old_clocks = input_gate.parse_vivado_clocks(old, NETS)
    assert old_clocks["rst_n"] == (None,)
    assert input_gate.clock_offenders(old_drivers, old_clocks, "project_clk", **NO_WALK) == [
        "rst_n[0]: no clock net"
    ]


def test_vivado_tcl_reports_the_clock_net_of_a_flip_flop_driver() -> None:
    tcl = input_gate.vivado_tcl(NETS, "/out/project-inputs.rpt")
    assert "REF_PIN_NAME == C" in tcl and "get_nets -quiet -of_objects $cpin" in tcl
    assert 'append extra " clock $cnet"' in tcl and 'driver $kind$extra"' in tcl


def test_vivado_reads_an_unset_clock_inversion_as_the_default() -> None:
    # Vivado's own read-back (scripts/vivado_inversion_dump.py, two routed demo builds): an
    # inferred flip-flop's IS_C_INVERTED is empty, an instantiated one's 1'b0; the report
    # gives each as read, and the parser takes both to be 0 (as the Yosys walk reads an
    # absent parameter).
    text = (DATA / "vivado-inversion.txt").read_text()
    nets = {
        "ui_in": "slot_pin_ui_in",
        "uio_in": "slot_pin_uio_in",
        "ena": "slot_pin_ena",
        "rst_n": "slot_pin_rst_n",
    }
    sections = re.split(r"^# (?:running|stopped)\n", text, flags=re.MULTILINE)[1:]
    assert len(sections) == 2
    for section in sections:
        raw = {
            m.group(1): m.group(2)
            for m in re.finditer(
                r"^dump: net \S+ cell (\S+) ref \S+ IS_C_INVERTED \{(.*)\} listed 1$",
                section,
                re.MULTILINE,
            )
        }
        assert set(raw.values()) == {"", "1'b0"}
        cells = [m.group(1) for m in re.finditer(r" cell (\S+) clock ", section)]
        assert sorted(cells) == sorted(raw)
        clocks = input_gate.parse_vivado_clocks(section, nets)
        flops = [t for port in ("ui_in", "ena", "rst_n") for t in clocks[port]]
        assert len(flops) == len(raw) and all(t.inverted is False for t in flops)
        # A value Vivado read back as 1 is inverted; one the parser does not know is refused.
        one = section.replace("inverted 1'b0", "inverted 1'b1")
        assert input_gate.parse_vivado_clocks(one, nets)["rst_n"][0].inverted is True
        with pytest.raises(ValueError, match="cannot be read"):
            input_gate.parse_vivado_clocks(section.replace("inverted 1'b0", "inverted 1'bx"), nets)


def _chain(hops: int) -> tuple[dict, dict, dict]:
    """The clock fixture with the `ena` flip-flop's clock behind `hops` plain buffers."""
    case = _clock_case()
    module = case["modules"][CLOCK_TOP]
    cells = module["cells"]
    ena_bit = module["netnames"]["pin_ena"]["bits"][0]
    flop = next(
        c for c in cells.values() if c["type"] == "FDRE" and ena_bit in c["connections"]["Q"]
    )
    previous = flop["connections"]["C"][0]
    for hop in range(hops):
        out_bit = 90000 + hop
        cells[f"hop{hop}"] = {
            "type": "BUFG",
            "port_directions": {"I": "input", "O": "output"},
            "connections": {"I": [previous], "O": [out_bit]},
        }
        previous = out_bit
    flop["connections"]["C"] = [previous]
    if hops:
        module["netnames"]["chained_clk"] = {"bits": [previous]}
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)
    clocks = input_gate.yosys_driver_clocks(case, CLOCK_TOP, CLOCK_NETS, ())
    return case, drivers, clocks


def test_the_clock_hop_limit_boundary() -> None:
    limit = input_gate.MAX_CLOCK_HOPS
    base = len(_chain(0)[2]["ena"][0].cells)  # the fixture's own buffers (IBUF, BUFG)
    # exactly `limit` buffers in all is a plain buffer chain; one more is not
    _, drivers, clocks = _chain(limit - base)
    assert len(clocks["ena"][0].cells) == limit and clocks["ena"][0].stopped_at is None

    def check(drivers: dict, clocks: dict) -> list[str]:
        own = {"allowed_trace": ("BUFG",) * (limit - base) + ("BUFG", "IBUF")}
        out = input_gate.clock_offenders(
            drivers, clocks, "chained_clk", allowed_source=("port", "sys_clk"), **own
        )
        return [x for x in out if x.startswith("ena")]

    assert check(drivers, clocks) == []
    _, drivers, clocks = _chain(limit - base + 1)
    out = check(drivers, clocks)
    assert out == [f"ena[0]: clock not a plain buffer chain: more than {limit} clock buffers"]
    _, drivers, clocks = _chain(limit - base + 4)
    assert any("more than" in line for line in check(drivers, clocks))


# The asynchronous clear, the report's completeness, the real clock chain (fix round 4) --------
#
# Hand-made netlists in the shape of the demo build: `pin_rst_n` is the Q of an FDCE (the
# second reset flop) whose CLR is the Q of an FDSE (`rst_req`, a `sys` register) and whose
# clock is MMCME2_ADV.CLKOUT0 -> BUFGCE -> C (`tt_harness/core/clocking.py`).

MMCM_OUT = ("MMCME2_ADV", "CLKOUT0")
P_NETS = {"rst_n": "pin_rst_n"}
_FF_DIRS = {"C": "input", "CE": "input", "CLR": "input", "D": "input", "Q": "output"}
_BUF_DIRS = {"I": "input", "CE": "input", "O": "output"}


def _cell(kind: str, dirs: dict, conns: dict, params: dict | None = None) -> dict:
    return {"type": kind, "port_directions": dirs, "connections": conns, "parameters": params or {}}


def _mmcm_chain(buffer: str = "BUFGCE", pin: str = "CLKOUT0") -> dict:
    return {
        "bufgce": _cell(buffer, _BUF_DIRS, {"I": [3], "CE": [40], "O": [2]}),
        "mmcm": _cell("MMCME2_ADV", {"CLKIN1": "input", pin: "output"}, {"CLKIN1": [50], pin: [3]}),
    }


def _demo_netlist(
    clock_cells: dict | None = None,
    clr: list | None = None,
    extra: dict | None = None,
    ff_params: dict | None = None,
    ff_type: str = "FDCE",
) -> dict:
    async_pin = input_gate.ASYNC_PINS[ff_type]
    dirs = (
        {("PRE" if k == "CLR" else k): v for k, v in _FF_DIRS.items()}
        if async_pin == "PRE"
        else _FF_DIRS
    )
    conns = {"C": [2], "CE": ["1"], "D": [11], "Q": [10]}
    if clr != []:
        conns[async_pin] = [20] if clr is None else clr
    cells = {
        "reset_ff2": _cell(ff_type, dirs, conns, ff_params),
        "rst_req": _cell(
            "FDSE",
            {"C": "input", "CE": "input", "S": "input", "D": "input", "Q": "output"},
            {"C": [30], "CE": ["1"], "S": [31], "D": [32], "Q": [20]},
        ),
    }
    cells.update(_mmcm_chain() if clock_cells is None else clock_cells)
    cells.update(extra or {})
    names = {
        "pin_rst_n": {"bits": [10]},
        "project_clk": {"bits": [2]},
        "clkout_raw": {"bits": [3]},
        "sys_clk": {"bits": [30]},
    }
    ports = {"sys_clk": {"direction": "input", "bits": [30]}}
    return {"modules": {"top": {"cells": cells, "netnames": names, "ports": ports}}}


def _judge(
    netlist: dict,
    expected: str = "project_clk",
    sources=(MMCM_OUT,),
    allowed_trace: tuple = ("BUFGCE",),
    allowed_source: tuple | None = MMCM_OUT,
):
    """Judged, unless the test says otherwise, as the demo build is: the project clock's own
    chain (`BUFGCE`) from its own source (`MMCME2_ADV.CLKOUT0`)."""
    drivers = input_gate.yosys_drivers(netlist, "top", P_NETS)
    clocks = input_gate.yosys_driver_clocks(netlist, "top", P_NETS, clock_sources=sources)
    return (
        input_gate.offenders(drivers),
        input_gate.clock_offenders(
            drivers, clocks, expected, allowed_trace=allowed_trace, allowed_source=allowed_source
        ),
        clocks["rst_n"][0],
    )


def test_the_demo_builds_reset_flop_and_clock_chain_are_accepted() -> None:
    bad, clock_bad, trace = _judge(_demo_netlist())
    assert bad == [] and clock_bad == []
    assert trace == Trace(("project_clk",), ("BUFGCE",), None, ("clkout_raw",), MMCM_OUT, False)


_LUT2 = {"I0": "input", "I1": "input", "O": "output"}


@pytest.mark.parametrize(
    ("clr", "extra", "ff_type", "problem"),
    [
        (
            [21],
            {"lut": _cell("LUT2", _LUT2, {"I0": [20], "I1": [60], "O": [21]})},
            "FDCE",
            "CLR is driven by LUT2",
        ),
        (
            [21],
            {"lut": _cell("LUT2", _LUT2, {"I0": [20], "I1": [60], "O": [21]})},
            "FDPE",
            "PRE is driven by LUT2",
        ),
        (
            [21],
            {"inv": _cell("INV", {"I": "input", "O": "output"}, {"I": [20], "O": [21]})},
            "FDCE",
            "CLR is driven by INV",
        ),
        (
            [21],
            {"ff": _cell("FDRE", {"D": "input", "QN": "output"}, {"D": [60], "QN": [21]})},
            "FDCE",
            "CLR is driven by FDRE.QN",
        ),
        ([77], None, "FDCE", "CLR is undriven"),
        ([], None, "FDCE", "CLR is unconnected"),
        (["x"], None, "FDCE", "CLR is undriven"),
    ],
)
def test_yosys_a_reset_flop_whose_clear_is_not_a_flip_flop_or_constant_is_refused(
    clr, extra, ff_type: str, problem: str
) -> None:
    """A glitch on the asynchronous clear is a glitch on `rst_n`. The offender names the cell."""
    bad, clock_bad, _ = _judge(_demo_netlist(clr=clr, extra=extra, ff_type=ff_type))
    assert bad == [f"rst_n is driven by {ff_type} reset_ff2: {problem}"]
    assert clock_bad == [f"rst_n[0]: driven by {ff_type} reset_ff2: {problem}, not a flip-flop"]


@pytest.mark.parametrize("clr", [None, ["0"], ["1"]])
def test_yosys_a_clear_from_a_flip_flop_q_or_a_constant_is_accepted(clr) -> None:
    assert _judge(_demo_netlist(clr=clr))[:2] == ([], [])


def _line(port: str, net: str, driver: str, rest: str = "") -> str:
    return f"tt-harness project input: {port} net {net} driver {driver}{rest}\n"


V_NETS = {"ui_in": "pin_ui_in", "uio_in": "pin_uio_in", "ena": "pin_ena", "rst_n": "pin_rst_n"}
V_END = "tt-harness project inputs: end\n"
_FDRE = " cell c clock project_clk inverted 0 clear none"


def _v_report(ui_bits=range(8), rst: str | None = None, ena: str | None = None) -> str:
    text = "".join(_line("ui_in", f"pin_ui_in[{i}]", "FDRE", _FDRE) for i in ui_bits)
    text += _line("uio_in", "pin_uio_in", "missing")
    text += ena if ena is not None else _line("ena", "pin_ena", "FDRE", _FDRE)
    if rst is None:
        rst = _line(
            "rst_n", "pin_rst_n", "FDCE", " cell slot/ff2 clock project_clk inverted 0 clear FDSE"
        )
    return text + rst + V_END


def _v_judge(text: str) -> tuple[list[str], list[str]]:
    drivers = input_gate.fold_constants(
        input_gate.parse_vivado(text, V_NETS), frozenset({"uio_in"})
    )
    clocks = input_gate.parse_vivado_clocks(text, V_NETS)
    return input_gate.offenders(drivers), input_gate.clock_offenders(
        drivers, clocks, "project_clk", **NO_WALK
    )


def test_vivado_the_demo_builds_report_is_accepted() -> None:
    assert _v_judge(_v_report()) == ([], [])
    drivers = input_gate.parse_vivado(_v_report(), V_NETS)
    assert {port: len(kinds) for port, kinds in drivers.items()} == {
        "ui_in": 8, "uio_in": 1, "ena": 1, "rst_n": 1,
    }  # fmt: skip
    # Lines in any order are put in bit order.
    shuffled = _v_report(ui_bits=[3, 7, 0, 1, 2, 6, 5, 4])
    assert input_gate.parse_vivado(shuffled, V_NETS) == drivers


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        (" cell slot/ff2 clock project_clk inverted 0 clear LUT2.O", "CLR is driven by LUT2.O"),
        (" cell slot/ff2 clock project_clk inverted 0 clear FDRE.QN", "CLR is driven by FDRE.QN"),
        (" cell slot/ff2 clock project_clk inverted 0 clear undriven", "CLR is undriven"),
        (" cell slot/ff2 clock project_clk inverted 0 clear unconnected", "CLR is unconnected"),
        (" cell slot/ff2 clock project_clk inverted 0 clear none", "CLR is driven by none"),
        (" cell slot/ff2 clock project_clk inverted 0", "no CLR data"),
    ],
)
def test_vivado_a_reset_flop_whose_clear_is_not_a_flip_flop_or_constant_is_refused(
    fields: str, problem: str
) -> None:
    bad, clock_bad = _v_judge(_v_report(rst=_line("rst_n", "pin_rst_n", "FDCE", fields)))
    assert bad == [f"rst_n is driven by FDCE slot/ff2: {problem}"]
    assert clock_bad == [f"rst_n[0]: driven by FDCE slot/ff2: {problem}, not a flip-flop"]


def test_vivado_a_clear_from_a_constant_is_accepted_and_the_tcl_reports_the_clear() -> None:
    fields = " cell slot/ff2 clock project_clk inverted 0 clear constant"
    assert _v_judge(_v_report(rst=_line("rst_n", "pin_rst_n", "FDCE", fields))) == ([], [])
    tcl = input_gate.vivado_tcl(V_NETS, "r.rpt")
    assert "REF_PIN_NAME == CLR || REF_PIN_NAME == PRE" in tcl
    assert 'append extra " clear $clear"' in tcl and 'append extra " cell $cell"' in tcl
    assert "IS_C_INVERTED" in tcl and 'append extra " inverted $inv"' in tcl


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_v_report(ui_bits=range(7)), "7 line.s. for ui_in"),
        (_v_report(ui_bits=[0, 1, 2, 3, 4, 5, 6, 6]), "8 line.s. for ui_in"),
        (_v_report(ui_bits=range(9)), "9 line.s. for ui_in"),
        (
            _v_report(ui_bits=range(7)) + _line("ui_in", "pin_ui_in[7]", "LUT2 O extra"),
            "cannot be read",
        ),
        (_v_report() + "tt-harness project input: garbage\n", "cannot be read"),
        (_v_report() + " " + _line("ena", "pin_ena", "FDRE", _FDRE), "cannot be read"),
        (_v_report(ena=""), "0 line.s. for ena"),
        (_v_report(ena=_line("ena", "pin_ena", "FDRE", _FDRE) * 2), "2 line.s. for ena"),
        (_v_report(ena=_line("ena", "other_net", "FDRE", _FDRE)), "1 line.s. for ena"),
        (_v_report(ui_bits=[]) + _line("ui_in", "pin_ui_in", "FDRE", _FDRE), "1 line.s. for ui_in"),
        (_v_report().replace("inverted 0", "inverted 2", 1), "cannot be read"),
    ],
)
def test_vivado_report_parsing_fails_closed(text: str, message: str) -> None:
    """A line that cannot be read, or a port without exactly its bits, is an error, never a
    line silently dropped (a report with 7 of the 8 `ui_in` lines used to pass)."""
    with pytest.raises(ValueError, match=message):
        input_gate.parse_vivado(text, V_NETS)
    with pytest.raises(ValueError, match=message):
        input_gate.parse_vivado_clocks(text, V_NETS)


def test_vivado_a_bus_that_is_not_in_the_design_is_one_missing_line() -> None:
    text = _v_report(ui_bits=[]) + _line("ui_in", "pin_ui_in", "missing")
    assert input_gate.parse_vivado(text, V_NETS)["ui_in"] == (input_gate.MISSING,)
    # Accepted only when the source assigns it a literal; `ui_in` here is not one.
    assert _v_judge(text)[0] == ["ui_in is driven by missing"]


def test_the_real_project_clock_chain_needs_its_source_named() -> None:
    netlist = _demo_netlist()
    # Not named: the walk stops at the MMCM and the clock is refused, as before.
    _, clock_bad, trace = _judge(netlist, sources=())
    assert trace.stopped_at == "MMCME2_ADV" and trace.source is None
    assert clock_bad == ["rst_n[0]: clock not a plain buffer chain: MMCME2_ADV"]
    # Another output of the MMCM than the one named: refused.
    other = _demo_netlist(clock_cells=_mmcm_chain(pin="CLKOUT1"))
    assert _judge(other)[1] == ["rst_n[0]: clock not a plain buffer chain: MMCME2_ADV"]
    # Another source cell: refused.
    assert _judge(netlist, sources=(("PLLE2_ADV", "CLKOUT0"),))[1] == [
        "rst_n[0]: clock not a plain buffer chain: MMCME2_ADV"
    ]
    # A clock from an input port of the top is its own source, and is not the MMCM's.
    port = _demo_netlist(
        clock_cells={"bufg": _cell("BUFG", {"I": "input", "O": "output"}, {"I": [3], "O": [2]})}
    )
    port["modules"]["top"]["ports"]["clk_pad"] = {"direction": "input", "bits": [3]}
    pad = ("port", "clk_pad")
    assert _judge(port, allowed_trace=("BUFG",), allowed_source=pad)[1] == []
    assert _judge(port, allowed_trace=("BUFG",))[1] == [
        "rst_n[0]: clock comes from port.clk_pad, not MMCME2_ADV.CLKOUT0"
    ]
    assert _judge(port, allowed_trace=("BUFG",), allowed_source=None)[1] == [
        "rst_n[0]: clock comes from port.clk_pad, not no walk"
    ]
    # A chain that ends at a net nothing drives (not an input port either): refused, whatever
    # the caller allows. So is one that ends at an OUTPUT port's net.
    del port["modules"]["top"]["ports"]["clk_pad"]
    for source in (pad, MMCM_OUT, None):
        _, clock_bad, trace = _judge(port, allowed_trace=("BUFG",), allowed_source=source)
        assert clock_bad == ["rst_n[0]: clock not a plain buffer chain: an undriven net"]
        assert trace.stopped_at == "an undriven net" and trace.source is None
    port["modules"]["top"]["ports"]["clk_pad"] = {"direction": "output", "bits": [3]}
    assert _judge(port, allowed_trace=("BUFG",), allowed_source=pad)[1] == [
        "rst_n[0]: clock not a plain buffer chain: an undriven net"
    ]
    # A clock buffer with no input connection: refused.
    for conns in ({"O": [2]}, {"I": [], "O": [2]}):
        cut = _demo_netlist(
            clock_cells={"bufgce": _cell("BUFGCE", _BUF_DIRS, conns | {"CE": [40]})}
        )
        _, clock_bad, trace = _judge(cut)
        assert clock_bad == ["rst_n[0]: clock not a plain buffer chain: BUFGCE with no input"]
        assert trace.stopped_at == "BUFGCE with no input"
    # A buffer output pin that is not O is not a buffer on the path.
    odd = _mmcm_chain()
    odd["bufgce"] = _cell("BUFGCE", {"I": "input", "X": "output"}, {"I": [3], "X": [2]})
    assert _judge(_demo_netlist(clock_cells=odd))[1] == [
        "rst_n[0]: clock not a plain buffer chain: BUFGCE.X"
    ]


@pytest.mark.parametrize("buffer", ["BUFGCE", "BUFG"])
def test_expected_must_be_the_net_on_the_clock_pin_not_one_further_back(buffer: str) -> None:
    """`clkout_raw` (the MMCM output, in front of the buffer) is not the project clock."""
    netlist = _demo_netlist(clock_cells=_mmcm_chain(buffer))
    assert _judge(netlist, allowed_trace=(buffer,))[1] == []
    message = (
        "rst_n[0]: clocked by project_clk, not clkout_raw "
        f"(clkout_raw is further back, in front of {buffer}: another net)"
    )
    assert _judge(netlist, expected="clkout_raw")[1] == [message]


@pytest.mark.parametrize(
    ("value", "line"),
    [
        (None, None),
        ("0", None),
        (0, None),
        ("00000000000000000000000000000000", None),
        ("1", "the clock pin is inverted (IS_C_INVERTED)"),
        (1, "the clock pin is inverted (IS_C_INVERTED)"),
        ("00000000000000000000000000000001", "the clock pin is inverted (IS_C_INVERTED)"),
        ("x", "no clock polarity data (IS_C_INVERTED)"),
        ("", "no clock polarity data (IS_C_INVERTED)"),
    ],
)
def test_yosys_an_inverted_clock_pin_is_an_offender(value, line: str | None) -> None:
    params = {} if value is None else {"IS_C_INVERTED": value}
    bad, clock_bad, _ = _judge(_demo_netlist(ff_params=params))
    assert bad == []
    assert clock_bad == ([] if line is None else [f"rst_n[0]: {line}"])


def test_vivado_an_inverted_clock_pin_is_an_offender() -> None:
    fields = " cell slot/ff2 clock project_clk inverted 1 clear FDSE"
    bad, clock_bad = _v_judge(_v_report(rst=_line("rst_n", "pin_rst_n", "FDCE", fields)))
    assert bad == []
    assert clock_bad == ["rst_n[0]: the clock pin is inverted (IS_C_INVERTED)"]


def test_a_flip_flop_on_a_constant_clock_is_on_const0() -> None:
    # The fixture's flip-flops with their clock tied to 0 (a stopped clock, as the demo build's
    # slot ties it): each is a trace on CONST0_NET, and passes the stopped-clock check.
    case = _clock_case()
    cells = case["modules"][CLOCK_TOP]["cells"]
    flops = [c for c in cells.values() if c["type"] in input_gate.FLIP_FLOPS]
    for cell in flops:
        cell["connections"]["C"] = ["0"]
    drivers = input_gate.yosys_drivers(case, CLOCK_TOP, CLOCK_NETS)
    clocks = input_gate.yosys_constant_clocks(case, CLOCK_TOP, CLOCK_NETS)
    flop_bits = [
        t
        for port in clocks
        for t, k in zip(clocks[port], drivers[port])
        if k in input_gate.FLIP_FLOPS
    ]
    assert flop_bits and all(t == Trace((input_gate.CONST0_NET,)) for t in flop_bits)
    assert input_gate.clock_offenders(drivers, clocks, input_gate.CONST0_NET, **NO_WALK) == []
    # Tied to 1, or inverted: refused; a clock from a buffer is no constant: refused.
    flops[0]["connections"]["C"] = ["1"]
    clocks = input_gate.yosys_constant_clocks(case, CLOCK_TOP, CLOCK_NETS)
    assert "not <const0>" in " ".join(
        input_gate.clock_offenders(drivers, clocks, input_gate.CONST0_NET, **NO_WALK)
    )
    flops[0]["connections"]["C"] = ["0"]
    flops[0].setdefault("parameters", {})["IS_C_INVERTED"] = "1"
    clocks = input_gate.yosys_constant_clocks(case, CLOCK_TOP, CLOCK_NETS)
    assert "inverted" in " ".join(
        input_gate.clock_offenders(drivers, clocks, input_gate.CONST0_NET, **NO_WALK)
    )
    running = input_gate.yosys_constant_clocks(_clock_case(), CLOCK_TOP, CLOCK_NETS)
    assert "no clock net" in " ".join(
        input_gate.clock_offenders(drivers, running, input_gate.CONST0_NET, **NO_WALK)
    )
