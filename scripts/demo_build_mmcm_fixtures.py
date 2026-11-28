# SPDX-License-Identifier: Apache-2.0
"""Cut the demo build's MMCM fixtures from real openXC7 bitstreams, decoded with `bit2fasm`.

    uv run python scripts/demo_build_mmcm_fixtures.py PROBE_DIR NAME=DIR:DIVCLK:MULT:DIV ...

`PROBE_DIR` holds `scripts/mmcm_encoding_probe.py`'s cases (`[c<divclk>_]m<mult>_d<div>/`, each
with `open.decoded.fasm`); each `NAME=DIR:...` is a `tt_harness.demo_build` openXC7 out dir
(its `arty_demo.decoded.fasm`) and the setting it was built for. The first such build's MMCM
tile is written too. Writes, under `tests/data/demo_build/`:

- `nextpnr-mmcm-dividers.json`: per case, the setting and every divider field (the fields
  `tt_harness.mmcm_fasm.nextpnr_dividers` covers) the bitstream sets to a non-zero value, as
  `clock_build.mmcm_values` reads them;
- `openxc7-dvd-mmcm.fasm`: the lines of the first build's decoded FASM in its MMCM's tile (the
  site's features and the tile's routing), which the bitstream gate reads.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from tt_harness import clock_build as cb
from tt_harness import mmcm_fasm

OUT = Path(__file__).resolve().parent.parent / "tests" / "data" / "demo_build"
_CASE = re.compile(r"(?:c(?P<divclk>\d+)_)?m(?P<mult>[\d.]+)_d(?P<div>[\d.]+)")


def _fields(fasm: str) -> dict[str, int]:
    # Every field name the encoder can write, for any setting.
    names = set(mmcm_fasm.nextpnr_dividers(1, 2.125, 2.125)) | set(
        mmcm_fasm.nextpnr_dividers(2, 3.0, 3.0)
    )
    values = cb.mmcm_values(fasm)
    return {k: v for k, v in sorted(values.items()) if k in names and v}


def main() -> int:
    probe = Path(sys.argv[1])
    cases = []
    for case in sorted(probe.iterdir()):
        m = _CASE.fullmatch(case.name)
        if m is None:
            continue
        cases.append(
            {
                "name": f"mmcm_encoding_probe {case.name}",
                "divclk": int(m["divclk"] or 1),
                "mult": float(m["mult"]),
                "div": float(m["div"]),
                "fields": _fields((case / "open.decoded.fasm").read_text()),
            }
        )
    first_tile = None
    for arg in sys.argv[2:]:
        name, spec = arg.split("=", 1)
        out_dir, divclk, mult, div = spec.split(":")
        fasm = (Path(out_dir) / "arty_demo.decoded.fasm").read_text()
        cases.append(
            {
                "name": f"demo build {name}",
                "divclk": int(divclk),
                "mult": float(mult),
                "div": float(div),
                "fields": _fields(fasm),
            }
        )
        if first_tile is None:
            (tile,) = mmcm_fasm.mmcm_tiles(fasm)
            lines = [ln for ln in fasm.splitlines() if ln.startswith(tile + ".")]
            first_tile = (
                f"# The MMCM tile of the decoded openXC7 bitstream of the demo build {name}\n"
                "# (scripts/demo_build_mmcm_fixtures.py).\n" + "\n".join(lines) + "\n"
            )
    (OUT / "nextpnr-mmcm-dividers.json").write_text(json.dumps(cases, indent=1) + "\n")
    if first_tile is not None:
        (OUT / "openxc7-dvd-mmcm.fasm").write_text(first_tile)
    print(f"{len(cases)} cases")
    return 0


if __name__ == "__main__":
    sys.exit(main())
