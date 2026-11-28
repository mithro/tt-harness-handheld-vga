# SPDX-License-Identifier: Apache-2.0
"""Cut the demo build's saved report fragments from real build directories.

    uv run python scripts/demo_build_fragments.py [--prefix P] [--vivado DIR] [--openxc7 DIR]
    uv run python scripts/demo_build_fragments.py --nextpnr-only NAME --openxc7 DIR

Each DIR is a `tt_harness.demo_build.build` output directory (the tests' are dvd_screensaver
at 25.175 MHz with no prefix, and at `clock_hz` 0 with `stopped-`). Writes, under
`tests/data/demo_build/`, each name with the prefix P:

- `vivado-facts.log`: the `tt-harness` lines of the Vivado run (`VIVADO_FACTS`);
- `vivado-check-timing.rpt`, `vivado-project-inputs.rpt`, `vivado-utilization.rpt`: the
  run's reports, unchanged;
- `nextpnr.log`: the pre-pack script's `tt-harness clock:` lines and nextpnr's timing and
  utilisation report lines (`Info: Max frequency`, `Info: Max delay`, `Info: Routing
  complete.`, the `Device utilisation` block), in their order;
- `yosys-utilization.txt`: Yosys's `stat`, unchanged;
- `yosys-project-inputs.json`: the Yosys netlist cut to what the input gate reads (each
  project input's driver, its clock chain back to its source, and the driver of a reset
  flop's clear), with the names of the nets on those cells;
- `dvd-top-instance.v`: the generated top's project instance and the `assign`s of its input
  nets.

With `--nextpnr-only NAME`, only `nextpnr.log`'s lines are written, to NAME (how
`nextpnr-over-35t.log` was cut, from the dvd build before the block RAM cut).

Local paths are not in any of them except the Vivado reports' headers, which are cut.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from tt_harness import input_gate
from tt_harness.boards import arty_demo
from tt_harness.core.slot import PROJECT_INSTANCE

OUT = Path(__file__).resolve().parent.parent / "tests" / "data" / "demo_build"
FACT = re.compile(r"^tt-harness (clock|slack|mmcm|project clock net|cross|constraint)\b")
NEXTPNR = re.compile(
    r"^(tt-harness clock: domain |Info: Max frequency for clock|Info: Max delay |"
    r"Info: Routing complete\.|Info: Device utilisation:|Info: \t\s*\w+:\s+\d+/)"
)


def _report(path: Path) -> str:
    """A Vivado report without its header (tool version, date, host, command)."""
    lines = path.read_text().splitlines()
    body = [ln for ln in lines if not re.match(r"^\| (Tool Version|Date|Host|Command)\b", ln)]
    return "\n".join(body) + "\n"


def _slim_netlist(netlist: dict, nets: dict[str, str]) -> dict:
    module = netlist["modules"][arty_demo.TOP]
    cells = module["cells"]
    driver = {}
    for name, cell in cells.items():
        for port, direction in cell.get("port_directions", {}).items():
            if direction == "output":
                for bit in cell["connections"].get(port, []):
                    driver[bit] = name
    keep: set[str] = set()

    def walk_clock(bit) -> None:
        for _ in range(input_gate.MAX_CLOCK_HOPS + 1):
            name = driver.get(bit)
            if name is None or name in keep:
                return
            keep.add(name)
            cell = cells[name]
            if cell["type"] not in input_gate.CLOCK_BUFFERS:
                return
            bit = cell["connections"].get("I", [None])[0]

    # A net tied to a constant is removed by Yosys; the input gate reads its absence.
    present = [n for n in nets.values() if n in module["netnames"]]
    for net_name in present:
        for bit in module["netnames"][net_name]["bits"]:
            name = driver.get(bit)
            if name is None:
                continue
            keep.add(name)
            cell = cells[name]
            if cell["connections"].get("C"):
                walk_clock(cell["connections"]["C"][0])
            pin = input_gate.ASYNC_PINS.get(cell["type"])
            if pin and cell["connections"].get(pin):
                clear = driver.get(cell["connections"][pin][0])
                if clear is not None:
                    keep.add(clear)
    bits = {b for name in keep for conn in cells[name]["connections"].values() for b in conn} | {
        b for n in present for b in module["netnames"][n]["bits"]
    }
    return {
        "comment": "Yosys netlist of arty_demo cut by scripts/demo_build_fragments.py",
        "modules": {
            arty_demo.TOP: {
                "ports": {
                    n: {"direction": p["direction"], "bits": p["bits"]}
                    for n, p in module["ports"].items()
                },
                "netnames": {
                    n: {"bits": v["bits"]}
                    for n, v in module["netnames"].items()
                    if bits.intersection(v["bits"])
                },
                "cells": {
                    name: {
                        "type": cells[name]["type"],
                        "parameters": {
                            k: v
                            for k, v in cells[name].get("parameters", {}).items()
                            if k.startswith("IS_") and k.endswith("_INVERTED")
                        },
                        "port_directions": cells[name]["port_directions"],
                        "connections": cells[name]["connections"],
                    }
                    for name in sorted(keep)
                },
            }
        },
    }


def _one_line_per_entry(slim: dict) -> str:
    """The cut netlist as JSON with each port, net and cell on a line of its own."""
    ((top, module),) = slim["modules"].items()
    sections = []
    for key in ("ports", "netnames", "cells"):
        entries = ",\n".join(
            f"   {json.dumps(name)}: {json.dumps(value, sort_keys=True)}"
            for name, value in sorted(module[key].items())
        )
        sections.append(f"  {json.dumps(key)}: {{\n{entries}\n  }}")
    body = ",\n".join(sections)
    return (
        f'{{"comment": {json.dumps(slim["comment"])},\n "modules": {{{json.dumps(top)}: {{\n'
        f"{body}\n}}}}}}\n"
    )


def _instance(top_v: str, nets: dict[str, str]) -> str:
    block = re.search(
        rf"^\w+\s+{re.escape(PROJECT_INSTANCE)}\s*\(.*?^\);\n", top_v, re.MULTILINE | re.DOTALL
    )
    assert block, "no project instance"
    assigns = [
        ln
        for ln in top_v.splitlines()
        if re.match(rf"^assign ({'|'.join(map(re.escape, nets.values()))}) = ", ln)
    ]
    return "// Cut from the generated arty_demo.v (scripts/demo_build_fragments.py).\n" + (
        "\n".join(assigns) + "\n\n" + block.group(0)
    )


def _nextpnr(openxc7: Path) -> str:
    olog = (openxc7 / "build.log").read_text().splitlines()
    return "\n".join(ln for ln in olog if NEXTPNR.match(ln)) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="")
    ap.add_argument("--vivado", type=Path)
    ap.add_argument("--openxc7", type=Path)
    ap.add_argument("--nextpnr-only")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    written = []
    if args.nextpnr_only:
        (OUT / args.nextpnr_only).write_text(_nextpnr(args.openxc7))
        written.append(OUT / args.nextpnr_only)
        args.vivado = args.openxc7 = None
    pre = args.prefix
    if args.vivado:
        vivado = args.vivado
        vlog = (vivado / "build.log").read_text().splitlines()
        facts = "\n".join(ln for ln in vlog if FACT.match(ln)) + "\n"
        (OUT / f"{pre}vivado-facts.log").write_text(facts)
        written.append(OUT / f"{pre}vivado-facts.log")
        for name in ("check_timing.rpt", "project-inputs.rpt", "utilization.rpt"):
            target = OUT / f"{pre}vivado-{name.replace('_', '-')}"
            text = (vivado / name).read_text()
            target.write_text(_report(vivado / name) if text.startswith("Copyright") else text)
            written.append(target)
    if args.openxc7:
        openxc7 = args.openxc7
        (OUT / f"{pre}nextpnr.log").write_text(_nextpnr(openxc7))
        stat = (openxc7 / "utilization-yosys.txt").read_text()
        (OUT / f"{pre}yosys-utilization.txt").write_text(stat)
        top_v = (openxc7 / "litex" / "gateware" / f"{arty_demo.TOP}.v").read_text()
        nets = input_gate.input_nets(top_v, PROJECT_INSTANCE)
        netlist = json.loads((openxc7 / f"{arty_demo.TOP}.json").read_text())
        slim = _slim_netlist(netlist, nets)
        (OUT / f"{pre}yosys-project-inputs.json").write_text(_one_line_per_entry(slim))
        clock = input_gate.instance_connections(top_v, PROJECT_INSTANCE)["clk"]
        # The instance, and the assigns of its input nets and of its clock net.
        (OUT / f"{pre}dvd-top-instance.v").write_text(_instance(top_v, {**nets, "clk": clock}))
        written += [
            OUT / f"{pre}{n}"
            for n in (
                "nextpnr.log",
                "yosys-utilization.txt",
                "yosys-project-inputs.json",
                "dvd-top-instance.v",
            )
        ]
    for path in written:
        print(f"{path.name}: {path.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
