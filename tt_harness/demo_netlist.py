# SPDX-License-Identifier: Apache-2.0
"""The demo build's netlist walk (openXC7): every path between clock domains in Yosys's
netlist, the one nextpnr-xilinx reads (`netlist_crossings`), and the gate on it
(`check_netlist_crossings`).

Every sequential cell's data inputs are traced back through combinational cells to the
registers they come from. A path between two domains must start at a register marked
`CDC_SOURCE` and end at one marked `CDC_SYNC` (`tt_harness.core.cdc`, read with
`cdc.role_of`). A block RAM's ports each belong to their own clock, so the framebuffer
(written in `project`, read in `sys`) passes only as block RAM; as distributed RAM its read
would be an unmarked path from `project`. `tt_harness.demo_build` runs it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from tt_harness import input_gate
from tt_harness import project_clocks as pc
from tt_harness.boards import arty_demo
from tt_harness.build import BuildError, TimingError
from tt_harness.core import cdc

# The clock domains of the demo SoC (`tt_harness.demo_build`'s docstring).
OSC, SYS, PROJECT = "osc", "sys", "project"
DOMAINS = (OSC, SYS, PROJECT)
NONE_ROLE = "none"  # the role of an unmarked register


class CrossingError(BuildError):
    """A path between clock domains does not start and end at a crossing's own registers."""


# The walk -------------------------------------------------------------------

# input_gate's: the flip-flop types, and the clock buffers a clock net is followed back
# through (each with one clock input, pin `I`; a BUFGCTRL is not one, and is an unknown cell).
FLIP_FLOPS = input_gate.FLIP_FLOPS
CLOCK_BUFFERS = input_gate.CLOCK_BUFFERS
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
# A set or clear tied to one of these is off, as the toolchains' facts scripts read it.
TIED = ("0", "1", "x", "z")


def _root(name: str) -> str:
    """The name of the root a flip-flop drives, in the facts given to `classify`."""
    return f"{name}/Q"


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
    `sys`, MMCME2_ADV.CLKOUT0 is `project`. A flip-flop's output that is a clock (a clock the
    project derives) is in the `project` family when that flip-flop is clocked from
    `project`: its paths with `project` are timed, not crossings, and its paths with `sys`
    or `osc` are crossings like `project`'s. Anything else (a flip-flop on another clock, a
    clock made by other logic, an unknown cell) is in `errors`, as is a cell type the walk
    does not know.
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

    def _role(attrs: dict, where: str) -> str | None:
        try:
            return cdc.role_of(attrs)
        except ValueError as e:
            out.errors.append(f"{where}: {e}")
            return None

    roles: dict = {}  # bit -> role
    sys_bits: set = set()
    for net in module["netnames"].values():
        attrs = net.get("attributes", {})
        role = _role(attrs, "net")
        if role:
            for bit in net["bits"]:
                roles[bit] = role
        if str(attrs.get(arty_demo.CLOCK_ATTR, "")).strip() == SYS:
            sys_bits.update(net["bits"])

    def cell_role(name: str) -> str:
        cell = cells[name]
        found = _role(cell.get("attributes", {}), f"cell {name}")
        if found:
            return found
        for pin, direction in cell.get("port_directions", {}).items():
            if direction == "output":
                for bit in cell["connections"].get(pin, []):
                    if bit in roles:
                        return roles[bit]
        return NONE_ROLE

    clock_memo: dict = {}

    def clock_source(bit) -> tuple[str, str] | None:
        """The cell and pin a clock net comes from, through clock buffers."""
        for _ in range(input_gate.MAX_CLOCK_HOPS):
            found = driver.get(bit)
            if found is None or cells[found[0]]["type"] not in CLOCK_BUFFERS:
                return found
            ins = cells[found[0]]["connections"].get("I", [])
            if len(ins) != 1:
                return None
            bit = ins[0]
        return None

    def root_facts(name: str) -> dict[str, tuple[pc.Contributor, ...]]:
        """The facts `project_clocks.classify` reads, as the toolchain's script states them,
        for the root that flip-flop `name` drives and the roots above it up to the project
        clock (the caller has found it at the top); {} for a clock pin of unknown inversion."""
        facts: dict[str, tuple[pc.Contributor, ...]] = {}
        while name is not None and _root(name) not in facts:
            cell = cells[name]
            conns = cell["connections"]
            inverted = input_gate._inverted(cell)
            if inverted is None:
                return {}
            above = clock_source(conns["C"][0])
            parent = (
                above[0]
                if above and above[1] == "Q" and (cells[above[0]]["type"] in FLIP_FLOPS)
                else None
            )
            live = [
                b
                for b in conns.get(input_gate.ASYNC_PINS.get(cell["type"], ""), [])
                if b not in TIED
            ]
            facts[_root(name)] = (
                pc.Contributor(
                    cell=cell["type"],
                    clock=PROJECT if parent is None else f"root:{_root(parent)}",
                    falling=cell["type"].endswith("_1") != inverted,
                    direct=True,  # followed through clock buffers only
                    asynchronous=bool(live),
                ),
            )
            name = parent
        return facts

    def clock_domain(bit) -> str | None:
        """The domain of a clock net, None for a constant (a tied-off clock pin)."""
        if bit in ("0", "1", "x", "z"):
            return None
        if bit in clock_memo:
            return clock_memo[bit]
        current, hops = bit, 0
        result = None
        while hops < input_gate.MAX_CLOCK_HOPS:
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
                ins = cells[name]["connections"].get("I", [])
                if len(ins) != 1:
                    result = f"{ctype} {name} with no input"
                    break
                current = ins[0]
                continue
            if ctype == "MMCME2_ADV" and pin == "CLKOUT0":
                result = PROJECT
            elif ctype in FLIP_FLOPS and current in sys_bits:
                result = SYS
            elif ctype in FLIP_FLOPS and pin == "Q":
                # A clock the project derives from its own flip-flop: in the project family
                # when that flip-flop is on the project clock (or on such a clock itself) and
                # `project_clocks.classify` signs the root off, from the same facts the
                # toolchain's script gives it (`root_facts`): one rule for both.
                clock_memo[bit] = "a loop of clocks made by flip-flops"  # until known
                parent = cells[name]["connections"].get("C", [])
                via = clock_domain(parent[0]) if len(parent) == 1 else None
                if via != PROJECT:
                    result = f"{ctype}.{pin} ({name}) on the clock {via}"
                else:
                    facts = root_facts(name)
                    found = pc.classify(facts, PROJECT)[_root(name)] if facts else None
                    if found is None:
                        result = f"{ctype}.{pin} ({name}) with an unreadable IS_C_INVERTED"
                    elif found.signed_off:
                        result = PROJECT
                    else:
                        result = f"{ctype}.{pin} ({name}), {found.kind}: {found.reason}"
            else:
                result = f"{ctype}.{pin} ({name})"
            break
        else:
            result = f"a chain of more than {input_gate.MAX_CLOCK_HOPS} clock buffers"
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
