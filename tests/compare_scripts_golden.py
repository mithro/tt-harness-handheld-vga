# SPDX-License-Identifier: Apache-2.0
"""The compare build's generated clock scripts, rendered for golden comparison.

`render()` gives, per fixture, the text the compare build (`tt_harness.build`) writes for
Vivado (`vivado_clocks_tcl`) and nextpnr-xilinx (`_PREPACK`), and what
`tt_harness.project_clocks` makes of the derived-clock fixtures in `tests/data/golden/compare/`
(`classify`, `vivado_constraints`). Paths that depend on the machine are replaced by fixed
placeholders. `tests/test_compare_scripts_golden.py` compares the result with the stored
files byte for byte. Run this file to write them:

    uv run python tests/compare_scripts_golden.py
"""

from __future__ import annotations

import sys
from pathlib import Path

from tt_harness import build
from tt_harness import project_clocks as pc
from tt_harness.boards import arty
from tt_harness.build import ClockPlan

GOLDEN = Path(__file__).parent / "data" / "golden" / "compare"
OUT = Path("/golden/out")

PLANS = {
    "settle2": build.clock_plan(arty, settle=2),
    "settle3": build.clock_plan(arty),
    "settle5": build.clock_plan(arty, settle=5),
    "sys100-pclk125-settle2": ClockPlan(sys_mhz=100.0, pclk_mhz=125.0, settle=2),
    "sys100-pclk20-settle3": ClockPlan(sys_mhz=100.0, pclk_mhz=20.0, settle=3),
}


def _placeholders(text: str) -> str:
    return text.replace(sys.executable, "<python>").replace(
        str(Path(pc.__file__)), "<project_clocks.py>"
    )


def render() -> dict[str, str]:
    out: dict[str, str] = {}
    for name, plan in PLANS.items():
        out[f"vivado-clocks-{name}.tcl"] = _placeholders(build.vivado_clocks_tcl(plan, arty, OUT))
        out[f"prepack-{name}.py.txt"] = build._PREPACK.format(
            input_port=arty.SYS_CLK_PORT,
            sys_mhz=plan.sys_mhz,
            pclk_bufg=arty.BUFG_NAME,
            pclk_mhz=plan.pclk_mhz,
        )
    for roots in sorted(GOLDEN.glob("roots-*.txt")):
        stem = roots.stem.removeprefix("roots-")
        found = pc.parse_roots(roots.read_text())
        out[f"classify-{stem}.txt"] = "".join(
            f"{name}: {c!r}\n" for name, c in pc.classify(found, "pclk").items()
        )
        for plan_name in ("settle3", "sys100-pclk20-settle3"):
            period = PLANS[plan_name].pclk_period_ns
            out[f"constraints-{stem}-{plan_name}.tcl"] = pc.vivado_constraints(
                found, f"{arty.BUFG_NAME}/O", period, "pclk"
            )
    return out


if __name__ == "__main__":
    GOLDEN.mkdir(parents=True, exist_ok=True)
    for name, text in render().items():
        (GOLDEN / name).write_text(text)
        print(GOLDEN / name)
