# SPDX-License-Identifier: Apache-2.0
"""The demo build's nextpnr-xilinx pre-pack script (`tt_harness.demo_scripts.PREPACK`), run
against a stand-in for nextpnr's `ctx` with the clock cells of the real dvd build (the buffer
and net names of `tests/data/demo_build/nextpnr.log`), and Vivado's stopped-clock Tcl."""

from __future__ import annotations

import pytest

from tt_harness import demo_scripts


class Pairs(dict):
    """nextpnr's Python maps iterate as (key, value) pairs."""

    def __iter__(self):
        return iter(self.items())


class Net:
    def __init__(self, name: str, driver: Cell | None) -> None:
        self.name = name
        self.driver = None if driver is None else type("PortRef", (), {"cell": driver})()


class Port:
    def __init__(self, net: Net | None) -> None:
        self.net = net


class Cell:
    def __init__(self, name: str, type_: str) -> None:
        self.name = name
        self.type = type_
        self.ports = Pairs()


class Ctx:
    def __init__(self) -> None:
        self.cells = Pairs()
        self.clocks: dict[str, float] = {}

    def cell(self, name: str, type_: str) -> Cell:
        self.cells[name] = Cell(name, type_)
        return self.cells[name]

    def addClock(self, net: str, mhz: float) -> None:
        self.clocks[net] = mhz


def _buffer(ctx: Ctx, name: str, type_: str, driver: Cell, out: str) -> Net:
    buf = ctx.cell(name, type_)
    pin = "I0" if type_ == "BUFGCTRL" else "I"
    buf.ports[pin] = Port(Net(f"{name}_in", driver))
    buf.ports["O"] = Port(Net(out, buf))
    driver.ports["O"] = buf.ports[pin]
    return buf.ports["O"].net


def _dvd(running: bool) -> tuple[Ctx, dict[str, Net]]:
    """The dvd build's clock buffers: osc (IBUF, BUFG), sys (the divider flop, BUFG) and,
    running, project (MMCME2_ADV, BUFGCE)."""
    ctx = Ctx()
    nets = {
        "osc": _buffer(ctx, "osc_bufg", "BUFG", ctx.cell("clk100_ibuf", "IBUF"), "osc_clk"),
        "sys": _buffer(ctx, "sys_bufg", "BUFG", ctx.cell("sys_div", "FDRE"), "VexRiscv.clk"),
    }
    if running:
        mmcm = ctx.cell("mmcm", "MMCME2_ADV")
        nets["project"] = _buffer(ctx, "BUFGCE", "BUFGCE", mmcm, "project_clk")
    return ctx, nets


def _flop(ctx: Ctx, name: str, clock: Net) -> None:
    ctx.cell(name, "FDRE").ports["C"] = Port(clock)


def _run(ctx: Ctx, project_mhz: float | None) -> list[str]:
    printed: list[str] = []
    script = demo_scripts.PREPACK.format(osc_mhz=100.0, sys_mhz=50.0, project_mhz=project_mhz)
    exec(script, {"ctx": ctx, "print": printed.append})  # noqa: S102 (the generated script)
    return printed


def test_the_prepack_script_constrains_every_clock_buffer() -> None:
    ctx, nets = _dvd(running=True)
    _flop(ctx, "slot_counter", nets["project"])
    _flop(ctx, "cpu_reg", nets["sys"])
    printed = _run(ctx, 25.174825174825173)
    assert ctx.clocks == {"osc_clk": 100.0, "VexRiscv.clk": 50.0, "project_clk": 25.174825174825173}
    assert any("domain project net 'project_clk'" in ln for ln in printed)


def test_the_prepack_script_refuses_an_unconstrained_clock_net() -> None:
    # A flop clocked by a net no clock buffer drives (a LUT's output: a gated clock).
    ctx, _nets = _dvd(running=True)
    lut = ctx.cell("gate", "LUT2")
    _flop(ctx, "gated_reg", Net("gated_clk", lut))
    with pytest.raises(RuntimeError, match="gated_reg.C is clocked by 'gated_clk', which is not"):
        _run(ctx, 25.174825174825173)
    # A clock buffer driven by logic.
    ctx, _ = _dvd(running=True)
    _buffer(ctx, "odd_bufg", "BUFG", ctx.cell("gate", "LUT2"), "odd_clk")
    with pytest.raises(RuntimeError, match="odd_bufg is driven by a LUT2"):
        _run(ctx, 25.174825174825173)


def test_the_prepack_script_with_the_project_clock_stopped() -> None:
    # No MMCM: osc and sys only; a flop on the constant clock (GND) is not a clock net.
    ctx, _nets = _dvd(running=False)
    _flop(ctx, "slot_pin_ena_reg", Net("$PACKER_GND_NET", ctx.cell("$PACKER_GND", "GND")))
    _run(ctx, None)
    assert ctx.clocks == {"osc_clk": 100.0, "VexRiscv.clk": 50.0}
    # An MMCM-driven buffer in a stopped build is refused.
    ctx, _ = _dvd(running=True)
    with pytest.raises(RuntimeError, match="driven by an MMCM, but the project clock is stopped"):
        _run(ctx, None)


def test_vivado_constraints_with_the_project_clock_stopped() -> None:
    stopped = demo_scripts.vivado_constraints(None)
    running = demo_scripts.vivado_constraints(20.0)
    assert "create_clock -name osc" in stopped and "create_generated_clock -name sys" in stopped
    assert "-name project" not in stopped and "set_max_delay" not in stopped
    assert "the project clock is stopped, but found $mmcm" in stopped
    assert "create_generated_clock -name project" in running
    assert "set_max_delay -datapath_only 20.000" in running
