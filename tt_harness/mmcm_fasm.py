# SPDX-License-Identifier: Apache-2.0
"""What a decoded bitstream (FASM text from `bit2fasm`) says about its MMCM's feedback.

An MMCM locks only if its CLKFBIN pin sees its own CLKFBOUT. With CLKFBOUT wired straight
to CLKFBIN that is the tile's dedicated connection, a routing pip beside the MMCM site:

    <CMT tile>.CMT_LR_LOWER_B_MMCM_CLKFBIN.CMT_LR_LOWER_B_CLKFBOUT2IN

nextpnr-xilinx 0.8.2 instead takes CLKFBIN off the net and ties it to VCC when the MMCM's
COMPENSATION is "INTERNAL" or absent (`xilinx/pack_clocking_xc7.cc`, lines 98 to 104); the
bitstream then has `...MMCM_CLKFBIN.CMT_L_LOWER_B_CLK_IN3_INT`, a pin of the fabric
interconnect, and the MMCM never locks (measured: docs/results/2026-11-spike-b-project-clock.md).
No tool reports it, and the MMCM site's own features (`.MMCME2_ADV.`) are the same either
way, so the check has to look at the tile's routing features.

The tile and the pip names are read from the FASM itself (the tile is the one that holds the
`MMCME2_ADV` features; the pip is the one whose destination ends in `MMCM_CLKFBIN`), so the
same code serves the left and right CMT columns and both boards.
"""

from __future__ import annotations

import re

DEDICATED = "CLKFBOUT2IN"  # the source wire's name ends with this
_SITE = re.compile(r"^(\S+?)\.MMCME2_ADV\.", re.MULTILINE)


class FeedbackError(ValueError):
    """The bitstream's MMCM does not take its feedback from its own CLKFBOUT."""


def mmcm_tiles(fasm: str) -> list[str]:
    """The tiles that hold an MMCM in use, in order of first appearance."""
    return list(dict.fromkeys(_SITE.findall(fasm)))


def tile_routing(fasm: str, tile: str) -> set[str]:
    """The tile's routing features (`destination.source`), without the MMCM site's own."""
    lead = tile + "."
    return {
        line.strip()[len(lead) :]
        for line in fasm.splitlines()
        if line.startswith(lead) and ".MMCME2_ADV." not in line
    }


def feedback_source(fasm: str) -> tuple[str, str]:
    """`(tile, source wire)` of the pip into the MMCM's CLKFBIN.

    Raises `FeedbackError` unless the FASM has exactly one MMCM and exactly one such pip:
    with none, CLKFBIN is unconnected in the bitstream.
    """
    tiles = mmcm_tiles(fasm)
    if len(tiles) != 1:
        raise FeedbackError(f"expected one MMCM in the bitstream, found {len(tiles)}: {tiles}")
    (tile,) = tiles
    sources = sorted(
        source
        for destination, _, source in (f.partition(".") for f in tile_routing(fasm, tile))
        if destination.endswith("MMCM_CLKFBIN")
    )
    if len(sources) != 1:
        raise FeedbackError(
            f"expected one source for the MMCM's CLKFBIN in tile {tile}, found {sources}"
        )
    return tile, sources[0]


def check_feedback(fasm: str) -> str:
    """The feedback source's name, if it is the MMCM's own CLKFBOUT; else `FeedbackError`."""
    tile, source = feedback_source(fasm)
    if not source.endswith(DEDICATED):
        why = (
            "a pin of the fabric interconnect (nextpnr-xilinx ties it to VCC unless "
            'COMPENSATION is an explicit "ZHOLD")'
            if source.endswith("_INT")
            else "not the dedicated CLKFBOUT connection"
        )
        raise FeedbackError(
            f"the MMCM in tile {tile} takes CLKFBIN from {source}, {why}: it cannot lock"
        )
    return source


# The dividers as nextpnr-xilinx writes them ----------------------------------------------------

# Each counter: (register 1, register 2, the register holding its fraction's falling-edge
# fields). XAPP888 Tables 5 and 7: CLKOUT0's are in CLKOUT5, CLKFBOUT's in CLKOUT6. DIVCLK has
# one register and no fraction.
COUNTERS = {
    "DIVCLK": ("DIVCLK_DIVCLK", None, None),
    "CLKFBOUT": ("CLKFBOUT_CLKOUT1", "CLKFBOUT_CLKOUT2", "CLKOUT6_CLKOUT2_FRACTIONAL"),
    "CLKOUT0": ("CLKOUT0_CLKOUT1", "CLKOUT0_CLKOUT2", "CLKOUT5_CLKOUT2_FRACTIONAL"),
}


class DividerError(ValueError):
    """The bitstream's MMCM dividers are not the ones the setting encodes to."""


def _counter(eighths: int, reg1: str, reg2: str | None, frac_reg: str | None) -> dict[str, int]:
    """One counter's fields as nextpnr-xilinx 0.8.2 writes them (`xilinx/fasm.cc`,
    `write_mmcm_clkout`, lines 1584 to 1657; docs/results/2026-11-spike-b-project-clock.md):
    the integer part `d` split `high = d // 2`, `low = d - high`, `EDGE` when they differ,
    `NO_COUNT` (and high = low = 1) for a divide of 1; a fraction takes one count off each and
    sets `FRAC`, `FRAC_EN`, `FRAC_WF_R` and, when `frac >> 1` is not 0, `FRAC_WF_F` and
    `PHASE_MUX_F` (`frac >> 1`) in `frac_reg`. Every field named is in the result, 0 if unset."""
    d, frac = divmod(eighths, 8)
    flags = reg2 if reg2 is not None else reg1
    out = {
        f"{reg1}_HIGH_TIME": 0,
        f"{reg1}_LOW_TIME": 0,
        f"{flags}_EDGE": 0,
        f"{flags}_NO_COUNT": 0,
    }
    if reg2 is not None:
        out.update({f"{reg2}_FRAC": 0, f"{reg2}_FRAC_EN": 0, f"{reg2}_FRAC_WF_R": 0})
        out.update({f"{frac_reg}_FRAC_WF_F": 0, f"{frac_reg}_PHASE_MUX_F": 0})
    if d == 1 and frac == 0:
        out.update({f"{reg1}_HIGH_TIME": 1, f"{reg1}_LOW_TIME": 1, f"{flags}_NO_COUNT": 1})
        return out
    high = d // 2
    low = d - high
    out[f"{flags}_EDGE"] = int(high != low)
    if frac:
        if reg2 is None:
            raise ValueError(f"{reg1} has no fractional divide")
        high, low = high - 1, low - 1
        out.update({f"{reg2}_FRAC": frac, f"{reg2}_FRAC_EN": 1, f"{reg2}_FRAC_WF_R": 1})
        if frac >> 1:
            out.update({f"{frac_reg}_FRAC_WF_F": 1, f"{frac_reg}_PHASE_MUX_F": frac >> 1})
    out[f"{reg1}_HIGH_TIME"], out[f"{reg1}_LOW_TIME"] = high, low
    return out


def nextpnr_dividers(divclk: int, mult: float, div: float) -> dict[str, int]:
    """The MMCME2_ADV divider fields nextpnr-xilinx writes for DIVCLK_DIVIDE `divclk`,
    CLKFBOUT_MULT_F `mult` and CLKOUT0_DIVIDE_F `div` (multiples of 1/8), keyed as
    `clock_build.mmcm_values` reads a decoded bitstream (a field absent from it is 0)."""
    out: dict[str, int] = {}
    for name, value in (("DIVCLK", divclk), ("CLKFBOUT", mult), ("CLKOUT0", div)):
        eighths = value * 8
        if eighths != int(eighths):
            raise ValueError(f"{name} {value} is not a multiple of 1/8")
        out.update(_counter(int(eighths), *COUNTERS[name]))
    return out


def check_dividers(values: dict[str, int], divclk: int, mult: float, div: float) -> None:
    """`DividerError` naming every field of `values` (`clock_build.mmcm_values` of a decoded
    bitstream) that is not what nextpnr-xilinx writes for the setting."""
    want = nextpnr_dividers(divclk, mult, div)
    wrong = {k: (values.get(k, 0), v) for k, v in sorted(want.items()) if values.get(k, 0) != v}
    if wrong:
        raise DividerError(
            f"the MMCM's dividers in the bitstream are not the setting's (DIVCLK {divclk}, "
            f"MULT {mult}, DIV {div}): "
            + ", ".join(f"{k} is {got}, not {exp}" for k, (got, exp) in wrong.items())
        )
