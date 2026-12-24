# SPDX-License-Identifier: Apache-2.0
"""Demo builds: `HarnessSoC` with one project, for the Arty, with openXC7 or Vivado.

`build(project_id, demo_json, board, toolchain, out_dir)` validates `demo.json`, generates the
SoC with its firmware in the ROM (`tt_harness.boards.arty_demo`), implements it, and passes
every gate below before it leaves a bitstream at `DemoBuildResult.bitstream`. On any failure
no bitstream is left there.

Clock domains, the same in both flows:

- `osc`: the 100 MHz oscillator through a BUFG; it clocks only the `sys` divider;
- `sys`: 50 MHz, the divider's output through a BUFG; the CPU and the `sys` side of every
  crossing;
- `project`: `clock_hz` of `demo.json` from the slot's `ProjectClock` (MMCME2_ADV, then a BUFG
  for the free-running copy and a BUFGCE for the project); asynchronous to `sys`.

`osc` and `sys` are related (`SYNCHRONOUS`): their paths, such as the divider's own toggle,
are timed at the real edge spacing and must meet it, and are not crossings. `osc` may have
no data paths of its own: Vivado starts none at the divider's output, the `sys` clock's
source pin.

The gates, each of which fails the build:

1. Clocks. Every clock is constrained, at the frequency it has: `osc` 100 MHz, `sys` 50 MHz,
   `project` the MMCM setting's exact frequency, which must be within 0.1% of `clock_hz`
   (`check_clock`; the solver never substitutes a nearby setting, and the tool's own figure
   for the clock must be that setting's). A clock the tool timed at a default, a clock net
   with no known source, or (Vivado) any `check_timing` item in `build.VIVADO_CHECKS` is an
   unconstrained domain.
2. Timing within each domain, and between `osc` and `sys`: worst setup (and, Vivado, hold)
   slack not negative.
3. Crossings. Every path between two domains must start at a register marked `CDC_SOURCE`
   and end at one marked `CDC_SYNC` (`tt_harness.core.cdc`: the crossings' own registers,
   marked where they are made). Those paths are constrained as bounded data paths of one
   period of the faster of `sys` and `project` (`budget_ns`): `set_max_delay
   -datapath_only` in Vivado, and in the open flow nextpnr's worst data-path delay of each
   clock pair checked against the same budget. No false path and no clock group is set.
   - Vivado: from the routed design, every endpoint of each ordered clock pair (its worst
     path), and every path from an unmarked clock pin of the source clock (pins, not cells:
     a block RAM's two ports are on two clocks).
   - openXC7: from Yosys's netlist (the one nextpnr-xilinx reads), every sequential cell's
     data inputs are traced back through combinational cells to the registers they come
     from (`tt_harness.demo_netlist.netlist_crossings`). A block RAM's ports each belong to their own clock, so the
     framebuffer (written in `project`, read in `sys`) passes only as block RAM; as
     distributed RAM its read would be an unmarked path from `project`.
   - The project family: a clock the project derives from its own flip-flop on `project`
     (a root, `project_clkN`) is one family with `project`. A path between two clocks of
     the family is not a crossing: it is timed as the compare build times its project
     clocks (`tt_harness.project_clocks`; Vivado by the root's generated clock and its
     bounds, nextpnr against one project period, half of it with a falling-edge user or a
     root not of the `register` class). Every path between a clock of the family and `sys`
     or `osc` is a crossing as above. A root must be signed off by
     `project_clocks.classify`; any other clock source is an unconstrained domain.
4. The project's inputs (`tt_harness.input_gate`): each a constant or the direct output of a
   flip-flop on the project clock (the BUFGCE output, reached from MMCME2_ADV.CLKOUT0).
5. The part: LUT, FF and block RAM tiles within the XC7A35T's (`arty_demo.PART_LIMITS`,
   `check_part`), from Vivado's routed utilisation; from Yosys's mapped cells before place
   and route (LUT sites counted per cell, an upper bound) and nextpnr-xilinx's placed FF and
   block RAM after. nextpnr-xilinx's chip database offers more than the part has, so a
   design it places can still be refused.
6. Feedback: the bitstream is decoded (`clock_build.decode_bitstream`) and the MMCM's CLKFBIN
   must come from its own CLKFBOUT (`mmcm_fasm.check_feedback`). Only then does the
   bitstream get its name (`release_bitstream`).

`clock_hz` 0 (the clock stopped): the SoC has no MMCM and the slot ties the project clock
net to 0 (`assign project_clk = 1'd0;` in the generated top, which the build requires). The
gates then expect the domains `osc` and `sys` only, no project clock in either tool, and no
crossing; the 0.1% check and the crossing budget do not apply (`LIMIT_STOPPED_CLOCK`,
`LIMIT_STOPPED_BUDGET`). The input gate requires every project input to be a constant or a
flip-flop whose clock pin is that constant 0, not inverted: Vivado's ground net `<const0>`
on the routed design's `C` pin, and on Yosys's netlist the constant bit `0`
(`input_gate.yosys_constant_clocks`). The part gate applies unchanged. Vivado leaves the
flip-flops on the constant clock untimed and lists them under `check_timing`'s
unconstrained internal endpoints "due to constant clock"; those, and no other, are allowed.
nextpnr-xilinx packs the constant clock as one of its constant nets (`$PACKER_VCC_NET` in the
dvd build) and times it at its default: a constant net's clock and path lines are
skipped, and only in a stopped build (`NEXTPNR_CONSTANT_NETS`). Both are
`LIMIT_STOPPED_UNTIMED`. The bitstream gate requires that the decoded bitstream has no
MMCM in use.

Files under `out_dir`: `build.log` (every tool's output and the gates' findings), `litex/`
(the generated SoC: `gateware/arty_demo.v`, the memory init files, `software/` with the
firmware), `pins.xdc`, the scripts and reports of the flow, and on success `arty_demo.bit`
and its record `arty_demo.build.json`: the identity (`build_identity`: the project, its
commit and sources, the SHA-256 of `demo.json`, the board, toolchain and part,
`atspeed_clocks`, the harness, tool and package versions), the SHA-256 of the firmware and
the bitstream, `clock_hz` and the achieved clock (a fraction), `mmcm` (the setting; null
with the clock stopped), `timing`, `crossings`, `feedback_source`, `input_drivers`,
`resources`, `limitations`, `source_rewrites`, `language` and `prescreen_flagged`. A
running Vivado build adds `mmcm_readback`:
the routed MMCM's `COMPENSATION`, `DIVCLK_DIVIDE`, `CLKFBOUT_MULT_F`, `CLKOUT0_DIVIDE_F` and
`CLKIN1_PERIOD` as Vivado reads them back; it is absent from every other build.

Reuse. The record starts with the build's identity (`build_identity`): everything that
decides the bitstream. `build` called again with an identity equal to the recorded one, and
a bitstream that still hashes to the recorded `bitstream_sha256`, builds nothing and returns
the recorded result (`DemoBuildResult.reused`); any difference, a missing or unreadable
record, or a changed bitstream is a full build. There is no switch: the identity alone
decides.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from importlib import metadata
from pathlib import Path

from tt_harness import __version__, input_gate, mmcm_fasm, pool, prescreen, tools, verilate
from tt_harness import build as compare_build
from tt_harness import clock_build as cb
from tt_harness import project_clocks as pc
from tt_harness.boards import arty_demo
from tt_harness.build import (
    CHIPDB,
    LIMIT_NO_DSP,
    LIMIT_NO_HOLD,
    NEXTPNR_FMAX,
    PRJXRAY_DB,
    SYNTH_XILINX_OPTIONS,
    SYSTEMVERILOG,
    VERILOG,
    VIVADO_CHECKS,
    BuildError,
    InputDriverError,
    Limitations,
    TimingDomain,
    TimingError,
    _vivado_rewritten_sources,
    nettype_retry,
    undeclared_symbols,
)
from tt_harness.core import cdc
from tt_harness.core.clocking import MmcmSetting
from tt_harness.core.slot import PROJECT_INSTANCE
from tt_harness.demo_netlist import (
    _LUTRAM,
    FLIP_FLOPS,
    NONE_ROLE,
    OSC,
    PROJECT,
    SYS,
    CrossingError,
    check_netlist_crossings,
    netlist_crossings,
)
from tt_harness.demo_scripts import PREPACK, vivado_constraints, vivado_facts
from tt_harness.fetch import Sources
from tt_harness.manifest import Project
from tt_harness.soc import core, firmware

BOARDS = {arty_demo.NAME: arty_demo}
TOOLCHAINS = ("openxc7", "vivado")
LOG_NAME = "build.log"
MAX_JOBS = 16
STEP_TIMEOUT_S = 3 * 3600
NEXTPNR_SEEDS = 3
CLOCK_TOLERANCE = Fraction(1, 1000)  # 0.1%
# `sys` is made from `osc` (a divider): their paths are synchronous, timed by the tools at
# the real edge spacing, and are not crossings. Every other pair of domains is.
SYNCHRONOUS = frozenset({OSC, SYS})
# `osc` clocks only the divider, whose output pin is the `sys` clock: it may have no data
# paths of its own (Vivado does not start one at a clock's source pin).
MAY_HAVE_NO_PATHS = (OSC,)
# How far a tool's figure for a clock may be from the setting's: Vivado prints periods to
# three decimals (ns), nextpnr frequencies to two (MHz).
PERIOD_SLACK_NS = 1e-3
MHZ_SLACK = 0.01

# What a build does not establish, in fixed wording; `DemoBuildResult.limitations` (the
# standing openXC7 facts LIMIT_NO_HOLD and LIMIT_NO_DSP are `tt_harness.build`'s).
LIMIT_CROSS = (
    "openXC7: crossings are checked as nextpnr's worst data-path delay per clock pair against "
    "the budget, not per path; which paths cross is checked on the Yosys netlist"
)
LIMIT_ASYNC_REG = (
    "openXC7: ASYNC_REG is not passed to nextpnr-xilinx, which does not place synchroniser "
    "flops together"
)
LIMIT_DERIVED_CLOCK = (
    "openXC7: derived clock on general routing: root insertion delay and skew not included in "
    "the family-path budget; hold not checked"
)
LIMIT_STOPPED_CLOCK = (
    "clock_hz 0: the 0.1% project clock check does not apply (the project clock is stopped: "
    "no MMCM)"
)
LIMIT_STOPPED_BUDGET = (
    "clock_hz 0: the crossing budget does not apply (no project clock domain, no crossings)"
)
LIMIT_STOPPED_UNTIMED = (
    "clock_hz 0: the endpoints on the stopped (constant) project clock are not timed"
)
# nextpnr-xilinx's constant nets: a clock pin tied to a constant is on one of them.
NEXTPNR_CONSTANT_NETS = ("$PACKER_VCC_NET", "$PACKER_GND_NET")
# The stopped project clock as the gates see it: the constant 0 (`input_gate.CONST0_NET`).
STOPPED_CLOCK_NET = input_gate.CONST0_NET
NO_MMCM = "none (the project clock is stopped: no MMCM)"


class ProjectClockError(BuildError):
    """The project clock is not the one demo.json asks for (within 0.1%)."""


@dataclass(frozen=True)
class DemoBuildResult:
    bitstream: Path
    board: str
    toolchain: str
    part: str
    project: str
    clock_hz: int  # demo.json's
    achieved_clock_hz: Fraction  # the MMCM setting's exact frequency
    # Per clock (`osc`, `sys`, `project`) and per crossing pair (`sys->project`, ...).
    timing: dict[str, TimingDomain]
    feedback_source: str  # the wire the decoded bitstream feeds CLKFBIN from
    # (project input, what drives it): `input_gate.summary`.
    input_drivers: tuple[tuple[str, str], ...]
    crossings: dict[str, int]  # "a->b" -> how many paths (endpoints) the check saw
    resources: dict[str, float]  # LUT, FF, RAMB36, RAMB18, ...
    log: Path
    # The pre-screen (`tt_harness.prescreen`) flagged latches, loops or clocks made in logic:
    # a mismatch on this design is `nondeterministic` (`tt_harness.verdict`).
    prescreen_flagged: bool
    # N of the boot at-speed check (`info_atspeed_clocks`): the reference's clock count.
    atspeed_clocks: int
    limitations: Limitations = ()
    language: str = VERILOG
    source_rewrites: tuple[tuple[str, int], ...] = ()
    # True when `build` found this build already made with the same identity and built
    # nothing (`reusable`); every other field is then the record's.
    reused: bool = False


# Pure checks (tested on saved report fragments) -------------------------------------------------


def check_clock(clock_hz: int, achieved: Fraction, log: Path) -> None:
    """`ProjectClockError` unless `achieved` is within 0.1% of `clock_hz`; for `clock_hz` 0
    (stopped) unless `achieved` is 0 too, the 0.1% check not applying. A negative `clock_hz`
    never gets here: `demo.json`'s validator refuses it (`tt_harness.demo.validate`)."""
    if clock_hz == 0:
        if achieved != 0:
            raise ProjectClockError(
                f"clock_hz 0 asks for a stopped clock, but the SoC makes {float(achieved):.3f} Hz",
                log,
            )
        return
    error = abs(Fraction(achieved) - clock_hz) / clock_hz
    if error > CLOCK_TOLERANCE:
        raise ProjectClockError(
            f"the project clock is {float(achieved):.3f} Hz, {float(error) * 100:.3f}% from "
            f"clock_hz {clock_hz} (at most {float(CLOCK_TOLERANCE) * 100:g}%)",
            log,
        )


def budget_ns(achieved: Fraction) -> float:
    """The bound on every crossing's data path: one period of the faster of `sys` and the
    project clock."""
    return min(1e9 / arty_demo.SYS_CLK_FREQ, float(Fraction(10**9) / Fraction(achieved)))


def expected_mhz(achieved: Fraction) -> dict[str, float]:
    """Per domain the clock's frequency; with the project clock stopped (0) no `project`."""
    out = {OSC: arty_demo.OSC_HZ / 1e6, SYS: arty_demo.SYS_CLK_FREQ / 1e6}
    if achieved:
        out[PROJECT] = float(Fraction(achieved) / 10**6)
    return out


def _budget(achieved: Fraction, log: Path) -> float:
    """`budget_ns`, which a crossing needs: with the project clock stopped there is none."""
    if not achieved:
        raise TimingError("a crossing in a build with the project clock stopped", log)
    return budget_ns(achieved)


# `check_timing`'s list of the endpoints it leaves unconstrained because their clock is a
# constant: with the project clock stopped, the only constant clock.
_V_CONSTANT_ENDPOINTS = re.compile(
    r"^ There (?:are|is) (?P<n>\d+) pins? that (?:are|is) not constrained for maximum delay "
    r"due to constant clock\.",
    re.MULTILINE,
)


# Vivado report lines written by `VIVADO_FACTS`.
_V_CLOCK = re.compile(
    r"^tt-harness clock: (?P<name>\S+) period (?P<period>[\d.]+) generated (?P<gen>\d)$",
    re.MULTILINE,
)
_V_SLACK = re.compile(
    r"^tt-harness slack: (?P<name>\S+) (?P<kind>setup|hold) (?P<slack>-?[\d.]+|none)$",
    re.MULTILINE,
)
_V_CHECK = re.compile(r"^\d+\. checking (\w+) \((\d+)\)\s*$", re.MULTILINE)
_V_CROSS = re.compile(
    r"^tt-harness cross: (?P<a>\S+) -> (?P<b>\S+) start (?P<start>\S+) role (?P<srole>\S+)"
    r" end (?P<end>\S+) role (?P<erole>\S+) slack (?P<slack>-?[\d.]+|inf)"
    r" requirement (?P<req>-?[\d.]+|inf)$",
    re.MULTILINE,
)
_V_UNMARKED = re.compile(
    r"^tt-harness cross unmarked: (?P<a>\S+) -> (?P<b>\S+) start (?P<start>\S+)"
    r" end (?P<end>\S+)$",
    re.MULTILINE,
)
_V_CROSS_END = "tt-harness cross: end"
_V_MMCM = re.compile(r"^tt-harness mmcm: (?P<prop>\w+) (?P<value>\S+)$", re.MULTILINE)
_V_NO_MMCM = "tt-harness mmcm: none"
_V_PROJECT_NET = re.compile(r"^tt-harness project clock net: (?P<net>\S+)$", re.MULTILINE)


def _cross_offenders(rows: Iterable[tuple[str, str, str, str, str, str]]) -> list[str]:
    """(a, b, start, start role, end, end role) -> messages for paths outside the crossings."""
    out = []
    for a, b, start, srole, end, erole in rows:
        why = []
        if srole != cdc.CDC_SOURCE:
            why.append(f"starts at {start}, not a {cdc.CDC_SOURCE} register")
        if erole != cdc.CDC_SYNC:
            why.append(f"ends at {end}, not a {cdc.CDC_SYNC} register")
        if why:
            out.append(f"{a} -> {b}: {start} -> {end} " + " and ".join(why))
    return out


def parse_vivado(text: str, achieved: Fraction, log: Path) -> tuple[dict, dict[str, int]]:
    """Timing per clock and per crossing pair from a Vivado run's `tt-harness` lines and its
    `check_timing` report; and the number of crossing endpoints per pair.

    Raises `TimingError` for an unconstrained domain (a `check_timing` item, a missing or
    extra clock, a clock at the wrong period, a crossing whose requirement is not the
    budget), for negative slack, and `CrossingError` for a path between domains outside the
    marked registers.
    """
    checks = {m.group(1): int(m.group(2)) for m in _V_CHECK.finditer(text)}
    absent = [c for c in VIVADO_CHECKS if c not in checks]
    if absent:
        raise TimingError(f"Vivado: no check_timing figures for {absent}", log)
    bad = {c: checks[c] for c in VIVADO_CHECKS if checks[c]}
    if not achieved and "unconstrained_internal_endpoints" in bad:
        # The project clock stopped: its flip-flops are on a constant clock and untimed.
        constant = sum(int(m["n"]) for m in _V_CONSTANT_ENDPOINTS.finditer(text))
        if bad["unconstrained_internal_endpoints"] == constant:
            del bad["unconstrained_internal_endpoints"]
            _note(log, f"Vivado: {constant} endpoint(s) on the stopped project clock, untimed")
    if bad:
        raise TimingError(f"unconstrained: Vivado check_timing reports {bad}", log)
    want = {d: 1000.0 / mhz for d, mhz in expected_mhz(achieved).items()}
    roots = _vivado_roots(text, achieved, log)
    for name, root in roots.items():
        # `register`: -edges {1 3 5} of the project clock, twice its period; `derived`:
        # -divide_by 1, its period (`project_clocks.vivado_constraints`).
        want[name] = want[PROJECT] * (2 if root.classified.kind == pc.REGISTER else 1)
    clocks = {m["name"]: (float(m["period"]), m["gen"] == "1") for m in _V_CLOCK.finditer(text)}
    slacks: dict[tuple[str, str], float | None] = {}
    for m in _V_SLACK.finditer(text):
        slacks[(m["name"], m["kind"])] = None if m["slack"] == "none" else float(m["slack"])
    timing: dict[str, TimingDomain] = {}
    for name, (period, _generated) in clocks.items():
        wns, whs = slacks.get((name, "setup")), slacks.get((name, "hold"))
        if name not in want:
            # The MMCM's feedback clock: it clocks only the feedback pin.
            if wns is not None or whs is not None:
                raise TimingError(f"Vivado: unexpected clock {name} ({period} ns) has paths", log)
            continue
        if abs(period - want[name]) > PERIOD_SLACK_NS:
            raise ProjectClockError(
                f"Vivado: clock {name} has period {period} ns, not {want[name]:.4f} ns", log
            )
        if (wns is None) != (whs is None):
            raise TimingError(f"Vivado: clock {name} has only one of setup and hold paths", log)
        if wns is None or whs is None:
            if name not in MAY_HAVE_NO_PATHS:
                raise TimingError(
                    f"Vivado: clock {name} has no setup or hold paths of its own", log
                )
            continue
        timing[name] = TimingDomain(
            constraint_mhz=1000.0 / period,
            achieved_mhz=1000.0 / (period - wns),
            met=wns >= 0 and whs >= 0,
            kind="project" if in_project_family(name) else "sys",
            setup_slack_ns=wns,
            hold_slack_ns=whs,
            **(roots[name].fields() if name in roots else {}),
        )
    missing = [d for d in want if d not in clocks]
    if missing:
        raise TimingError(f"unconstrained: Vivado has no clock {missing}", log)
    if PROJECT not in want and PROJECT in clocks:
        raise TimingError("Vivado has a project clock, but the project clock is stopped", log)

    if _V_CROSS_END not in text.splitlines():
        raise TimingError("Vivado: the crossing report is incomplete (no end line)", log)
    rows, counts, worst = [], {}, {}
    synchronous: dict[str, tuple[float, float]] = {}
    family: dict[str, tuple[float, float]] = {}
    for m in _V_CROSS.finditer(text):
        key = f"{m['a']}->{m['b']}"
        req, slack = float(m["req"]), float(m["slack"])
        if in_project_family(m["a"]) and in_project_family(m["b"]):
            # Timed by the clocks' waveforms and project_clocks' bounds, not a crossing.
            if req == float("inf"):
                raise TimingError(f"unconstrained: {key} {m['start']} -> {m['end']}", log)
            if key not in family or slack < family[key][0]:
                family[key] = (slack, req)
            continue
        if {m["a"], m["b"]} == SYNCHRONOUS:
            if key not in synchronous or slack < synchronous[key][0]:
                synchronous[key] = (slack, req)
            continue
        rows.append((m["a"], m["b"], m["start"], m["srole"], m["end"], m["erole"]))
        counts[key] = counts.get(key, 0) + 1
        marked = m["srole"] == cdc.CDC_SOURCE and m["erole"] == cdc.CDC_SYNC
        budget = _budget(achieved, log)
        if marked and abs(req - budget) > PERIOD_SLACK_NS:
            raise TimingError(
                f"unconstrained: crossing {key} {m['start']} -> {m['end']} has requirement "
                f"{req} ns, not the budget {budget:.3f} ns",
                log,
            )
        if key not in worst or slack < worst[key][0]:
            worst[key] = (slack, req)
    for m in _V_UNMARKED.finditer(text):
        if {m["a"], m["b"]} != SYNCHRONOUS:
            rows.append((m["a"], m["b"], m["start"], NONE_ROLE, m["end"], "?"))
    offenders = _cross_offenders(rows)
    if offenders:
        raise CrossingError(
            f"{len(offenders)} path(s) between clock domains outside the crossings' registers: "
            + "; ".join(offenders[:20]),
            log,
        )
    for key, (slack, req) in sorted(worst.items()):
        timing[key] = TimingDomain(
            constraint_mhz=1000.0 / req,
            achieved_mhz=None,
            met=slack >= 0,
            kind="cross",
            setup_slack_ns=slack,
            requirement_ns=req,
        )
    for key, (slack, req) in sorted(synchronous.items()):
        timing[key] = TimingDomain(
            constraint_mhz=1000.0 / req,
            achieved_mhz=None,
            met=slack >= 0,
            kind="sys",
            setup_slack_ns=slack,
            requirement_ns=req,
        )
    for key, (slack, req) in sorted(family.items()):
        timing[key] = TimingDomain(
            constraint_mhz=1000.0 / req,
            achieved_mhz=None,
            met=slack >= 0,
            kind="project",
            setup_slack_ns=slack,
            requirement_ns=req,
        )
    if "Timing constraints are not met." in text:
        raise TimingError("Vivado reports timing constraints not met", log)
    failed = sorted(k for k, d in timing.items() if not d.met)
    if failed:
        raise TimingError(f"timing not met: {', '.join(failed)}", log)
    return timing, counts


def vivado_mmcm_props(text: str) -> dict[str, str]:
    """The routed MMCM's properties as Vivado reads them back (`VIVADO_FACTS`)."""
    return {m["prop"]: m["value"] for m in _V_MMCM.finditer(text)}


def vivado_mmcm(text: str, log: Path) -> Fraction:
    """The project clock the routed MMCM produces, from its read-back properties."""
    props = vivado_mmcm_props(text)
    try:
        mult = Fraction(props["CLKFBOUT_MULT_F"])
        div = Fraction(props["CLKOUT0_DIVIDE_F"])
        divclk = int(props["DIVCLK_DIVIDE"])
    except (KeyError, ValueError) as e:
        raise ProjectClockError(f"Vivado: cannot read the MMCM's properties: {props}", log) from e
    return Fraction(arty_demo.OSC_HZ) * mult / (divclk * div)


def vivado_no_mmcm(text: str, log: Path) -> None:
    """With the project clock stopped: the routed design has no MMCM (`tt-harness mmcm:
    none`, and no property), and no project clock net."""
    props, nets = vivado_mmcm_props(text), _V_PROJECT_NET.findall(text)
    if _V_NO_MMCM not in text.splitlines() or props or nets:
        raise ProjectClockError(
            f"Vivado: the project clock is stopped, but the routed design has an MMCM "
            f"({props or 'no line ' + repr(_V_NO_MMCM)}) or a project clock net ({nets})",
            log,
        )


def vivado_project_net(text: str, log: Path) -> str:
    nets = _V_PROJECT_NET.findall(text)
    if len(nets) != 1:
        raise InputDriverError(
            f"Vivado: expected one BUFGCE output net fed by MMCME2_ADV.CLKOUT0, found {nets}", log
        )
    return nets[0]


_N_CLOCK = re.compile(
    r"^tt-harness clock: domain (?P<domain>\S+) net '(?P<net>.*)' (?P<mhz>[\d.]+) MHz",
    re.MULTILINE,
)
_N_DELAY = re.compile(
    r"^Info: Max delay (?P<from>.+?)\s+->\s+(?P<to>.+?)\s*:\s+(?P<delay>[\d.]+) ns\s*$",
    re.MULTILINE,
)
_N_ROUTED = "Info: Routing complete."


# Clocks the project derives from its own flip-flops (roots) --------------------------------


# A root's domain: `tt_harness.project_clocks.clock_name`, numbered in the order the tool's
# script found them.
_ROOT_DOMAIN = re.compile(r"^project_clk\d+$")


def in_project_family(domain: str) -> bool:
    """`project` and every clock the project derives from it: one family, timed as the
    compare build times pclk and its project clocks; never a crossing among themselves."""
    return domain == PROJECT or bool(_ROOT_DOMAIN.match(domain))


@dataclass(frozen=True)
class Root:
    """A clock the project derives from the project clock, and where its edges can fall."""

    source: str  # the root: Vivado's pin, nextpnr's net
    classified: pc.Classified
    falling_users: bool = False  # openXC7: cells on its falling edge
    half_cycle: bool = False  # openXC7: cells on both edges (constrained at twice)

    def fields(self) -> dict:
        """The `TimingDomain` fields of its domain."""
        c = self.classified
        return {
            "root_kind": c.kind,
            "root_reason": c.reason,
            "root_gate_of": c.gate_of,
            "half_cycle": self.half_cycle,
        }


def classify_roots(text: str, sources: dict[str, str], log: Path) -> dict[str, pc.Classified]:
    """Each root domain's class (`project_clocks.classify`, the reference clock `project`)
    from the facts in `text`. `TimingError` unless the facts are for exactly these roots and
    every one is signed off: an unclassified root's timing would be an assumption."""
    facts = pc.classify(pc.parse_roots(text), PROJECT)
    if sorted(facts) != sorted(sources.values()):
        raise TimingError(
            f"unconstrained: the clocks the project makes ({sorted(sources.values())}) are not "
            f"the ones the facts describe ({sorted(facts)})",
            log,
        )
    out = {}
    for domain, source in sources.items():
        found = facts[source]
        if not found.signed_off:
            raise TimingError(
                f"unconstrained: {domain}, the clock {source} the project makes, is "
                f"{found.kind}: {found.reason}",
                log,
            )
        out[domain] = found
    return out


def family_budget_ns(
    achieved: Fraction, roots: Iterable[Root | None], project_falling: bool
) -> float:
    """The budget of a path between two clocks of the project family, as the compare build
    budgets one between pclk and a project clock: one project period, or half of it when
    either clock has a falling-edge user or is not of the `register` class."""
    period = float(Fraction(10**9) / Fraction(achieved))
    half = project_falling or any(
        r is not None and (r.falling_users or r.classified.kind != pc.REGISTER) for r in roots
    )
    return period / 2 if half else period


_N_ROOT = re.compile(
    r"^tt-harness clock: domain (?P<domain>project_clk\d+) net '(?P<net>.*)' [\d.]+ MHz "
    r"\(root driven by \S+ rising (?P<rise>\d+) falling (?P<fall>\d+)(?P<half> half-cycle)?\)",
    re.MULTILINE,
)
_N_PROJECT_USERS = re.compile(
    r"^tt-harness project clock users: net '.*' rising \d+ falling (?P<fall>\d+)$", re.MULTILINE
)


def _nextpnr_roots(text: str, achieved: Fraction, log: Path) -> dict[str, Root]:
    found = {m["domain"]: m for m in _N_ROOT.finditer(text)}
    if found and not achieved:
        raise TimingError(
            f"nextpnr: clocks made from a stopped project clock: {sorted(found)}", log
        )
    classes = classify_roots(text, {d: m["net"] for d, m in found.items()}, log)
    return {
        d: Root(m["net"], classes[d], int(m["fall"]) > 0, bool(m["half"])) for d, m in found.items()
    }


# `project_clocks.vivado_constraints`'s line for each clock it writes, as Vivado prints it:
# `$tt_root(<n>)` substituted, so the root pin of the facts (the compare build's
# `build._VIVADO_PROJECT_CLOCK`).
_V_ROOT_CLOCK = re.compile(
    r"^tt-harness project clock: (?P<name>\S+) on (?P<root>\S+) "
    r"kind (?P<kind>register|derived|unclassified)$",
    re.MULTILINE,
)


def _vivado_roots(text: str, achieved: Fraction, log: Path) -> dict[str, Root]:
    found = list(_V_ROOT_CLOCK.finditer(text))
    if found and not achieved:
        raise TimingError(
            f"Vivado: clocks made from a stopped project clock: {[m['name'] for m in found]}",
            log,
        )
    sources = {m["name"]: m["root"] for m in found}
    classes = classify_roots(text, sources, log)
    for m in found:
        if m["kind"] != classes[m["name"]].kind:
            raise TimingError(
                f"Vivado: {m['name']} was written as {m['kind']}, but its facts make it "
                f"{classes[m['name']].kind}",
                log,
            )
    return {name: Root(sources[name], classes[name]) for name in sources}


def _nextpnr_project_falling(text: str, log: Path) -> bool:
    """Whether the project clock has falling-edge users (the pre-pack script's line), for a
    pair in the project family."""
    lines = _N_PROJECT_USERS.findall(text)
    if len(lines) != 1:
        raise TimingError(
            f"nextpnr: expected one project clock users line, found {len(lines)}", log
        )
    return int(lines[0]) > 0


def parse_nextpnr(text: str, achieved: Fraction, log: Path) -> dict[str, TimingDomain]:
    """Timing per clock and per crossing pair from a nextpnr-xilinx log (the post-route
    report) and the pre-pack script's `tt-harness clock:` lines.

    Raises `TimingError` for a clock net the script did not constrain (timed at a default),
    a domain with no clock or no timing line, a target other than the domain's frequency, a
    crossing pair over the budget, or failing timing; `ProjectClockError` when the project clock
    was constrained at another frequency than the setting's.
    """
    want = expected_mhz(achieved)
    roots = _nextpnr_roots(text, achieved, log)
    for domain, root in roots.items():
        want[domain] = want[PROJECT] * (2 if root.half_cycle else 1)
    nets: dict[str, str] = {}
    for m in _N_CLOCK.finditer(text):
        domain, mhz = m["domain"], float(m["mhz"])
        if domain not in want:
            raise TimingError(f"nextpnr: unknown clock domain {domain} ({m['net']})", log)
        if abs(mhz - want[domain]) > MHZ_SLACK:
            error = ProjectClockError if domain == PROJECT else TimingError
            raise error(
                f"nextpnr: clock {domain} ('{m['net']}') constrained at {mhz} MHz, not "
                f"{want[domain]:.6f} MHz",
                log,
            )
        nets[m["net"]] = domain
    for domain in want:
        if domain not in nets.values():
            raise TimingError(f"unconstrained: nextpnr has no {domain} clock", log)
    routed = text.rfind(_N_ROUTED)
    if routed < 0:
        raise TimingError("nextpnr log has no post-route timing report", log)
    report = text[routed:]
    timing: dict[str, TimingDomain] = {}
    stopped_lines = []
    for m in NEXTPNR_FMAX.finditer(report):
        net = m["name"]
        if PROJECT not in want and net in NEXTPNR_CONSTANT_NETS:
            stopped_lines.append(m.group(0))  # the stopped project clock: never an edge
            continue
        if net not in nets:
            raise TimingError(
                f"unconstrained: clock net '{net}' was timed at nextpnr's default "
                f"{m['target']} MHz",
                log,
            )
        domain = nets[net]
        target, got = float(m["target"]), float(m["achieved"])
        if abs(target - want[domain]) > MHZ_SLACK:
            raise TimingError(
                f"unconstrained: clock {domain} ('{net}') timed at {target} MHz, "
                f"not {want[domain]:.3f} MHz",
                log,
            )
        previous = timing.get(domain)
        d = TimingDomain(
            constraint_mhz=target,
            achieved_mhz=got,
            met=m["verdict"] == "PASS" and got >= target,
            kind="project" if in_project_family(domain) else "sys",
            setup_slack_ns=1000.0 / target - 1000.0 / got,
            requirement_ns=1000.0 / target,
            **(roots[domain].fields() if domain in roots else {}),
        )
        if previous is None or (d.setup_slack_ns or 0) < (previous.setup_slack_ns or 0):
            timing[domain] = d  # the project clock has two nets: its BUFG and its BUFGCE
    for domain in want:
        if domain not in timing:
            raise TimingError(f"unconstrained: clock {domain} has no timing line", log)
    worst: dict[str, float] = {}
    for m in _N_DELAY.finditer(report):
        ends = []
        for side in ("from", "to"):
            edge = m[side].strip()
            if edge.startswith("<"):
                ends.append(None)  # an I/O path
                continue
            name = edge.partition(" ")[2].strip()
            if PROJECT not in want and name in NEXTPNR_CONSTANT_NETS:
                ends.append(None)  # into or out of the stopped project clock: no edge
                stopped_lines.append(m.group(0))
                continue
            if name not in nets:
                raise TimingError(
                    f"unconstrained: path {m['from']} -> {m['to']} involves clock net '{name}'",
                    log,
                )
            ends.append(nets[name])
        if None in ends or ends[0] == ends[1]:
            continue
        key = f"{ends[0]}->{ends[1]}"
        worst[key] = max(worst.get(key, 0.0), float(m["delay"]))
    for key, delay in sorted(worst.items()):
        a, b = key.split("->")
        # A synchronous pair (`sys` made from `osc`) within one period of the faster clock;
        # a pair in the project family as the compare build budgets it (`family_budget_ns`);
        # a crossing within the budget.
        synchronous = {a, b} == SYNCHRONOUS
        family = in_project_family(a) and in_project_family(b)
        if synchronous:
            limit = 1000.0 / max(want[a], want[b])
        elif family:
            limit = family_budget_ns(
                achieved, [roots.get(a), roots.get(b)], _nextpnr_project_falling(text, log)
            )
        else:
            limit = _budget(achieved, log)
        timing[key] = TimingDomain(
            constraint_mhz=1000.0 / limit,
            achieved_mhz=None,
            met=delay <= limit,
            kind="sys" if synchronous else "project" if family else "cross",
            setup_slack_ns=limit - delay,
            requirement_ns=limit,
        )
    failed = sorted(k for k, d in timing.items() if not d.met)
    if failed:
        raise TimingError(f"timing not met: {', '.join(failed)}", log)
    for line in stopped_lines:
        _note(log, f"nextpnr: on the stopped project clock, not timed: {line.strip()}")
    return timing


# Resource use ---------------------------------------------------------------------------------

_UTIL_ROW = re.compile(r"^\|\s*(?P<name>[^|]+?)\s*\|\s*(?P<used>[\d.]+)\s*\|", re.MULTILINE)
VIVADO_RESOURCES = {
    "Slice LUTs": "LUT",
    "Slice Registers": "FF",
    "Block RAM Tile": "BRAM_TILE",
    "RAMB36/FIFO": "RAMB36",
    "RAMB18": "RAMB18",
    "DSPs": "DSP",
    "LUT as Memory": "LUTRAM",
}


def vivado_resources(report: str) -> dict[str, float]:
    """The used counts of `report_utilization`'s summary rows (the first of each name)."""
    out: dict[str, float] = {}
    for m in _UTIL_ROW.finditer(report):
        key = VIVADO_RESOURCES.get(m["name"].rstrip("*").strip())
        if key and key not in out:
            out[key] = float(m["used"])  # a block RAM tile count can end in .5
    return out


_YOSYS_CELL = re.compile(
    r"^\s+(?P<n>\d+)\s+(?:[\d.]+\s+)?(?P<type>[A-Z][A-Z0-9_]+)\s*$", re.MULTILINE
)


# LUT6 sites each LUTRAM and SRL primitive takes (UG474, the 7-series CLB guide).
LUT_SITES = {
    "RAM32X1S": 1,
    "RAM64X1S": 1,
    "RAM128X1S": 2,
    "RAM256X1S": 4,
    "RAM32X1D": 2,
    "RAM64X1D": 2,
    "RAM128X1D": 4,
    "RAM32M": 4,
    "RAM64M": 4,
    "SRL16E": 1,
    "SRLC32E": 1,
}


_YOSYS_TOTAL = re.compile(r"^\s+(?P<n>\d+)\s+cells\s*$", re.MULTILINE)


def yosys_resources(stat: str) -> dict[str, int]:
    """LUT, FF, RAMB36, RAMB18, LUTRAM, SRL, LUT_SITES and DSP counts from Yosys's `stat` (its
    last cell table). A cell type the table does not list is 0, so the figures are given only
    when the table is whole: its types' counts must add up to its `N cells` total. Otherwise
    the result is empty, and `check_part` refuses it."""
    totals = list(_YOSYS_TOTAL.finditer(stat))
    if not totals:
        return {}
    total = totals[-1]
    counts: dict[str, int] = {}
    for line in stat[total.end() :].splitlines()[1:]:
        m = _YOSYS_CELL.fullmatch(line)
        if m is None:
            break
        counts[m["type"]] = int(m["n"])
    if sum(counts.values()) != int(total["n"]):
        return {}
    luts = sum(n for t, n in counts.items() if re.fullmatch(r"LUT[1-6]", t))
    return {
        "LUT": luts,
        "FF": sum(n for t, n in counts.items() if t in FLIP_FLOPS),
        "RAMB36": counts.get("RAMB36E1", 0),
        "RAMB18": counts.get("RAMB18E1", 0),
        "LUTRAM": sum(n for t, n in counts.items() if _LUTRAM.match(t)),
        "SRL": counts.get("SRL16E", 0) + counts.get("SRLC32E", 0),
        "LUT_SITES": luts + sum(n * LUT_SITES.get(t, 0) for t, n in counts.items()),
        "DSP": counts.get("DSP48E1", 0),
    }


# The figures each source must give for the part check (nextpnr-xilinx's LUT bels are half-LUT
# units, not LUT6 sites, so its LUT check is Yosys's).
PART_KEYS = ("LUT", "FF", "RAMB36", "RAMB18")
NEXTPNR_PART_KEYS = ("FF", "RAMB36", "RAMB18")


def check_part(
    used: dict[str, float], where: str, log: Path, keys: tuple[str, ...] = PART_KEYS
) -> float:
    """`BuildError` if any of `keys` is missing from `used`, or if `used` is over the XC7A35T
    (`arty_demo.PART_LIMITS`). Returns the block RAM tiles used (a RAMB18 is half a tile)."""
    missing = [k for k in keys if k not in used]
    if missing:
        raise BuildError(f"{where}: no {', '.join(missing)} figure in the report ({used})", log)
    limits = arty_demo.PART_LIMITS
    tiles = used["RAMB36"] + used["RAMB18"] / 2
    over = [
        f"{used[k]:g} {k} of {limits[k]}"
        for k in ("LUT", "FF")
        if k in keys and used[k] > limits[k]
    ]
    if tiles > limits["BLOCK_RAM_TILES"]:
        over.append(
            f"{tiles:g} block RAM tiles ({used['RAMB36']:g} RAMB36 and {used['RAMB18']:g} "
            f"RAMB18) of {limits['BLOCK_RAM_TILES']}"
        )
    if over:
        raise BuildError(f"{where}: over the XC7A35T: {'; '.join(over)}", log)
    _note(
        log, f"part use ({where}): {used}, {tiles:g} block RAM tiles of {limits['BLOCK_RAM_TILES']}"
    )
    return tiles


_PNR_PART = {"FF": "pnr:SLICE_FFX", "RAMB36": "pnr:RAMB36E1", "RAMB18": "pnr:RAMB18E1"}


def nextpnr_part_use(resources: dict[str, int]) -> dict[str, int]:
    """nextpnr-xilinx's placed FF and block RAM counts (missing when its report lacks them)."""
    return {k: resources[v] for k, v in _PNR_PART.items() if v in resources}


def yosys_part_use(resources: dict[str, int]) -> dict[str, int]:
    keys = {"LUT": "LUT_SITES", "FF": "FF", "RAMB36": "RAMB36", "RAMB18": "RAMB18"}
    return {k: resources[v] for k, v in keys.items() if v in resources}


def vivado_part_use(resources: dict[str, float]) -> dict[str, float]:
    return {k: resources[k] for k in PART_KEYS if k in resources}


# The flows ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FlowResult:
    """What a flow's gates found, before the bitstream gate."""

    timing: dict[str, TimingDomain]
    crossings: dict[str, int]
    input_drivers: tuple[tuple[str, str], ...]
    resources: dict[str, float]
    # A running Vivado build only (None otherwise): the routed MMCM's properties read back
    # (COMPENSATION reads INTERNAL for the direct feedback loop; the gate is the decoded
    # CLKFBIN source, `gate_bitstream_clock`).
    mmcm_readback: dict[str, str] | None = None


@dataclass
class _Job:
    project: Project
    sources: Sources
    toolchain: str
    part: str
    out_dir: Path
    gen: arty_demo.Generated
    achieved: Fraction
    jobs: int
    log: Path
    language: str
    rewrites: list[tuple[str, int]] = field(default_factory=list)

    @property
    def top(self) -> str:
        return arty_demo.TOP

    @property
    def unchecked_bit(self) -> Path:
        return self.out_dir / f"{self.top}.unchecked.bit"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _log_since(log: Path, start: int) -> str:
    with log.open("rb") as f:
        f.seek(start)
        return f.read().decode(errors="replace")


def _note(log: Path, line: str) -> None:
    with log.open("a") as f:
        f.write(f"tt-harness: {line}\n")


def _step(job: _Job, what: str, cmd: list[str], cwd: Path, **kwargs) -> str:
    start = job.log.stat().st_size
    rc = verilate.run(cmd, job.log, cwd, STEP_TIMEOUT_S, **kwargs)
    text = _log_since(job.log, start)
    if rc != 0:
        first = re.search(r"^(?:ERROR|Error|error|RuntimeError)\b.*$", text, re.MULTILINE)
        detail = f": {first.group(0)}" if first else ""
        raise BuildError(f"{job.project.id}: {what} failed (exit {rc}){detail}", job.log)
    return text


def _tool(name: str) -> Path:
    path = tools.find(name)
    if path is None:
        raise FileNotFoundError(f"{name} not found; run: uv run scripts/setup_toolchains.py")
    return path


def _input_nets(job: _Job) -> dict[str, str]:
    try:
        return input_gate.input_nets(job.gen.top_v.read_text(), PROJECT_INSTANCE)
    except ValueError as e:
        raise InputDriverError(f"{job.project.id}: {e}", job.log) from e


def gate_inputs(
    top_v: str,
    drivers: dict[str, tuple[str, ...]],
    clocks: dict[str, tuple[input_gate.ClockTrace | None, ...]],
    expected: str,
    allowed_trace: tuple[str, ...],
    allowed_source: tuple[str, str] | None,
    log: Path,
    what: str,
) -> tuple[tuple[str, str], ...]:
    """The input gate on one tool's netlist: drivers, and the clock of each driving flop."""
    nets = input_gate.input_nets(top_v, PROJECT_INSTANCE)
    drivers = input_gate.fold_constants(drivers, input_gate.source_constants(top_v, nets))
    summary = input_gate.summary(drivers)
    with log.open("a") as f:
        for port, kind in summary:
            f.write(f"tt-harness project input: {port} driven by {kind}\n")
    bad = input_gate.offenders(drivers) + input_gate.clock_offenders(
        drivers, clocks, expected, allowed_trace, allowed_source
    )
    if bad:
        raise InputDriverError(
            f"{what}: project input not a constant or a flip-flop on the project clock "
            f"{expected}: {'; '.join(bad)}",
            log,
        )
    return summary


@dataclass(frozen=True)
class BitstreamClock:
    """What the bitstream gate requires of the decoded bitstream's MMCM: its own feedback,
    and with `nextpnr_dividers` (openXC7) the divider fields nextpnr-xilinx writes for
    `setting` (`mmcm_fasm.nextpnr_dividers`). Vivado's dividers are checked on its read-back
    properties instead (`vivado_mmcm`): its encoding of an odd-integer fractional divider
    differs from nextpnr-xilinx's (docs/results/2026-11-spike-b-project-clock.md). With
    `setting` None (the project clock stopped) the bitstream must have no MMCM in use."""

    setting: MmcmSetting | None
    nextpnr_dividers: bool


def gate_bitstream_clock(fasm: str, want: BitstreamClock, log: Path) -> str:
    """The checks on the decoded bitstream; returns the feedback source (`NO_MMCM` for a
    stopped clock)."""
    if want.setting is None:
        tiles = mmcm_fasm.mmcm_tiles(fasm)
        if tiles:
            raise BuildError(f"feedback: an MMCM in use ({tiles}), but the clock is stopped", log)
        _note(log, "bitstream: no MMCM in use (the project clock is stopped)")
        return NO_MMCM
    try:
        source = mmcm_fasm.check_feedback(fasm)
    except mmcm_fasm.FeedbackError as e:
        raise BuildError(f"feedback: {e}", log) from e
    _note(log, f"feedback: CLKFBIN from {source}")
    if want.nextpnr_dividers:
        s = want.setting
        try:
            mmcm_fasm.check_dividers(cb.mmcm_values(fasm), s.divclk, s.mult, s.div)
        except mmcm_fasm.DividerError as e:
            raise ProjectClockError(f"openXC7: {e}", log) from e
        _note(
            log,
            f"MMCM dividers in the bitstream: the setting's (DIVCLK {s.divclk}, MULT {s.mult}, "
            f"DIV {s.div})",
        )
    return source


def gate_feedback(bitstream: Path, out_dir: Path, log: Path, want: BitstreamClock) -> str:
    """Decode the bitstream and run `gate_bitstream_clock` on it."""
    decoded = out_dir / f"{arty_demo.TOP}.decoded.fasm"
    cb.decode_bitstream(bitstream, cb.ARTY.parts["openxc7"], decoded, log)
    return gate_bitstream_clock(decoded.read_text(), want, log)


def release_bitstream(
    unchecked: Path, out_dir: Path, log: Path, want: BitstreamClock
) -> tuple[Path, str]:
    """The last gate: decode `unchecked` and check its MMCM (`gate_bitstream_clock`). On
    success it becomes `arty_demo.bit` (returned with the feedback source); on any failure it
    is deleted, so no bitstream is left."""
    bitstream = Path(out_dir) / f"{arty_demo.TOP}.bit"
    try:
        if not unchecked.is_file():
            raise BuildError(f"no bitstream was written ({unchecked})", log)
        feedback = gate_feedback(unchecked, out_dir, log, want)
    except BaseException:
        unchecked.unlink(missing_ok=True)
        raise
    unchecked.rename(bitstream)
    return bitstream, feedback


# openXC7 -----------------------------------------------------------------------------------


def _project_files(job: _Job) -> tuple[list[Path], list[Path]]:
    return verilate.project_files(job.sources)


def nextpnr_env(jobs: int) -> dict[str, str]:
    """The environment nextpnr-xilinx runs in: at most `jobs` threads. 0.8.2 has no thread
    option; its parallel parts are OpenMP, which starts one thread per logical CPU (88 on the
    build host) unless `OMP_NUM_THREADS` says otherwise."""
    return {**os.environ, "OMP_NUM_THREADS": str(jobs)}


def _openxc7(job: _Job) -> FlowResult:
    out = job.out_dir
    files, include_dirs = _project_files(job)
    incs = " ".join(f"-I{d}" for d in include_dirs)
    sv = "-sv " if job.language == SYSTEMVERILOG else ""
    netlist_path = out / f"{job.top}.json"
    stat = out / "utilization-yosys.txt"
    script = out / "synth.ys"
    script.write_text(
        "\n".join(
            [
                f"read_verilog {job.gen.top_v}",
                *(f"read_verilog {s}" for s in job.gen.sources),
                *(f"read_verilog {sv}{incs} {f}" for f in files),
                f"synth_xilinx {' '.join(SYNTH_XILINX_OPTIONS)} -top {job.top}",
                "delete t:$scopeinfo t:$print t:$check",
                f"tee -o {stat} stat",
                f"write_json {netlist_path}",
            ]
        )
        + "\n"
    )
    # The memory init files are read relative to the working directory.
    _step(job, "synthesis (yosys)", [str(_tool("yosys")), "-s", str(script)], job.gen.gateware)
    netlist = json.loads(netlist_path.read_text())
    resources = yosys_resources(stat.read_text())
    _note(job.log, f"resources (yosys): {resources}")
    check_part(yosys_part_use(resources), "Yosys (mapped)", job.log)
    crossings = check_netlist_crossings(netlist_crossings(netlist, job.top), job.log)
    _note(job.log, f"crossings (yosys netlist): {crossings}")
    nets = _input_nets(job)
    drivers = input_gate.yosys_drivers(netlist, job.top, nets)
    if job.achieved:
        clocks = input_gate.yosys_driver_clocks(
            netlist, job.top, nets, clock_sources=(("MMCME2_ADV", "CLKOUT0"),)
        )
        expected, trace, source = job.gen.project_clock_net, ("BUFGCE",), ("MMCME2_ADV", "CLKOUT0")
    else:
        clocks = input_gate.yosys_constant_clocks(netlist, job.top, nets)
        expected, trace, source = STOPPED_CLOCK_NET, (), None
    inputs = gate_inputs(
        job.gen.top_v.read_text(),
        drivers,
        clocks,
        expected,
        trace,
        source,
        job.log,
        f"{job.project.id} openXC7",
    )

    prepack = out / "clocks.py"
    mhz = expected_mhz(job.achieved)
    prepack.write_text(
        PREPACK.format(osc_mhz=mhz[OSC], sys_mhz=mhz[SYS], project_mhz=mhz.get(PROJECT))
    )
    chipdb = CHIPDB / f"{job.part}.bin"
    if not chipdb.is_file():
        raise FileNotFoundError(f"no nextpnr-xilinx chip database {chipdb}")
    fasm = out / f"{job.top}.fasm"
    text = ""
    for seed in range(1, NEXTPNR_SEEDS + 1):
        start = job.log.stat().st_size
        cmd = [
            str(_tool("nextpnr-xilinx")),
            "--chipdb",
            str(chipdb),
            "--xdc",
            str(job.gen.pins_xdc),
            "--json",
            str(netlist_path),
            "--pre-pack",
            str(prepack),
            "--seed",
            str(seed),
            "--fasm",
            str(fasm),
        ]
        rc = verilate.run(cmd, job.log, out, STEP_TIMEOUT_S, env=nextpnr_env(job.jobs))
        text = _log_since(job.log, start)
        if rc == 0:
            break
        if not re.search(r"^ERROR: Max frequency for clock .*FAIL at", text, re.MULTILINE):
            first = re.search(r"^(?:ERROR|RuntimeError)\b.*$", text, re.MULTILINE)
            detail = f": {first.group(0)}" if first else ""
            raise BuildError(
                f"{job.project.id}: place and route (nextpnr-xilinx) failed (exit {rc}){detail}",
                job.log,
            )
        _note(job.log, f"timing not met with nextpnr seed {seed}")
    (out / "nextpnr.log").write_text(text)
    timing = parse_nextpnr(text, job.achieved, job.log)
    db = PRJXRAY_DB / "artix7"
    frames = out / f"{job.top}.frames"
    _step(
        job,
        "fasm2frames",
        [str(_tool("fasm2frames")), "--part", job.part, "--db-root", str(db), str(fasm)],
        out,
        stdout=frames,
    )
    _step(
        job,
        "xc7frames2bit",
        [
            str(_tool("xc7frames2bit")),
            "--part_file",
            str(db / job.part / "part.yaml"),
            "--part_name",
            job.part,
            "--frm_file",
            str(frames),
            "--output_file",
            str(job.unchecked_bit),
        ],
        out,
    )
    placed = nextpnr_resources(text)
    check_part(nextpnr_part_use(placed), "nextpnr-xilinx (placed)", job.log, NEXTPNR_PART_KEYS)
    resources.update({k: n for k, n in placed.items() if n})
    return FlowResult(timing, crossings, inputs, resources)


_N_UTIL_HEADER = "Info: Device utilisation:"
_N_UTIL = re.compile(r"^Info:\s+(?P<bel>\w+):\s+(?P<used>\d+)/\s*(?P<total>\d+)\s+\d+%\s*$")


def nextpnr_resources(text: str) -> dict[str, int]:
    """nextpnr-xilinx's device utilisation (its last report): every bel type it lists, 0
    included, keyed `pnr:<bel>`; the block is read to its end. Empty when there is none."""
    start = text.rfind(_N_UTIL_HEADER)
    if start < 0:
        return {}
    out: dict[str, int] = {}
    for line in text[start:].splitlines()[1:]:
        m = _N_UTIL.match(line)
        if m is None:
            break
        out[f"pnr:{m['bel']}"] = int(m["used"])
    return out


# Vivado ------------------------------------------------------------------------------------


def _vivado_script(job: _Job, files: list[Path], dirs: list[Path]) -> Path:
    out = job.out_dir
    constraints = out / "constraints.tcl"
    running = bool(job.achieved)
    constraints.write_text(
        vivado_constraints(
            budget_ns(job.achieved) if running else None,
            float(Fraction(10**9) / Fraction(job.achieved)) if running else None,
            out,
        )
    )

    def braced(paths: Iterable[Path]) -> str:
        return " ".join("{" + str(p) + "}" for p in paths)

    sv = "-sv " if job.language == SYSTEMVERILOG else ""
    script = out / "build.tcl"
    script.write_text(
        "\n".join(
            [
                f"set_param general.maxThreads {min(job.jobs, 8)}",
                f"read_verilog {{{job.gen.top_v}}}",
                f"read_verilog {braced(job.gen.sources)}",
                f"read_verilog {sv}{braced(files)}",
                f"read_xdc {{{job.gen.pins_xdc}}}",
                f"synth_design -top {job.top} -part {job.part} -include_dirs [list {braced(dirs)}]",
                f"source {{{constraints}}}",
                "opt_design",
                "place_design",
                "phys_opt_design",
                "route_design",
                input_gate.vivado_tcl(_input_nets(job), str(out / input_gate.REPORT_NAME)),
                f"report_utilization -file {{{out / 'utilization.rpt'}}}",
                f"report_clocks -file {{{out / 'clocks.rpt'}}}",
                f"report_clock_interaction -file {{{out / 'clock_interaction.rpt'}}}",
                f"report_exceptions -file {{{out / 'exceptions.rpt'}}}",
                f"check_timing -verbose -file {{{out / 'check_timing.rpt'}}}",
                (
                    "report_timing_summary -max_paths 10 -report_unconstrained "
                    f"-file {{{out / 'timing.rpt'}}}"
                ),
                vivado_facts(SYNCHRONOUS),
                f"write_checkpoint -force {{{out / (job.top + '.dcp')}}}",
                f"write_bitstream -force {{{job.unchecked_bit}}}",
            ]
        )
        + "\n"
    )
    return script


def _vivado(job: _Job) -> FlowResult:
    settings = tools.vivado_settings()
    if settings is None:
        raise FileNotFoundError(f"Vivado not found at {tools.VIVADO_SETTINGS}")
    out = job.out_dir
    vivado_log = out / "vivado.log"
    files, dirs = _project_files(job)
    text = ""
    rc = 0
    for attempt in ("unmodified", "nettype-rewrite"):
        script = _vivado_script(job, files, dirs)
        shell = (
            f'source "{settings}" && exec vivado -mode batch -nojournal '
            f'-log "{vivado_log}" -source "{script}"'
        )
        start = job.log.stat().st_size
        rc = verilate.run(["bash", "-c", shell], job.log, job.gen.gateware, STEP_TIMEOUT_S)
        text = _log_since(job.log, start)
        if rc == 0 or attempt != "unmodified":
            break
        decision, named = nettype_retry(text, files)
        if decision != "retry":
            break
        _note(job.log, f"retrying Vivado with `default_nettype wire` copies ({', '.join(named)})")
        files, dirs = _vivado_rewritten_sources(job)
    if job.rewrites:
        missing = undeclared_symbols(text, files)
        if missing:
            raise BuildError(
                f"{job.project.id}: on the `default_nettype wire` retry Vivado assumed a wire "
                f"for {', '.join(missing)}, which no project source declares",
                job.log,
            )
    if rc != 0:
        first = re.search(r"^ERROR\b.*$", text, re.MULTILINE)
        detail = f": {first.group(0)}" if first else ""
        raise BuildError(f"{job.project.id}: Vivado failed (exit {rc}){detail}", job.log)
    return vivado_verify(job.out_dir, text, job.gen.top_v.read_text(), job.achieved, job.log)


def vivado_verify(out: Path, text: str, top_v: str, achieved: Fraction, log: Path) -> FlowResult:
    """The gates on a finished Vivado run: its `tt-harness` lines (`text`) and the reports
    in `out` (`check_timing.rpt`, `project-inputs.rpt`, `utilization.rpt`)."""
    check_rpt = out / "check_timing.rpt"
    if not check_rpt.is_file():
        raise TimingError("Vivado wrote no check_timing report", log)
    facts = text + "\n" + check_rpt.read_text()
    if achieved:
        routed = vivado_mmcm(facts, log)
        if routed != achieved:
            raise ProjectClockError(
                f"Vivado's MMCM makes {float(routed):.3f} Hz, not the setting's "
                f"{float(achieved):.3f} Hz",
                log,
            )
        project_net = vivado_project_net(facts, log)
    else:
        vivado_no_mmcm(facts, log)
        project_net = STOPPED_CLOCK_NET
    timing, counts = parse_vivado(facts, achieved, log)
    nets = input_gate.input_nets(top_v, PROJECT_INSTANCE)
    try:
        report = (out / input_gate.REPORT_NAME).read_text()
        drivers = input_gate.parse_vivado(report, nets)
        clocks = input_gate.parse_vivado_clocks(report, nets)
    except (OSError, ValueError) as e:
        raise InputDriverError(
            f"Vivado: cannot tell what drives the project's inputs: {e}", log
        ) from e
    inputs = gate_inputs(top_v, drivers, clocks, project_net, (), None, log, "Vivado")
    util = out / "utilization.rpt"
    if not util.is_file():
        raise BuildError("Vivado wrote no utilization report", log)
    resources = vivado_resources(util.read_text())
    check_part(vivado_part_use(resources), "Vivado (routed)", log)
    readback = vivado_mmcm_props(facts) if achieved else None
    return FlowResult(timing, counts, inputs, resources, readback)


# The build ------------------------------------------------------------------------------------

_FLOWS = {"openxc7": _openxc7, "vivado": _vivado}
_STALE_GLOBS = ("*.rpt", "*.bit", "*.fasm", "*.frames", "*.dcp", "*.build.json*", "nextpnr.log")


def check_stopped_clock(top_v: str, net: str, log: Path) -> None:
    """`ProjectClockError` unless the generated top ties the project clock net to 0, which is
    how the slot stops it (and what the gates take the stopped clock to be)."""
    if not re.search(rf"^assign {re.escape(net)} = 1'd0;$", top_v, re.MULTILINE):
        raise ProjectClockError(f"clock_hz 0, but the generated top does not tie {net} to 0", log)


def record_path(out_dir: Path) -> Path:
    return Path(out_dir) / f"{arty_demo.TOP}.build.json"


# Identity and reuse ---------------------------------------------------------------------------

# The harness files a demo bitstream is made from: every file of the `tt_harness` package but
# those under `RUN_SIDE`, the host side of a run (console, read-back, board host), which no
# generated file comes from. A fix there must not cost a rebuild of every demo bitstream.
RUN_SIDE = ("host",)
# The gateware and firmware libraries the SoC is generated from, besides `GATEWARE_PACKAGES`:
# the VexRiscv Verilog and the firmware's C libraries (`pythondata-*`).
PYTHONDATA_PREFIX = "pythondata-"


def tree_sha256(root: Path, skip: tuple[str, ...] = ()) -> str:
    """SHA-256 over the files git tracks under `root` (the top-level directories in `skip`
    left out), as `tt_harness.build.flow_sha256` hashes the package: for each, in the order
    of its path relative to `root`, the path, a NUL, its length in decimal, a NUL and its
    bytes as they are on disk. `IdentityError` when `root` is not in a git checkout, or holds
    a file git neither tracks nor ignores (a source the identity would leave out)."""

    def listed(*args: str) -> list[str]:
        try:
            done = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z", *args],
                capture_output=True,
                timeout=60,
                check=False,
            )
        except OSError as e:
            raise IdentityError(f"cannot list the files of {root}: {e}") from e
        if done.returncode != 0:
            said = " ".join(done.stderr.decode(errors="replace").split())[-300:]
            raise IdentityError(f"{root} is not in a git checkout: {said}")
        names = [n for n in done.stdout.decode().split("\0") if n]
        return [n for n in names if n.split("/")[0] not in skip]

    stray = listed("--others", "--exclude-standard")
    if stray:
        raise IdentityError(
            f"{root} holds files git neither tracks nor ignores, which the build identity "
            f"would leave out: {', '.join(sorted(stray)[:10])}"
        )
    digest = hashlib.sha256()
    for rel in sorted(listed()):
        data = (Path(root) / rel).read_bytes()
        digest.update(f"{rel}\0{len(data)}\0".encode() + data)
    return digest.hexdigest()


class IdentityError(RuntimeError):
    """The build identity cannot be computed as defined."""


def chipdb_sha256(toolchain: str, part: str) -> str | None:
    """The SHA-256 of the chip database nextpnr-xilinx reads for `part` (openXC7), None for
    Vivado; `FileNotFoundError` when it is missing."""
    if toolchain != "openxc7":
        return None
    chipdb = CHIPDB / f"{part}.bin"
    if not chipdb.is_file():
        raise FileNotFoundError(f"no nextpnr-xilinx chip database {chipdb}")
    return _sha256(chipdb)


def riscv_gcc_version() -> str:
    """The first line of `--version` of the RISC-V GCC the firmware is built with."""
    gcc = firmware.RISCV_GCC / f"{firmware.GCC_TRIPLE}-gcc"
    done = subprocess.run(
        [str(gcc), "--version"], capture_output=True, text=True, timeout=60, check=False
    )
    lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip()]
    if done.returncode != 0 or not lines:
        said = " ".join((done.stdout + done.stderr).split())[-300:]
        raise RuntimeError(f"{gcc} --version: exit {done.returncode}: {said}")
    return lines[0]


def python_packages() -> dict[str, str]:
    """`tt_harness.build.python_packages` and every installed `pythondata-*` package."""
    found = {
        d.metadata["Name"]: d.version
        for d in metadata.distributions()
        if d.metadata["Name"].lower().startswith(PYTHONDATA_PREFIX)
    }
    return {**compare_build.python_packages(), **dict(sorted(found.items()))}


def build_identity(
    project: Project,
    sources: Sources,
    demo_text: bytes,
    board: str,
    toolchain: str,
    atspeed_clocks: int,
    *,
    jobs: int,
) -> dict:
    """Everything that decides a demo bitstream: the project (id, repo, commit, patch and the
    SHA-256 of every source file), `demo.json`, the board, toolchain and part, N of the boot
    at-speed check, the tools' thread count (`jobs`: nextpnr's OMP_NUM_THREADS, Vivado's
    maxThreads), openXC7's chip database (`chipdb_sha256`), the harness (`tree_sha256` of `tt_harness` without `RUN_SIDE`, and of
    `firmware/`), the tools' versions (the flow's and the RISC-V GCC's) and the gateware
    packages'. `build` records it and reuses a build only when it is equal."""
    patch = project.patch
    return {
        "project": project.id,
        "repo": project.repo,
        "commit": project.commit,
        "patch_sha256": None if patch is None else _sha256(Path(patch)),
        "inputs": compare_build.source_hashes(sources),
        "demo_json_sha256": hashlib.sha256(demo_text).hexdigest(),
        "board": board,
        "toolchain": toolchain,
        "part": BOARDS[board].PARTS[toolchain],
        "atspeed_clocks": atspeed_clocks,
        "jobs": jobs,
        "chipdb_sha256": chipdb_sha256(toolchain, BOARDS[board].PARTS[toolchain]),
        "tt_harness_version": __version__,
        "flow_sha256": tree_sha256(compare_build.FLOW_ROOT, RUN_SIDE),
        "firmware_sources_sha256": tree_sha256(firmware.FIRMWARE_DIR),
        "tool_versions": {
            **compare_build.tool_versions(toolchain),
            "riscv-gcc": riscv_gcc_version(),
        },
        "python_packages": python_packages(),
    }


def reusable(out_dir: Path, identity: dict) -> DemoBuildResult | None:
    """The build in `out_dir` as its record describes it, if it was made with exactly
    `identity` and its bitstream is the one recorded; else None (a missing, unreadable or
    different record, or a changed bitstream: the caller builds)."""
    out_dir = Path(out_dir).resolve()
    bitstream = out_dir / f"{arty_demo.TOP}.bit"
    path = record_path(out_dir)
    if not (bitstream.is_file() and path.is_file()):
        return None
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or any(record.get(k) != v for k, v in identity.items()):
        return None
    if record.get("bitstream_sha256") != _sha256(bitstream):
        return None
    try:
        num, den = record["achieved_clock_hz"]
        return DemoBuildResult(
            bitstream=bitstream,
            board=record["board"],
            toolchain=record["toolchain"],
            part=record["part"],
            project=record["project"],
            clock_hz=record["clock_hz"],
            achieved_clock_hz=Fraction(num, den),
            timing={k: TimingDomain(**d) for k, d in record["timing"].items()},
            feedback_source=record["feedback_source"],
            input_drivers=tuple(tuple(i) for i in record["input_drivers"]),
            crossings=record["crossings"],
            resources=record["resources"],
            log=out_dir / LOG_NAME,
            prescreen_flagged=record["prescreen_flagged"],
            atspeed_clocks=record["atspeed_clocks"],
            limitations=tuple(record["limitations"]),
            language=record["language"],
            source_rewrites=tuple(tuple(r) for r in record["source_rewrites"]),
            reused=True,
        )
    except (KeyError, TypeError, ValueError):
        return None  # a record of another layout: build again


def build(
    project_id: str,
    demo_json: Path,
    board: str,
    toolchain: str,
    out_dir: Path,
    *,
    atspeed_clocks: int,
    jobs: int = MAX_JOBS,
    sources: Sources | None = None,
) -> DemoBuildResult:
    """Build the demo bitstream for `project_id` running `demo_json`; see the module
    docstring. `sources` (the fetched project) defaults to `pool.load_sources(project_id)`.
    `atspeed_clocks` is N of the at-speed check the firmware runs at boot: the `clocks` of the
    project's shared reference (`tt_harness.verdict.Reference`), the one place it comes from.

    Raises `DemoError` for an invalid `demo.json`, `ProjectClockError` for a project clock that
    cannot be made within 0.1%, `TimingError`, `CrossingError`, `InputDriverError` or
    `BuildError` when a gate fails or a tool does, and `ValueError` for a project whose
    manifest `uio_in` is not 0 (the slot drives it 0). No bitstream is left on failure.

    A build in `out_dir` with the same identity (`build_identity`) is returned as recorded,
    `reused`, without building (`reusable`); `demo.json` is validated first all the same.
    """
    if board not in BOARDS:
        raise ValueError(f"unknown board {board!r}; known: {', '.join(BOARDS)}")
    if toolchain not in _FLOWS:
        raise ValueError(f"unknown toolchain {toolchain!r}; known: {', '.join(TOOLCHAINS)}")
    if not 1 <= jobs <= MAX_JOBS:
        raise ValueError(f"jobs must be 1..{MAX_JOBS}, not {jobs}")
    board_mod = BOARDS[board]
    out_dir = Path(out_dir).resolve()
    text = Path(demo_json).read_bytes()
    if sources is None:
        sources = pool.load_sources(project_id)
    project = sources.project
    if project.id != project_id:
        raise ValueError(f"sources are for {project.id}, not {project_id}")
    entry = core.demo_entry(text, project.shuttle)  # DemoError: before anything is built
    if project.uio_in != 0:
        # The slot drives uio_in 0 (`core.slot`), and the reference is checked against the
        # manifest's uio_in (`verdict.check_matches`): both verdicts would compare the design
        # under one input with a reference made under another.
        raise ValueError(
            f"{project.id}: the manifest's uio_in is 0x{project.uio_in:02x}, but the demo "
            "build drives uio_in 0: refused (its verdicts would be against a reference made "
            "under another input)"
        )
    identity = build_identity(project, sources, text, board, toolchain, atspeed_clocks, jobs=jobs)
    if (found := reusable(out_dir, identity)) is not None:
        return found
    out_dir.mkdir(parents=True, exist_ok=True)
    for pattern in _STALE_GLOBS:
        for stale in out_dir.glob(pattern):
            stale.unlink()
    shutil.rmtree(out_dir / "src-nettype-wire", ignore_errors=True)
    log = out_dir / LOG_NAME
    log.write_text(f"tt-harness build-demo {project_id} {demo_json} {board} {toolchain}\n")
    try:
        screen = prescreen.check(sources, out_dir / "prescreen")
    except prescreen.PrescreenError as e:
        raise BuildError(f"{project.id}: pre-screen (yosys) failed: {e}", log) from e
    language = SYSTEMVERILOG if sources.needs_sv or screen.sv_retried else VERILOG
    _note(log, f"sources read as {language}; derived clocks {screen.derived_clocks}")

    gen = board_mod.generate(project, text, atspeed_clocks, toolchain, out_dir)
    slot = gen.soc.core.slot
    setting = slot.clock.setting if slot.clock is not None else None
    num, den = core.achieved_clock(slot)
    achieved = Fraction(num, den)
    check_clock(entry.clock_hz, achieved, log)
    if setting is None:
        check_stopped_clock(gen.top_v.read_text(), gen.project_clock_net, log)
        _note(log, "project clock stopped (clock_hz 0): no MMCM; no crossing budget")
    else:
        _note(
            log,
            f"project clock {entry.clock_hz} Hz: MMCM DIVCLK {setting.divclk} MULT "
            f"{setting.mult} DIV {setting.div} -> {float(achieved):.6f} Hz; crossing budget "
            f"{budget_ns(achieved):.3f} ns",
        )
    job = _Job(
        project=project,
        sources=sources,
        toolchain=toolchain,
        part=board_mod.PARTS[toolchain],
        out_dir=out_dir,
        gen=gen,
        achieved=achieved,
        jobs=jobs,
        log=log,
        language=language,
    )
    try:
        found = _FLOWS[toolchain](job)
    except BaseException:
        job.unchecked_bit.unlink(missing_ok=True)
        raise
    want = BitstreamClock(setting, nextpnr_dividers=toolchain == "openxc7")
    bitstream, feedback = release_bitstream(job.unchecked_bit, out_dir, log, want)
    timing, crossings = found.timing, found.crossings
    inputs, resources = found.input_drivers, found.resources
    limitations: list[str] = []
    if setting is None:
        limitations += [LIMIT_STOPPED_CLOCK, LIMIT_STOPPED_BUDGET, LIMIT_STOPPED_UNTIMED]
    if toolchain == "openxc7":
        limitations += [
            LIMIT_NO_HOLD,
            LIMIT_CROSS,
            LIMIT_NO_DSP,
            LIMIT_ASYNC_REG,
        ]
        if any(d.root_kind is not None for d in timing.values()):
            limitations.append(LIMIT_DERIVED_CLOCK)
    with log.open("a") as f:
        for name, d in sorted(timing.items()):
            f.write(f"tt-harness timing: {name}: {d}\n")
        f.write(f"tt-harness resources: {resources}\n")
        for item in limitations:
            f.write(f"tt-harness limitation: {item}\n")
    result = DemoBuildResult(
        bitstream=bitstream,
        board=board,
        toolchain=toolchain,
        part=job.part,
        project=project.id,
        clock_hz=entry.clock_hz,
        achieved_clock_hz=achieved,
        timing=timing,
        feedback_source=feedback,
        input_drivers=inputs,
        crossings=crossings,
        resources=resources,
        log=log,
        prescreen_flagged=screen.flagged,
        atspeed_clocks=atspeed_clocks,
        limitations=tuple(limitations),
        language=language,
        source_rewrites=tuple(job.rewrites),
    )
    record = {
        **identity,
        "clock_hz": entry.clock_hz,
        "achieved_clock_hz": [achieved.numerator, achieved.denominator],
        "mmcm": (
            None
            if setting is None
            else {"divclk": setting.divclk, "mult": setting.mult, "div": setting.div}
        ),
        "timing": {k: asdict(d) for k, d in sorted(timing.items())},
        "crossings": crossings,
        "feedback_source": feedback,
        "input_drivers": [list(i) for i in inputs],
        "resources": resources,
        "limitations": limitations,
        "source_rewrites": [list(r) for r in job.rewrites],
        "language": language,
        "prescreen_flagged": screen.flagged,
        "firmware_sha256": _sha256(gen.firmware_image),
        "bitstream_sha256": _sha256(bitstream),
    }
    if found.mmcm_readback is not None:
        record["mmcm_readback"] = found.mmcm_readback
    # No bitstream is left without its record (one the record does not describe would be
    # trusted): a failed write removes it.
    try:
        write_record(out_dir, record)
    except BaseException:
        bitstream.unlink(missing_ok=True)
        raise
    return result


def write_record(out_dir: Path, record: dict) -> Path:
    """Write `record` to `record_path(out_dir)`, whole or not at all: a failed write or
    rename leaves no `.partial` file behind."""
    path = record_path(out_dir)
    partial = path.with_name(path.name + ".partial")
    try:
        partial.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        partial.rename(path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return path
