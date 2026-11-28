# SPDX-License-Identifier: Apache-2.0
"""Save what Vivado reads back of the clock inversion of the flip-flops driving the project's
inputs, from routed demo build checkpoints, as `tests/data/input_gate/vivado-inversion.txt`.

    uv run python scripts/vivado_inversion_dump.py NAME=OUT_DIR ...

Each OUT_DIR is a `tt_harness.demo_build` Vivado output directory (its `arty_demo.dcp` and
`litex/gateware/arty_demo.v`). For each, Vivado opens the checkpoint and writes, per
flip-flop driving a project input, its `IS_C_INVERTED` exactly as `get_property` returns it
(in braces: empty for an inferred flip-flop) and whether `list_property` lists it, then the
input gate's own report (`input_gate.vivado_tcl`) of the same design. The test feeds the
report through `input_gate.parse_vivado_clocks` and checks it against the raw values.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tt_harness import input_gate, tools
from tt_harness.boards import arty_demo
from tt_harness.core.slot import PROJECT_INSTANCE

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "data" / "input_gate" / "vivado-inversion.txt"
DUMP = """\
set f [open {{{path}}} w]
foreach name [list {nets}] {{
    foreach net [get_nets -quiet [list $name "$name\\[*\\]"]] {{
        foreach d [get_pins -quiet -leaf -filter {{DIRECTION == OUT}} -of_objects $net] {{
            set cell [get_cells -of_objects $d]
            set ref [get_property REF_NAME $cell]
            if {{[lsearch {{FDRE FDSE FDCE FDPE}} $ref] < 0}} {{ continue }}
            set listed [expr {{[lsearch -exact [list_property $cell] IS_C_INVERTED] >= 0}}]
            puts $f "dump: net $net cell $cell ref $ref IS_C_INVERTED {{[get_property -quiet IS_C_INVERTED $cell]}} listed $listed"
        }}
    }}
}}
close $f
"""


def main() -> int:
    settings = tools.vivado_settings()
    if settings is None:
        raise SystemExit(f"Vivado not found at {tools.VIVADO_SETTINGS}")
    work = ROOT / "tmp" / "vivado-inversion"
    work.mkdir(parents=True, exist_ok=True)
    sections = []
    for arg in sys.argv[1:]:
        name, out_dir = arg.split("=", 1)
        out_dir = Path(out_dir).resolve()
        top_v = (out_dir / "litex" / "gateware" / f"{arty_demo.TOP}.v").read_text()
        nets = input_gate.input_nets(top_v, PROJECT_INSTANCE)
        dump, report = work / f"{name}.dump", work / f"{name}.rpt"
        tcl = work / f"{name}.tcl"
        tcl.write_text(
            f"open_checkpoint {{{out_dir / (arty_demo.TOP + '.dcp')}}}\n"
            + DUMP.format(path=dump, nets=" ".join(nets.values()))
            + input_gate.vivado_tcl(nets, str(report))
        )
        shell = (
            f'source "{settings}" && exec vivado -mode batch -nojournal '
            f'-log "{work / (name + ".log")}" -source "{tcl}"'
        )
        subprocess.run(["bash", "-c", shell], cwd=work, check=True)
        sections.append(
            f"# {name}\n" + dump.read_text() + report.read_text()
        )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        "# Vivado's read-back of IS_C_INVERTED and the input gate's report, per routed demo\n"
        "# build (scripts/vivado_inversion_dump.py).\n" + "".join(sections)
    )
    print(OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
