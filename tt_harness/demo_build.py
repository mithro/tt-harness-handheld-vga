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
     from (`netlist_crossings`). A block RAM's ports each belong to their own clock, so the
     framebuffer (written in `project`, read in `sys`) passes only as block RAM; as
     distributed RAM its read would be an unmarked path from `project`.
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

`clock_hz` 0 (the clock stopped) is refused: this build has no configuration without the
project clock yet.

Files under `out_dir`: `build.log` (every tool's output and the gates' findings), `litex/`
(the generated SoC: `gateware/arty_demo.v`, the memory init files, `software/` with the
firmware), `pins.xdc`, the scripts and reports of the flow, and on success `arty_demo.bit`
and its record `arty_demo.build.json`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

from tt_harness import __version__, input_gate, mmcm_fasm, pool, prescreen, tools, verilate
from tt_harness import clock_build as cb
from tt_harness.boards import arty_demo
from tt_harness.build import (
    CHIPDB,
    NEXTPNR_FMAX,
    PRJXRAY_DB,
    SYNTH_XILINX_OPTIONS,
    SYSTEMVERILOG,
    VERILOG,
    VIVADO_CHECKS,
    BuildError,
    InputDriverError,
    TimingDomain,
    TimingError,
    nettype_retry,
    rewrite_nettype_none,
    undeclared_symbols,
)
from tt_harness.core import cdc
from tt_harness.core.slot import PROJECT_INSTANCE
from tt_harness.fetch import Sources
from tt_harness.manifest import Project
from tt_harness.soc import core

BOARDS = {arty_demo.NAME: arty_demo}
TOOLCHAINS = ("openxc7", "vivado")
TOOL_NAMES = {"openxc7": "openXC7", "vivado": "Vivado"}
LOG_NAME = "build.log"
MAX_JOBS = 16
STEP_TIMEOUT_S = 3 * 3600
NEXTPNR_SEEDS = 3
CLOCK_TOLERANCE = Fraction(1, 1000)  # 0.1%
OSC, SYS, PROJECT = "osc", "sys", "project"
DOMAINS = (OSC, SYS, PROJECT)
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

# What a build does not establish, in fixed wording; `DemoBuildResult.limitations`.
Limitations = tuple[str, ...]
LIMIT_NO_HOLD = "openXC7: nextpnr-xilinx performs no hold analysis"
LIMIT_CROSS = (
    "openXC7: crossings are checked as nextpnr's worst data-path delay per clock pair against "
    "the budget, not per path; which paths cross is checked on the Yosys netlist"
)
LIMIT_NO_DSP = "openXC7: synthesised without DSP inference (synth_xilinx -nodsp)"
LIMIT_ASYNC_REG = (
    "openXC7: ASYNC_REG is not passed to nextpnr-xilinx, which does not place synchroniser "
    "flops together"
)
LIMIT_MMCM_DECODE = (
    "openXC7: the achieved clock is the MMCM setting nextpnr was given; the bitstream's "
    "divider encoding is not decoded back to a frequency"
)


class CrossingError(BuildError):
    """A path between clock domains does not start and end at a crossing's own registers."""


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
    limitations: Limitations = ()
    language: str = VERILOG
    source_rewrites: tuple[tuple[str, int], ...] = ()


# Pure checks (tested on saved report fragments) -------------------------------------------------


def check_clock(clock_hz: int, achieved: Fraction, log: Path) -> None:
    """`ProjectClockError` unless `achieved` is within 0.1% of `clock_hz` (which must be > 0)."""
    if clock_hz <= 0:
        raise ProjectClockError(
            f"clock_hz {clock_hz}: the demo build needs a running project clock "
            "(a stopped clock is not supported yet)",
            log,
        )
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
    return {
        OSC: arty_demo.OSC_HZ / 1e6,
        SYS: arty_demo.SYS_CLK_FREQ / 1e6,
        PROJECT: float(Fraction(achieved) / 10**6),
    }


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
_V_PROJECT_NET = re.compile(r"^tt-harness project clock net: (?P<net>\S+)$", re.MULTILINE)
NONE_ROLE = "none"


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
    if bad:
        raise TimingError(f"unconstrained: Vivado check_timing reports {bad}", log)
    want = {d: 1000.0 / mhz for d, mhz in expected_mhz(achieved).items()}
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
            kind="project" if name == PROJECT else "sys",
            setup_slack_ns=wns,
            hold_slack_ns=whs,
        )
    missing = [d for d in DOMAINS if d not in clocks]
    if missing:
        raise TimingError(f"unconstrained: Vivado has no clock {missing}", log)

    if _V_CROSS_END not in text.splitlines():
        raise TimingError("Vivado: the crossing report is incomplete (no end line)", log)
    budget = budget_ns(achieved)
    rows, counts, worst = [], {}, {}
    synchronous: dict[str, tuple[float, float]] = {}
    for m in _V_CROSS.finditer(text):
        key = f"{m['a']}->{m['b']}"
        req, slack = float(m["req"]), float(m["slack"])
        if {m["a"], m["b"]} == SYNCHRONOUS:
            if key not in synchronous or slack < synchronous[key][0]:
                synchronous[key] = (slack, req)
            continue
        rows.append((m["a"], m["b"], m["start"], m["srole"], m["end"], m["erole"]))
        counts[key] = counts.get(key, 0) + 1
        marked = m["srole"] == cdc.CDC_SOURCE and m["erole"] == cdc.CDC_SYNC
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
    if "Timing constraints are not met." in text:
        raise TimingError("Vivado reports timing constraints not met", log)
    failed = sorted(k for k, d in timing.items() if not d.met)
    if failed:
        raise TimingError(f"timing not met: {', '.join(failed)}", log)
    return timing, counts


def vivado_mmcm(text: str, log: Path) -> Fraction:
    """The project clock the routed MMCM produces, from its read-back properties."""
    props = {m["prop"]: m["value"] for m in _V_MMCM.finditer(text)}
    try:
        mult = Fraction(props["CLKFBOUT_MULT_F"])
        div = Fraction(props["CLKOUT0_DIVIDE_F"])
        divclk = int(props["DIVCLK_DIVIDE"])
    except (KeyError, ValueError) as e:
        raise ProjectClockError(f"Vivado: cannot read the MMCM's properties: {props}", log) from e
    return Fraction(arty_demo.OSC_HZ) * mult / (divclk * div)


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


def parse_nextpnr(text: str, achieved: Fraction, log: Path) -> dict[str, TimingDomain]:
    """Timing per clock and per crossing pair from a nextpnr-xilinx log (the post-route
    report) and the pre-pack script's `tt-harness clock:` lines.

    Raises `TimingError` for a clock net the script did not constrain (timed at a default),
    a domain with no clock or no timing line, a target other than the domain's frequency, a
    crossing pair over the budget, or failing timing; `ProjectClockError` when the project clock
    was constrained at another frequency than the setting's.
    """
    want = expected_mhz(achieved)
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
    for domain in DOMAINS:
        if domain not in nets.values():
            raise TimingError(f"unconstrained: nextpnr has no {domain} clock", log)
    routed = text.rfind(_N_ROUTED)
    if routed < 0:
        raise TimingError("nextpnr log has no post-route timing report", log)
    report = text[routed:]
    timing: dict[str, TimingDomain] = {}
    for m in NEXTPNR_FMAX.finditer(report):
        net = m["name"]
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
            kind="project" if domain == PROJECT else "sys",
            setup_slack_ns=1000.0 / target - 1000.0 / got,
            requirement_ns=1000.0 / target,
        )
        if previous is None or (d.setup_slack_ns or 0) < (previous.setup_slack_ns or 0):
            timing[domain] = d  # the project clock has two nets: its BUFG and its BUFGCE
    for domain in DOMAINS:
        if domain not in timing:
            raise TimingError(f"unconstrained: clock {domain} has no timing line", log)
    budget = budget_ns(achieved)
    worst: dict[str, float] = {}
    for m in _N_DELAY.finditer(report):
        ends = []
        for side in ("from", "to"):
            edge = m[side].strip()
            if edge.startswith("<"):
                ends.append(None)  # an I/O path
                continue
            name = edge.partition(" ")[2].strip()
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
        # a crossing within the budget.
        synchronous = {a, b} == SYNCHRONOUS
        limit = 1000.0 / max(want[a], want[b]) if synchronous else budget
        timing[key] = TimingDomain(
            constraint_mhz=1000.0 / limit,
            achieved_mhz=None,
            met=delay <= limit,
            kind="sys" if synchronous else "cross",
            setup_slack_ns=limit - delay,
            requirement_ns=limit,
        )
    failed = sorted(k for k, d in timing.items() if not d.met)
    if failed:
        raise TimingError(f"timing not met: {', '.join(failed)}", log)
    return timing


# The netlist walk (openXC7) -------------------------------------------------------------------

FLIP_FLOPS = ("FDRE", "FDSE", "FDCE", "FDPE")
CLOCK_BUFFERS = {
    "BUFG": "I",
    "BUFGCE": "I",
    "BUFGCTRL": "I0",
    "BUFH": "I",
    "BUFHCE": "I",
    "IBUF": "I",
}
CLOCK_SOURCES = ("MMCME2_ADV", "PLLE2_ADV")
# Sequential cells: their clock pins.
_SEQ_CLOCK = {
    **{t: ("C",) for t in FLIP_FLOPS},
    "SRL16E": ("CLK",),
    "SRLC32E": ("CLK",),
    "RAMB18E1": ("CLKARDCLK", "CLKBWRCLK"),
    "RAMB36E1": ("CLKARDCLK", "CLKBWRCLK"),
}
_LUTRAM = re.compile(r"^RAM(32|64|128|256)(X\d+[SD]|M)$")
_RAMB_SKIP = re.compile(r"^(CASCADE|REGCLK|INJECT|CLK)")


_BRAM_A = ("ADDRARDADDR", "ENARDEN", "REGCEAREGCE", "RSTRAMARSTRAM", "RSTREGARSTREG", "WEA")
_BRAM_B = ("ADDRBWRADDR", "ENBWREN", "REGCEB", "RSTRAMB", "RSTREGB", "WEBWE")
_BRAM_DATA = {"DIADI": "A", "DIPADIP": "A", "DIBDI": "B", "DIPBDIP": "B"}
_BRAM_OUT = {"DOADO": "A", "DOPADOP": "A", "DOBDO": "B", "DOPBDOP": "B"}


def _bram_pin_clock(pin: str, mode: str) -> str:
    """The clock pin a block RAM data pin belongs to. TDP: each port's pins with its own
    clock. SDP (7 series): port A reads (all of `DO*` with CLKARDCLK) and port B writes (all
    of `DI*` with CLKBWRCLK)."""
    if pin in _BRAM_A:
        return "CLKARDCLK"
    if pin in _BRAM_B:
        return "CLKBWRCLK"
    if pin in _BRAM_DATA:
        side = "B" if mode == "SDP" else _BRAM_DATA[pin]
    elif pin in _BRAM_OUT:
        side = "A" if mode == "SDP" else _BRAM_OUT[pin]
    else:
        raise ValueError(f"block RAM pin {pin} belongs to no known port")
    return "CLKARDCLK" if side == "A" else "CLKBWRCLK"


# Cells the walk passes through as combinational logic; any other type is an error.
COMBINATIONAL = re.compile(r"^(LUT[1-6]|MUXF[78]|CARRY4|INV|BUF|IBUF|OBUF|OBUFT|IOBUF|GND|VCC)$")


@dataclass
class NetlistCrossings:
    counts: dict[str, int] = field(default_factory=dict)  # "a->b" -> endpoints
    offenders: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def netlist_crossings(netlist: dict, top: str) -> NetlistCrossings:
    """Every path between clock domains in a Yosys netlist (see the module docstring).

    Domains are found from each clock pin's net, followed back through clock buffers to its
    source: the input port `clk100` is `osc`, the flip-flop marked `(CLOCK_ATTR, "sys")` is
    `sys`, MMCME2_ADV.CLKOUT0 is `project`. Anything else (a clock made by logic, an unknown
    cell) is in `errors`, as is a cell type the walk does not know.
    """
    module = netlist["modules"][top]
    cells = module["cells"]
    out = NetlistCrossings()
    driver: dict = {}  # bit -> (cell name, pin)
    for name, cell in cells.items():
        for pin, direction in cell.get("port_directions", {}).items():
            if direction == "output":
                for bit in cell["connections"].get(pin, []):
                    driver[bit] = (name, pin)
    ports = {
        bit: pname
        for pname, port in module.get("ports", {}).items()
        if port.get("direction") == "input"
        for bit in port["bits"]
    }
    roles: dict = {}  # bit -> role
    sys_bits: set = set()
    for net in module["netnames"].values():
        attrs = net.get("attributes", {})
        role = str(attrs.get(cdc.CDC_ATTR, "")).strip()
        if role:
            for bit in net["bits"]:
                roles[bit] = role
        if str(attrs.get(arty_demo.CLOCK_ATTR, "")).strip() == SYS:
            sys_bits.update(net["bits"])

    def cell_role(name: str) -> str:
        cell = cells[name]
        found = str(cell.get("attributes", {}).get(cdc.CDC_ATTR, "")).strip()
        if found:
            return found
        for pin, direction in cell.get("port_directions", {}).items():
            if direction == "output":
                for bit in cell["connections"].get(pin, []):
                    if bit in roles:
                        return roles[bit]
        return NONE_ROLE

    clock_memo: dict = {}

    def clock_domain(bit) -> str | None:
        """The domain of a clock net, None for a constant (a tied-off clock pin)."""
        if bit in ("0", "1", "x", "z"):
            return None
        if bit in clock_memo:
            return clock_memo[bit]
        current, hops = bit, 0
        result = None
        while hops < 16:
            hops += 1
            if current in ports:
                result = OSC if ports[current] == arty_demo.OSC_PORT else f"port {ports[current]}"
                break
            found = driver.get(current)
            if found is None:
                result = "an undriven net"
                break
            name, pin = found
            ctype = cells[name]["type"]
            if ctype in CLOCK_BUFFERS:
                ins = cells[name]["connections"].get(CLOCK_BUFFERS[ctype], [])
                if len(ins) != 1:
                    result = f"{ctype} {name} with no input"
                    break
                current = ins[0]
                continue
            if ctype == "MMCME2_ADV" and pin == "CLKOUT0":
                result = PROJECT
            elif ctype in FLIP_FLOPS and current in sys_bits:
                result = SYS
            else:
                result = f"{ctype}.{pin} ({name})"
            break
        else:
            result = "a chain of more than 16 clock buffers"
        clock_memo[bit] = result
        if result not in DOMAINS:
            out.errors.append(f"a clock net comes from {result}, which is no known domain")
        return result

    def output_domain(name: str, pin: str) -> str | None:
        """The clock domain of a sequential cell's output pin."""
        cell = cells[name]
        ctype = cell["type"]
        conns = cell["connections"]
        if ctype in FLIP_FLOPS or ctype in ("SRL16E", "SRLC32E"):
            clk = _SEQ_CLOCK[ctype][0]
            return clock_domain(conns[clk][0]) if conns.get(clk) else None
        if ctype in ("RAMB18E1", "RAMB36E1"):
            mode = str(cell.get("parameters", {}).get("RAM_MODE", "TDP")).strip()
            clk = _bram_pin_clock(pin, mode)
            return clock_domain(conns[clk][0]) if conns.get(clk) else None
        if _LUTRAM.match(ctype):
            return clock_domain(conns["WCLK"][0]) if conns.get("WCLK") else None
        raise AssertionError(ctype)

    def sequential(ctype: str) -> bool:
        return ctype in _SEQ_CLOCK or bool(_LUTRAM.match(ctype))

    # Per bit: domain -> (an unmarked source, a marked source), as cell names or None.
    memo: dict = {}

    def local(bit) -> tuple[dict, list]:
        """What the cell driving `bit` contributes itself, and the input bits whose sources
        reach `bit` through it."""
        name, pin = driver[bit]
        cell = cells[name]
        ctype = cell["type"]
        dirs = cell.get("port_directions", {})
        own: dict = {}
        through: list = []
        if sequential(ctype):
            try:
                d = output_domain(name, pin)
            except ValueError as e:
                out.errors.append(f"{ctype} {name}: {e}")
                d = None
            if d is not None:
                marked = cell_role(name) == cdc.CDC_SOURCE
                own[d] = (None, name) if marked else (name, None)
            if _LUTRAM.match(ctype) or ctype in ("SRL16E", "SRLC32E"):
                # The read address reaches the output without a clock.
                for p, bits in cell["connections"].items():
                    if dirs.get(p) == "input" and re.match(r"^(A|DPRA|ADDR)", p):
                        through += bits
        elif ctype in CLOCK_BUFFERS and ctype != "IBUF":
            out.errors.append(f"the clock {ctype} {name} drives a data pin")
        elif ctype in CLOCK_SOURCES:
            pass  # LOCKED and the like: asynchronous, no clock domain
        elif COMBINATIONAL.match(ctype):
            for p, bits in cell["connections"].items():
                if dirs.get(p) == "input":
                    through += bits
        else:
            out.errors.append(f"cell {name} of type {ctype} is not known to the walk")
        return own, through

    def trivial(bit) -> bool:
        return bit in ("0", "1", "x", "z") or bit in ports or bit not in driver

    def sources(root) -> dict:
        """Iterative depth-first walk (no recursion: logic can be deep)."""
        if trivial(root):
            return {}
        stack = [(root, False)]
        pending: dict = {}  # bit -> (own, through), expanded and waiting for its inputs
        while stack:
            bit, expanded = stack.pop()
            if bit in memo:
                continue
            if not expanded:
                if bit in pending:
                    out.errors.append(f"a combinational loop through {driver[bit][0]}")
                    memo[bit] = {}
                    continue
                own, through = local(bit)
                pending[bit] = (own, through)
                stack.append((bit, True))
                for b in through:
                    if not trivial(b) and b not in memo:
                        stack.append((b, False))
                continue
            own, through = pending.pop(bit)
            result = dict(own)
            for b in through:
                for d, (u, m) in memo.get(b, {}).items():
                    ou, om = result.get(d, (None, None))
                    result[d] = (ou or u, om or m)
            memo[bit] = result
        return memo.get(root, {})

    for name, cell in cells.items():
        ctype = cell["type"]
        if not sequential(ctype):
            continue
        conns = cell["connections"]
        mode = str(cell.get("parameters", {}).get("RAM_MODE", "TDP")).strip()
        role = cell_role(name)
        for pin, bits in conns.items():
            if cell.get("port_directions", {}).get(pin) != "input":
                continue
            if ctype in FLIP_FLOPS or ctype in ("SRL16E", "SRLC32E"):
                if pin in _SEQ_CLOCK[ctype]:
                    continue
                clk = _SEQ_CLOCK[ctype][0]
            elif ctype in ("RAMB18E1", "RAMB36E1"):
                if _RAMB_SKIP.match(pin) or all(b in ("0", "1", "x") for b in bits):
                    continue
                try:
                    clk = _bram_pin_clock(pin, mode)
                except ValueError as e:
                    out.errors.append(f"{ctype} {name}: {e}")
                    continue
            else:  # distributed RAM: every input with the write clock
                if pin == "WCLK":
                    continue
                clk = "WCLK"
            if not conns.get(clk):
                continue
            here = clock_domain(conns[clk][0])
            if here is None:
                continue
            for bit in bits:
                for d, (unmarked, marked) in sources(bit).items():
                    if d == here or d is None:
                        continue
                    key = f"{d}->{here}"
                    if unmarked is not None:
                        out.offenders.append(
                            f"{key}: {unmarked} -> {name}.{pin} starts at a register that is "
                            f"not a {cdc.CDC_SOURCE}"
                        )
                    if marked is not None and role != cdc.CDC_SYNC:
                        out.offenders.append(
                            f"{key}: {marked} -> {name}.{pin} ends at a register that is not "
                            f"a {cdc.CDC_SYNC}"
                        )
                    if marked is not None and role == cdc.CDC_SYNC:
                        out.counts[key] = out.counts.get(key, 0) + 1
    out.errors = sorted(set(out.errors))
    return out


def check_netlist_crossings(found: NetlistCrossings, log: Path) -> dict[str, int]:
    if found.errors:
        raise TimingError(
            "unconstrained: the netlist has clocks or cells outside the known domains: "
            + "; ".join(found.errors[:20]),
            log,
        )
    if found.offenders:
        unique = sorted(set(found.offenders))
        raise CrossingError(
            f"{len(unique)} path(s) between clock domains outside the crossings' registers: "
            + "; ".join(unique[:20]),
            log,
        )
    return dict(sorted(found.counts.items()))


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


def yosys_resources(stat: str) -> dict[str, int]:
    """LUT, FF, RAMB36, RAMB18, LUTRAM, SRL and DSP counts from Yosys's `stat` (the last
    report in the text)."""
    counts: dict[str, int] = {}
    for m in _YOSYS_CELL.finditer(stat):
        counts[m["type"]] = int(m["n"])
    out = {
        "LUT": sum(n for t, n in counts.items() if re.fullmatch(r"LUT[1-6]", t)),
        "FF": sum(n for t, n in counts.items() if t in FLIP_FLOPS),
        "RAMB36": counts.get("RAMB36E1", 0),
        "RAMB18": counts.get("RAMB18E1", 0),
        "LUTRAM": sum(n for t, n in counts.items() if _LUTRAM.match(t)),
        "SRL": counts.get("SRL16E", 0) + counts.get("SRLC32E", 0),
        "LUT_SITES": sum(n for t, n in counts.items() if re.fullmatch(r"LUT[1-6]", t))
        + sum(n * LUT_SITES.get(t, 0) for t, n in counts.items()),
        "DSP": counts.get("DSP48E1", 0),
    }
    return out


def check_part(used: dict[str, float], where: str, log: Path) -> float:
    """`BuildError` if `used` (LUT, FF, RAMB36, RAMB18; LUT and FF where the tool's count is
    comparable) is over the XC7A35T (`arty_demo.PART_LIMITS`). Returns the block RAM tiles
    used (a RAMB18 is half a tile)."""
    if "RAMB36" not in used or "RAMB18" not in used:
        raise BuildError(f"{where}: no block RAM figures in {used}", log)
    limits = arty_demo.PART_LIMITS
    tiles = used["RAMB36"] + used["RAMB18"] / 2
    over = [
        f"{used[k]:g} {k} of {limits[k]}"
        for k in ("LUT", "FF")
        if k in used and used[k] > limits[k]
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


def nextpnr_part_use(resources: dict[str, int]) -> dict[str, int]:
    """nextpnr-xilinx's placed counts the part check compares: FF and block RAM. Its LUT
    bels (`SLICE_LUTX`) are half-LUT units, not LUT6 sites, so the LUT check is Yosys's."""
    return {
        "FF": resources.get("pnr:SLICE_FFX", 0),
        "RAMB36": resources.get("pnr:RAMB36E1", 0),
        "RAMB18": resources.get("pnr:RAMB18E1", 0),
    }


def yosys_part_use(resources: dict[str, int]) -> dict[str, int]:
    return {
        "LUT": resources["LUT_SITES"],
        "FF": resources["FF"],
        "RAMB36": resources["RAMB36"],
        "RAMB18": resources["RAMB18"],
    }


def vivado_part_use(resources: dict[str, float]) -> dict[str, float]:
    keys = ("LUT", "FF", "RAMB36", "RAMB18")
    return {k: resources[k] for k in keys if k in resources}


# The flows ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FlowResult:
    """What a flow's gates found, before the bitstream gate."""

    timing: dict[str, TimingDomain]
    crossings: dict[str, int]
    input_drivers: tuple[tuple[str, str], ...]
    resources: dict[str, float]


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


def gate_feedback(bitstream: Path, out_dir: Path, log: Path) -> str:
    """Decode the bitstream and require the MMCM's dedicated feedback; return its source."""
    board = cb.ARTY
    decoded = out_dir / f"{arty_demo.TOP}.decoded.fasm"
    cb.decode_bitstream(bitstream, board.parts["openxc7"], decoded, log)
    try:
        source = mmcm_fasm.check_feedback(decoded.read_text())
    except mmcm_fasm.FeedbackError as e:
        raise BuildError(f"feedback: {e}", log) from e
    _note(log, f"feedback: CLKFBIN from {source}")
    return source


def release_bitstream(unchecked: Path, out_dir: Path, log: Path) -> tuple[Path, str]:
    """The last gate: decode `unchecked` and require the MMCM's own feedback. On success it
    becomes `arty_demo.bit` (returned with the feedback source); on any failure it is
    deleted, so no bitstream is left."""
    bitstream = Path(out_dir) / f"{arty_demo.TOP}.bit"
    try:
        if not unchecked.is_file():
            raise BuildError(f"no bitstream was written ({unchecked})", log)
        feedback = gate_feedback(unchecked, out_dir, log)
    except BaseException:
        unchecked.unlink(missing_ok=True)
        raise
    unchecked.rename(bitstream)
    return bitstream, feedback


# openXC7 -----------------------------------------------------------------------------------

PREPACK = """\
# Generated by tt_harness.demo_build: constrain every global clock buffer's output from what
# drives it (nextpnr-xilinx 0.8.2 carries no constraint through an IBUF, an MMCM or a
# buffer), and refuse any clock net this does not constrain.
OSC_MHZ = {osc_mhz!r}
SYS_MHZ = {sys_mhz!r}
PROJECT_MHZ = {project_mhz!r}
BUFFERS = {{"BUFG": "I", "BUFGCE": "I", "BUFGCTRL": "I0"}}
CLOCK_PINS = ("C", "CLK", "WCLK", "CLKARDCLK", "CLKBWRCLK", "G")
known = set()
for name, cell in ctx.cells:
    if cell.type not in BUFFERS:
        continue
    out_net = cell.ports["O"].net
    in_net = cell.ports[BUFFERS[cell.type]].net
    driver = in_net.driver.cell if in_net is not None and in_net.driver is not None else None
    if out_net is None or driver is None:
        raise RuntimeError(f"tt-harness: clock buffer {{name}} is not driven or drives nothing")
    if driver.type == "IBUF":
        domain, mhz = "osc", OSC_MHZ
    elif driver.type == "MMCME2_ADV":
        domain, mhz = "project", PROJECT_MHZ
    elif driver.type in ("FDRE", "FDSE", "FDCE", "FDPE"):
        domain, mhz = "sys", SYS_MHZ
    else:
        raise RuntimeError(f"tt-harness: clock buffer {{name}} is driven by a {{driver.type}}")
    ctx.addClock(out_net.name, mhz)
    known.add(out_net.name)
    print(f"tt-harness clock: domain {{domain}} net '{{out_net.name}}' {{mhz}} MHz "
          f"(buffer {{name}} type {{cell.type}} driven by {{driver.type}})")
for name, cell in ctx.cells:
    for port, info in cell.ports:
        if port not in CLOCK_PINS or info.net is None or info.net.name in known:
            continue
        drv = info.net.driver.cell if info.net.driver is not None else None
        if drv is not None and drv.name == name:
            continue  # an output called like a clock pin
        if drv is not None and drv.type in ("GND", "VCC"):
            continue
        if cell.type in BUFFERS or cell.type == "MMCME2_ADV":
            continue
        raise RuntimeError(f"tt-harness: {{name}}.{{port}} is clocked by '{{info.net.name}}', "
                           "which is not a constrained clock")
"""


def _project_files(job: _Job) -> tuple[list[Path], list[Path]]:
    return verilate.project_files(job.sources)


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
    clocks = input_gate.yosys_driver_clocks(
        netlist, job.top, nets, clock_sources=(("MMCME2_ADV", "CLKOUT0"),)
    )
    inputs = gate_inputs(
        job.gen.top_v.read_text(),
        drivers,
        clocks,
        job.gen.project_clock_net,
        ("BUFGCE",),
        ("MMCME2_ADV", "CLKOUT0"),
        job.log,
        f"{job.project.id} openXC7",
    )

    prepack = out / "clocks.py"
    mhz = expected_mhz(job.achieved)
    prepack.write_text(PREPACK.format(osc_mhz=mhz[OSC], sys_mhz=mhz[SYS], project_mhz=mhz[PROJECT]))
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
        rc = verilate.run(cmd, job.log, out, STEP_TIMEOUT_S)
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
    check_part(nextpnr_part_use(placed), "nextpnr-xilinx (placed)", job.log)
    resources.update(placed)
    return FlowResult(timing, crossings, inputs, resources)


_N_UTIL = re.compile(
    r"^Info:\s+(?P<bel>\w+):\s+(?P<used>\d+)/\s*(?P<total>\d+)\s+\d+%", re.MULTILINE
)


def nextpnr_resources(text: str) -> dict[str, int]:
    """nextpnr-xilinx's device utilisation: each bel type in use, keyed `pnr:<bel>`."""
    start = text.rfind("Info: Device utilisation:")
    if start < 0:
        return {}
    block = text[start : start + 4000]
    used = ((m["bel"], int(m["used"])) for m in _N_UTIL.finditer(block))
    return {f"pnr:{bel}": n for bel, n in used if n}


# Vivado ------------------------------------------------------------------------------------

VIVADO_CONSTRAINTS = """\
# Generated by tt_harness.demo_build. No false path and no clock group: every crossing is a
# bounded data path between the registers the crossings mark (tt_harness.core.cdc).
create_clock -name osc -period {osc_ns:.3f} [get_ports {osc_port}]
set div [get_cells -hier -filter {{{clock_attr} == sys}}]
if {{[llength $div] != 1}} {{ error "tt-harness: expected one sys divider, found $div" }}
create_generated_clock -name sys -source [get_pins -of $div -filter {{REF_PIN_NAME == C}}] \\
    -divide_by 2 [get_pins -of $div -filter {{REF_PIN_NAME == Q}}]
set mmcm [get_cells -hier -filter {{REF_NAME == MMCME2_ADV}}]
if {{[llength $mmcm] != 1}} {{ error "tt-harness: expected one MMCME2_ADV, found $mmcm" }}
create_generated_clock -name project [get_pins -of $mmcm -filter {{REF_PIN_NAME == CLKOUT0}}]
proc tt_marked {{role clock}} {{
    set regs [all_registers -clock [get_clocks $clock]]
    set out {{}}
    foreach c [get_cells -quiet -hier -filter "{cdc_attr} == $role"] {{
        if {{[lsearch -exact $regs $c] >= 0}} {{ lappend out $c }}
    }}
    return $out
}}
foreach {{a b}} {{sys project project sys}} {{
    set from [tt_marked {source} $a]
    set to [tt_marked {sync} $b]
    puts "tt-harness constraint: $a -> $b from [llength $from] to [llength $to] max_delay {budget:.3f}"
    if {{[llength $from] && [llength $to]}} {{
        set_max_delay -datapath_only {budget:.3f} -from $from -to $to
    }}
}}
"""

VIVADO_FACTS = """\
foreach c [get_clocks] {{
    puts "tt-harness clock: [get_property NAME $c] period [get_property PERIOD $c] generated [get_property IS_GENERATED $c]"
}}
foreach c [get_clocks] {{
    foreach {{kind flag}} {{setup -setup hold -hold}} {{
        set p [get_timing_paths -from $c -to $c -max_paths 1 $flag]
        if {{[llength $p]}} {{
            puts "tt-harness slack: [get_property NAME $c] $kind [get_property SLACK $p]"
        }} else {{
            puts "tt-harness slack: [get_property NAME $c] $kind none"
        }}
    }}
}}
set mmcm [get_cells -hier -filter {{REF_NAME == MMCME2_ADV}}]
foreach prop {{COMPENSATION DIVCLK_DIVIDE CLKFBOUT_MULT_F CLKOUT0_DIVIDE_F CLKIN1_PERIOD}} {{
    puts "tt-harness mmcm: $prop [get_property $prop $mmcm]"
}}
set clkout0 [get_nets -of [get_pins -of $mmcm -filter {{REF_PIN_NAME == CLKOUT0}}]]
foreach g [get_cells -hier -filter {{REF_NAME == BUFGCTRL}}] {{
    set i0 [get_nets -of [get_pins -of $g -filter {{REF_PIN_NAME == I0}}]]
    if {{$i0 eq $clkout0}} {{
        puts "tt-harness project clock net: [get_nets -of [get_pins -of $g -filter {{REF_PIN_NAME == O}}]]"
    }}
}}
proc tt_role {{pin}} {{
    set role [get_property -quiet {cdc_attr} [get_cells -of $pin]]
    if {{$role eq ""}} {{ return none }}
    return $role
}}
foreach a [get_clocks] {{ foreach b [get_clocks] {{
    if {{$a eq $b}} {{ continue }}
    set pair [lsort [list [get_property NAME $a] [get_property NAME $b]]]
    foreach p [get_timing_paths -from $a -to $b -max_paths 100000 -nworst 1] {{
        set s [get_property STARTPOINT_PIN $p]
        set e [get_property ENDPOINT_PIN $p]
        set slack [get_property SLACK $p]
        set req [get_property REQUIREMENT $p]
        if {{$slack eq ""}} {{ set slack inf }}
        if {{$req eq ""}} {{ set req inf }}
        puts "tt-harness cross: $a -> $b start [get_cells -of $s] role [tt_role $s] end [get_cells -of $e] role [tt_role $e] slack $slack requirement $req"
    }}
    if {{$pair eq [lsort {{{synchronous}}}]}} {{ continue }}
    # Clock pins, not cells: a block RAM's other port is on another clock.
    set others {{}}
    foreach p [all_registers -clock $a -clock_pins] {{
        if {{[get_property -quiet {cdc_attr} [get_cells -of $p]] ne "{source}"}} {{ lappend others $p }}
    }}
    if {{[llength $others]}} {{
        foreach p [get_timing_paths -from $others -to $b -max_paths 1000 -nworst 1] {{
            puts "tt-harness cross unmarked: $a -> $b start [get_cells -of [get_property STARTPOINT_PIN $p]] end [get_cells -of [get_property ENDPOINT_PIN $p]]"
        }}
    }}
}}}}
puts "tt-harness cross: end"
"""


def vivado_facts() -> str:
    return VIVADO_FACTS.format(
        cdc_attr=cdc.CDC_ATTR, source=cdc.CDC_SOURCE, synchronous=" ".join(sorted(SYNCHRONOUS))
    )


def vivado_constraints(achieved: Fraction) -> str:
    return VIVADO_CONSTRAINTS.format(
        osc_ns=1e9 / arty_demo.OSC_HZ,
        osc_port=arty_demo.OSC_PORT,
        clock_attr=arty_demo.CLOCK_ATTR,
        cdc_attr=cdc.CDC_ATTR,
        source=cdc.CDC_SOURCE,
        sync=cdc.CDC_SYNC,
        budget=budget_ns(achieved),
    )


def _nettype_copies(job: _Job) -> tuple[list[Path], list[Path]]:
    """Copies of src/ with each `default_nettype none` read as `wire` (recorded), for
    Vivado's Synth 8-6735 (as `tt_harness.build` does for the compare build)."""
    src = job.sources.root / "src"
    files, include_dirs = _project_files(job)
    outside = [str(p) for p in [*files, *include_dirs] if not p.is_relative_to(src)]
    if outside:
        raise BuildError(f"{job.project.id}: {', '.join(outside)} not under {src}", job.log)
    dest = job.out_dir / "src-nettype-wire"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, symlinks=False)
    for path in sorted(dest.rglob("*")):
        if path.is_file() and path.suffix in (".v", ".sv", ".vh", ".svh"):
            text = path.read_bytes().decode("utf-8", errors="surrogateescape")
            fixed, count = rewrite_nettype_none(text)
            if count:
                path.write_bytes(fixed.encode("utf-8", errors="surrogateescape"))
                job.rewrites.append((str(src / path.relative_to(dest)), count))
    return (
        [dest / f.relative_to(src) for f in files],
        [dest / d.relative_to(src) for d in include_dirs],
    )


def _vivado_script(job: _Job, files: list[Path], dirs: list[Path]) -> Path:
    out = job.out_dir
    constraints = out / "constraints.tcl"
    constraints.write_text(vivado_constraints(job.achieved))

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
                vivado_facts(),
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
        files, dirs = _nettype_copies(job)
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
    routed = vivado_mmcm(facts, log)
    if routed != achieved:
        raise ProjectClockError(
            f"Vivado's MMCM makes {float(routed):.3f} Hz, not the setting's "
            f"{float(achieved):.3f} Hz",
            log,
        )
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
    inputs = gate_inputs(
        top_v, drivers, clocks, vivado_project_net(facts, log), (), None, log, "Vivado"
    )
    util = out / "utilization.rpt"
    if not util.is_file():
        raise BuildError("Vivado wrote no utilization report", log)
    resources = vivado_resources(util.read_text())
    check_part(vivado_part_use(resources), "Vivado (routed)", log)
    return FlowResult(timing, counts, inputs, resources)


# The build ------------------------------------------------------------------------------------

_FLOWS = {"openxc7": _openxc7, "vivado": _vivado}
_STALE_GLOBS = ("*.rpt", "*.bit", "*.fasm", "*.frames", "*.dcp", "*.build.json*", "nextpnr.log")


def record_path(out_dir: Path) -> Path:
    return Path(out_dir) / f"{arty_demo.TOP}.build.json"


def build(
    project_id: str,
    demo_json: Path,
    board: str,
    toolchain: str,
    out_dir: Path,
    *,
    jobs: int = MAX_JOBS,
    sources: Sources | None = None,
) -> DemoBuildResult:
    """Build the demo bitstream for `project_id` running `demo_json`; see the module
    docstring. `sources` (the fetched project) defaults to `pool.load_sources(project_id)`.

    Raises `DemoError` for an invalid `demo.json`, `ProjectClockError` for a project clock that
    cannot be made within 0.1%, `TimingError`, `CrossingError`, `InputDriverError` or
    `BuildError` when a gate fails or a tool does. No bitstream is left on failure.
    """
    if board not in BOARDS:
        raise ValueError(f"unknown board {board!r}; known: {', '.join(BOARDS)}")
    if toolchain not in _FLOWS:
        raise ValueError(f"unknown toolchain {toolchain!r}; known: {', '.join(TOOLCHAINS)}")
    if not 1 <= jobs <= MAX_JOBS:
        raise ValueError(f"jobs must be 1..{MAX_JOBS}, not {jobs}")
    board_mod = BOARDS[board]
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    for pattern in _STALE_GLOBS:
        for stale in out_dir.glob(pattern):
            stale.unlink()
    shutil.rmtree(out_dir / "src-nettype-wire", ignore_errors=True)
    log = out_dir / LOG_NAME
    log.write_text(f"tt-harness build-demo {project_id} {demo_json} {board} {toolchain}\n")
    text = Path(demo_json).read_bytes()
    if sources is None:
        sources = pool.load_sources(project_id)
    project = sources.project
    if project.id != project_id:
        raise ValueError(f"sources are for {project.id}, not {project_id}")
    entry = core.demo_entry(text, project.shuttle)  # DemoError: before anything is built
    check_clock(entry.clock_hz, Fraction(entry.clock_hz), log)  # refuses 0
    try:
        screen = prescreen.check(sources, out_dir / "prescreen")
    except prescreen.PrescreenError as e:
        raise BuildError(f"{project.id}: pre-screen (yosys) failed: {e}", log) from e
    language = SYSTEMVERILOG if sources.needs_sv or screen.sv_retried else VERILOG
    _note(log, f"sources read as {language}; derived clocks {screen.derived_clocks}")

    gen = board_mod.generate(project, text, toolchain, out_dir)
    setting = gen.soc.core.slot.clock.setting
    num, den = core.achieved_clock(gen.soc.core.slot)
    achieved = Fraction(num, den)
    check_clock(entry.clock_hz, achieved, log)
    _note(
        log,
        f"project clock {entry.clock_hz} Hz: MMCM DIVCLK {setting.divclk} MULT {setting.mult} "
        f"DIV {setting.div} -> {float(achieved):.6f} Hz; crossing budget "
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
    bitstream, feedback = release_bitstream(job.unchecked_bit, out_dir, log)
    timing, crossings = found.timing, found.crossings
    inputs, resources = found.input_drivers, found.resources
    limitations: list[str] = []
    if toolchain == "openxc7":
        limitations += [
            LIMIT_NO_HOLD,
            LIMIT_CROSS,
            LIMIT_NO_DSP,
            LIMIT_ASYNC_REG,
            LIMIT_MMCM_DECODE,
        ]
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
        limitations=tuple(limitations),
        language=language,
        source_rewrites=tuple(job.rewrites),
    )
    record = {
        "project": project.id,
        "commit": project.commit,
        "demo_json_sha256": hashlib.sha256(text).hexdigest(),
        "board": board,
        "toolchain": toolchain,
        "part": job.part,
        "clock_hz": entry.clock_hz,
        "achieved_clock_hz": [achieved.numerator, achieved.denominator],
        "mmcm": {"divclk": setting.divclk, "mult": setting.mult, "div": setting.div},
        "timing": {k: asdict(d) for k, d in sorted(timing.items())},
        "crossings": crossings,
        "feedback_source": feedback,
        "input_drivers": [list(i) for i in inputs],
        "resources": resources,
        "limitations": limitations,
        "source_rewrites": [list(r) for r in job.rewrites],
        "firmware_sha256": _sha256(gen.firmware_image),
        "bitstream_sha256": _sha256(bitstream),
        "tt_harness_version": __version__,
    }
    path = record_path(out_dir)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    partial.rename(path)
    return result
