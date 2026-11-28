# SPDX-License-Identifier: Apache-2.0
"""Make the saved Yosys netlists for the demo build's crossing check.

    uv run python scripts/demo_build_fixtures.py

Builds a tiny Migen design with the demo top's three clocks (`clk100` through a BUFG as
`osc`; the `tt_clock=sys` divider through a BUFG as `sys`; MMCME2_ADV.CLKOUT0 through a
BUFGCE as `project`) and one `MultiBitCrossing` from `sys` to `project`, whose `dst` a
`sys`-side alias reads as a CSR would. Yosys (`synth_xilinx`, as the demo build runs it)
writes two netlists under `tests/data/demo_build/`:

- `yosys-crossing-good.json`: only the marked crossing;
- `yosys-crossing-bad.json`: also a plain `project` register read directly by a `sys`
  register (a crossing outside any synchroniser).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from migen import ClockDomain, Instance, Module, Signal
from migen.fhdl import verilog

from tt_harness import tools
from tt_harness.boards import arty_demo
from tt_harness.build import SYNTH_XILINX_OPTIONS
from tt_harness.core import cdc

OUT = Path(__file__).resolve().parent.parent / "tests" / "data" / "demo_build"
TOP = "crossing_fixture"


class Fixture(Module):
    def __init__(self, bad: bool) -> None:
        self.clk100 = Signal(name_override=arty_demo.OSC_PORT)
        self.clock_domains.cd_osc = ClockDomain("osc", reset_less=True)
        self.clock_domains.cd_sys = ClockDomain("sys", reset_less=True)
        self.clock_domains.cd_project = ClockDomain("project", reset_less=True)
        self.specials += Instance("BUFG", i_I=self.clk100, o_O=self.cd_osc.clk)
        div = Signal(name_override=arty_demo.SYS_DIVIDER)
        div.attr.add((arty_demo.CLOCK_ATTR, "sys"))
        self.sync.osc += div.eq(~div)
        self.specials += Instance("BUFG", i_I=div, o_O=self.cd_sys.clk)
        clkout0, fb = Signal(), Signal()
        self.specials += Instance(
            "MMCME2_ADV",
            p_COMPENSATION="ZHOLD",
            p_CLKIN1_PERIOD=10.0,
            p_CLKFBOUT_MULT_F=9.0,
            p_CLKOUT0_DIVIDE_F=35.75,
            p_DIVCLK_DIVIDE=1,
            i_CLKIN1=self.cd_osc.clk,
            i_CLKFBIN=fb,
            o_CLKFBOUT=fb,
            o_CLKOUT0=clkout0,
        )
        self.specials += Instance("BUFGCE", i_I=clkout0, i_CE=1, o_O=self.cd_project.clk)
        self.submodules.x = x = cdc.MultiBitCrossing(4, idomain="sys", odomain="project")
        self.d = Signal(4)
        self.sync.sys += x.src.eq(self.d)
        self.alias = Signal(4)
        self.comb += self.alias.eq(x.dst)
        self.q = Signal(4)
        self.sync.project += self.q.eq(self.alias + 1)
        self.outputs = [self.q]
        if bad:
            counter = Signal(4)
            self.sync.project += counter.eq(counter + 1)
            seen = Signal(4)
            self.sync.sys += seen.eq(counter)
            self.outputs.append(seen)


def _netlist(yosys: Path, bad: bool, work: Path) -> dict:
    fx = Fixture(bad)
    ios = {fx.clk100, fx.d, *fx.outputs}
    top_v = work / f"top-{int(bad)}.v"
    verilog.convert(fx, ios=ios, name=TOP, special_overrides=cdc.special_overrides()).write(
        str(top_v)
    )
    out = work / f"netlist-{int(bad)}.json"
    script = (
        f"read_verilog {top_v}; synth_xilinx {' '.join(SYNTH_XILINX_OPTIONS)} -top {TOP}; "
        f"write_json {out}"
    )
    subprocess.run([str(yosys), "-q", "-p", script], check=True, cwd=work)
    module = json.loads(out.read_text())["modules"][TOP]
    keep_attrs = (cdc.CDC_ATTR, arty_demo.CLOCK_ATTR)

    def attrs(a: dict) -> dict:
        # The marks only: other attributes carry local paths.
        return {k: v for k, v in a.items() if k in keep_attrs}

    return {
        "comment": f"Yosys netlist of {TOP} (scripts/demo_build_fixtures.py, bad={bad})",
        "modules": {
            TOP: {
                "netnames": {
                    n: {"bits": v["bits"], "attributes": attrs(v.get("attributes", {}))}
                    for n, v in module["netnames"].items()
                },
                "ports": {
                    n: {"direction": v["direction"], "bits": v["bits"]}
                    for n, v in module["ports"].items()
                },
                "cells": {
                    name: {
                        "type": c["type"],
                        "attributes": attrs(c.get("attributes", {})),
                        "parameters": {
                            k: v for k, v in c.get("parameters", {}).items() if k == "RAM_MODE"
                        },
                        "port_directions": c["port_directions"],
                        "connections": c["connections"],
                    }
                    for name, c in module["cells"].items()
                },
            }
        },
    }


def main() -> int:
    yosys = tools.find("yosys")
    if yosys is None:
        print("yosys not found", file=sys.stderr)
        return 1
    work = tools.REPO / "tmp" / "demo-build-fixture"
    work.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    for bad, name in ((False, "good"), (True, "bad")):
        target = OUT / f"yosys-crossing-{name}.json"
        doc = _netlist(yosys, bad, work)
        target.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
        print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
