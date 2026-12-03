# SPDX-License-Identifier: Apache-2.0
"""The demo build's gates (`tt_harness.demo_build`), on saved report fragments.

The fragments under `tests/data/demo_build/` are real tool output: the Yosys netlists come
from `scripts/demo_build_fixtures.py`; the nextpnr log and the Vivado reports are cut from
the dvd_screensaver demo builds (25.175 MHz, `tests/data/demo_build/README.md`). Each bad
case is the good fragment with one thing changed.

The real builds are at the bottom, marked `toolchain` (openXC7) and `vivado`.
"""

from __future__ import annotations

import json
import re
import shutil
from fractions import Fraction
from pathlib import Path

import pytest

from tt_harness import clock_build as cb
from tt_harness import demo_build, demo_netlist, mmcm_fasm, pool, verdict
from tt_harness import project_clocks as pc
from tt_harness.build import BuildError, InputDriverError, TimingError
from tt_harness.core import cdc, clocking
from tt_harness.demo import validate
from tt_harness.demo_build import CrossingError, ProjectClockError

DATA = Path(__file__).parent / "data" / "demo_build"
FEEDBACK = Path(__file__).parent / "data" / "mmcm_feedback"
DVD = "tt07/tt_um_tinytapeout_dvd_screensaver"
LOGO = "tt08/tt_um_tinytapeout_logo_screensaver"
DEMOS = {
    DVD: DATA / "tt07-dvd-screensaver-25175000.json",
    LOGO: DATA / "tt08-logo-screensaver-31500000.json",
}
# The MMCM setting for 25.175 MHz from 100 MHz: 100 MHz * 9 / 35.75.
DVD_ACHIEVED = Fraction(100_000_000 * 9 * 4, 143)
# What the openXC7 bitstream gate requires of the dvd build's MMCM.
DVD_OPENXC7 = demo_build.BitstreamClock(clocking.solve(100_000_000, 25_175_000), True)
LOG = Path("build.log")


@pytest.fixture(autouse=True)
def _in_tmp_path(tmp_path: Path, monkeypatch) -> None:
    """The gates append to `LOG`, a relative path: keep it out of the checkout."""
    monkeypatch.chdir(tmp_path)


def _netlist(name: str) -> dict:
    return json.loads((DATA / f"yosys-crossing-{name}.json").read_text())


def _text(name: str) -> str:
    return (DATA / name).read_text()


def _vivado_out(tmp_path: Path, facts: str | None = None, **reports: str) -> Path:
    """A Vivado run's out dir from the saved fragments, with any of them replaced."""
    out = tmp_path / "vivado"
    out.mkdir(parents=True)
    files = {
        "check_timing.rpt": _text("vivado-check-timing.rpt"),
        "project-inputs.rpt": _text("vivado-project-inputs.rpt"),
        "utilization.rpt": _text("vivado-utilization.rpt"),
    }
    files.update(reports)
    for name, text in files.items():
        (out / name).write_text(text)
    return out


def _vivado_verify(out: Path, facts: str | None = None):
    return demo_build.vivado_verify(
        out,
        _text("vivado-facts.log") if facts is None else facts,
        _text("dvd-top-instance.v"),
        DVD_ACHIEVED,
        LOG,
    )


def test_the_fixtures_are_valid_single_project_demo_json() -> None:
    for project_id, path in DEMOS.items():
        shuttle = project_id.split("/")[0]
        doc = json.loads(path.read_text())
        assert validate.validate(doc, shuttle) == []
        assert len(doc["projects"]) == 1


# Step 1: the four gates --------------------------------------------------------------------


def test_cross_domain_path_outside_a_synchroniser_fails(tmp_path: Path) -> None:
    # openXC7: the walk on Yosys's netlist.
    good = demo_netlist.netlist_crossings(_netlist("good"), "crossing_fixture")
    assert demo_netlist.check_netlist_crossings(good, LOG) == {"project->sys": 1, "sys->project": 5}
    bad = demo_netlist.netlist_crossings(_netlist("bad"), "crossing_fixture")
    with pytest.raises(CrossingError, match=r"4 path\(s\) .*not a source"):
        demo_netlist.check_netlist_crossings(bad, LOG)
    # The same netlist with the destination's mark removed: a marked source into a plain
    # register is refused too.
    stripped = _netlist("good")
    for net in stripped["modules"]["crossing_fixture"]["netnames"].values():
        if net["attributes"].get(cdc.CDC_ATTR) == cdc.CDC_SYNC:
            net["attributes"] = {}
    with pytest.raises(CrossingError, match="not a sync"):
        demo_netlist.check_netlist_crossings(
            demo_netlist.netlist_crossings(stripped, "crossing_fixture"), LOG
        )

    # Vivado: every endpoint between the clocks, and the paths from unmarked registers.
    facts = _text("vivado-facts.log") + "\n" + _text("vivado-check-timing.rpt")
    assert _vivado_verify(_vivado_out(tmp_path / "good")).mmcm_readback == {
        "COMPENSATION": "INTERNAL",
        "DIVCLK_DIVIDE": "1",
        "CLKFBOUT_MULT_F": "9.000",
        "CLKOUT0_DIVIDE_F": "35.750",
        "CLKIN1_PERIOD": "10.000",
    }
    # (sys -> osc is the synchronous divider pair, not a crossing.)
    line = next(
        ln for ln in facts.splitlines() if ln.startswith("tt-harness cross: sys -> project ")
    )
    assert f"role {cdc.CDC_SYNC}" in line
    unsynced = line.replace(f"role {cdc.CDC_SYNC}", "role none")
    with pytest.raises(CrossingError, match="not a sync register"):
        demo_build.parse_vivado(facts.replace(line, unsynced), DVD_ACHIEVED, LOG)
    end = "tt-harness cross: end"
    unmarked = "tt-harness cross unmarked: project -> sys start slot/counter_reg[0] end x_reg[0]"
    with pytest.raises(CrossingError, match="starts at slot/counter_reg"):
        demo_build.parse_vivado(facts.replace(end, f"{unmarked}\n{end}"), DVD_ACHIEVED, LOG)


# The good fixture's clock bits: sys (BUFG_1's output) and project (the BUFGCE's output).
SYS_BIT, PROJECT_BIT = 43, 44


def _with_derived_clock(
    source_clock: int,
    sys_reader: str | None = None,
    root_type: str = "FDRE",
    root_pins: dict | None = None,
) -> dict:
    """The good fixture plus a clock made by a flip-flop on `source_clock` (dottee's
    `vsync` clocking `frame_counter`): `root` clocks two flip-flops that feed each other. With
    `sys_reader` a flip-flop on sys reads one of them, marked `sys_reader` (or unmarked: "").
    `root` is a `root_type`, with `root_pins` (its set or clear) in place of `R`."""
    netlist = _netlist("good")
    module = netlist["modules"]["crossing_fixture"]
    template = next(c for c in module["cells"].values() if c["type"] == "FDRE")

    def ff(clock: int, d: int, q: int, attributes: dict | None = None) -> dict:
        cell = json.loads(json.dumps(template))
        cell["connections"] = {"C": [clock], "CE": ["1"], "D": [d], "Q": [q], "R": ["0"]}
        cell["attributes"] = attributes or {}
        return cell

    root, a, b, s = 900, 901, 902, 903
    module["cells"]["root"] = ff(source_clock, root, root)
    module["cells"]["root"]["type"] = root_type
    if root_pins is not None:
        del module["cells"]["root"]["connections"]["R"]
        module["cells"]["root"]["connections"].update(root_pins)
        module["cells"]["root"]["port_directions"].update(dict.fromkeys(root_pins, "input"))
    module["cells"]["frame_counter_a"] = ff(root, b, a)
    module["cells"]["frame_counter_b"] = ff(root, a, b)
    if sys_reader is not None:
        marks = {cdc.CDC_ATTR: sys_reader} if sys_reader else {}
        module["cells"]["sys_reader"] = ff(SYS_BIT, a, s, marks)
    return netlist


def test_a_clock_derived_from_the_project_clock_is_in_the_project_family() -> None:
    found = demo_netlist.netlist_crossings(_with_derived_clock(PROJECT_BIT), "crossing_fixture")
    # Its paths with `project` are not crossings: the counts are the good fixture's.
    assert demo_netlist.check_netlist_crossings(found, LOG) == {
        "project->sys": 1,
        "sys->project": 5,
    }


def test_a_path_from_a_derived_clock_to_sys_is_still_a_crossing() -> None:
    unmarked = _with_derived_clock(PROJECT_BIT, sys_reader="")
    with pytest.raises(CrossingError, match=r"project->sys: frame_counter_a -> sys_reader\.D"):
        demo_netlist.check_netlist_crossings(
            demo_netlist.netlist_crossings(unmarked, "crossing_fixture"), LOG
        )


@pytest.mark.parametrize("clock", [SYS_BIT, 3], ids=["sys flip-flop", "top-level input"])
def test_a_clock_from_anything_but_the_project_clock_is_refused(clock: int) -> None:
    found = demo_netlist.netlist_crossings(_with_derived_clock(clock), "crossing_fixture")
    with pytest.raises(TimingError, match=r"a clock net comes from FDRE\.Q \(root\) on the clock"):
        demo_netlist.check_netlist_crossings(found, LOG)


@pytest.mark.parametrize(
    ("root_type", "pins"),
    [("FDCE", {"CLR": [SYS_BIT + 100]}), ("FDPE", {"PRE": [SYS_BIT + 100]})],
    ids=["FDCE live clear", "FDPE live set"],
)
def test_a_root_classify_would_not_sign_off_is_refused_at_the_netlist(root_type, pins) -> None:
    netlist = _with_derived_clock(PROJECT_BIT, root_type=root_type, root_pins=pins)
    found = demo_netlist.netlist_crossings(netlist, "crossing_fixture")
    with pytest.raises(
        TimingError,
        match=rf"comes from {root_type}\.Q \(root\), unclassified: a {root_type} with an "
        "asynchronous set or clear drives it",
    ):
        demo_netlist.check_netlist_crossings(found, LOG)


@pytest.mark.parametrize(
    ("root_type", "pins", "inverted"),
    [
        ("FDCE", {"CLR": ["0"]}, None),  # its clear tied off: classify's `register`
        ("FDPE", {"PRE": ["0"]}, None),
        ("FDRE", None, "1"),  # an inverted clock pin: the falling edge, classify's `derived`
    ],
    ids=["FDCE tied clear", "FDPE tied set", "FDRE inverted"],
)
def test_a_root_classify_signs_off_is_in_the_project_family(root_type, pins, inverted) -> None:
    netlist = _with_derived_clock(PROJECT_BIT, root_type=root_type, root_pins=pins)
    if inverted is not None:
        netlist["modules"]["crossing_fixture"]["cells"]["root"]["parameters"]["IS_C_INVERTED"] = (
            inverted
        )
    found = demo_netlist.netlist_crossings(netlist, "crossing_fixture")
    assert demo_netlist.check_netlist_crossings(found, LOG) == {
        "project->sys": 1,
        "sys->project": 5,
    }


def test_an_fdre_1_root_is_refused_at_the_netlist() -> None:
    """FDRE_1 is no flip-flop type of the netlist walk (`input_gate.FLIP_FLOPS`; Yosys gives
    a falling-edge flip-flop as an FDRE with IS_C_INVERTED), so its clock is no domain."""
    netlist = _with_derived_clock(PROJECT_BIT, root_type="FDRE_1")
    found = demo_netlist.netlist_crossings(netlist, "crossing_fixture")
    with pytest.raises(TimingError, match=r"comes from FDRE_1\.Q \(root\), which is no known"):
        demo_netlist.check_netlist_crossings(found, LOG)


def test_the_netlist_gives_classify_the_toolchain_scripts_facts() -> None:
    """The inverted FDRE root's facts are what the scripts print, so classify's answer for
    them (`derived`, signed off) is the netlist's."""
    facts = pc.parse_roots(
        "tt-harness clock root: root/Q\n"
        "tt-harness clock contributor: root/Q FDRE project falling direct no-async\n"
    )
    assert pc.classify(facts, "project")["root/Q"].kind == pc.DERIVED


def test_a_clock_pin_of_unknown_inversion_is_refused_at_the_netlist() -> None:
    netlist = _with_derived_clock(PROJECT_BIT)
    netlist["modules"]["crossing_fixture"]["cells"]["root"]["parameters"]["IS_C_INVERTED"] = "x"
    found = demo_netlist.netlist_crossings(netlist, "crossing_fixture")
    with pytest.raises(TimingError, match=r"FDRE\.Q \(root\) with an unreadable IS_C_INVERTED"):
        demo_netlist.check_netlist_crossings(found, LOG)


DVD_PERIOD_NS = 1e9 / float(DVD_ACHIEVED)


def _nextpnr_with_root(
    contributor: str = "FDRE project rising direct no-async",
    users: str = "rising 12 falling 0",
    delay_ns: float = 30.0,
    project_falling: int = 0,
) -> str:
    """The dvd nextpnr log plus dottee's clock (`vsync`), as the pre-pack script reports it
    (`tests/test_demo_scripts.py`), timed by nextpnr, with a path `project_clk -> vsync`."""
    mhz = 25.174825174825173 * (2 if users.endswith("half-cycle") else 1)
    head = (
        f"tt-harness project clock users: net 'project_clk' rising 900 falling {project_falling}\n"
        "tt-harness clock root: vsync\n"
        f"tt-harness clock contributor: vsync {contributor}\n"
        f"tt-harness clock: domain project_clk0 net 'vsync' {mhz} MHz "
        f"(root driven by FDRE {users})\n"
    )
    tail = (
        f"Info: Max frequency for clock            'vsync': 300.00 MHz (PASS at {mhz:.2f} MHz)\n"
        f"Info: Max delay posedge project_clk  -> posedge vsync         : {delay_ns:.2f} ns\n"
    )
    return head + _text("nextpnr.log") + tail


def test_nextpnr_times_a_derived_clock_in_the_project_family() -> None:
    timing = demo_build.parse_nextpnr(_nextpnr_with_root(), DVD_ACHIEVED, LOG)
    root = timing["project_clk0"]
    assert (root.kind, root.root_kind, root.root_gate_of, root.half_cycle) == (
        "project",
        "register",
        1,
        False,
    )
    # project -> the root: one project period (a register root, no falling-edge user), not
    # the crossing budget; it is not a crossing.
    pair = timing["project->project_clk0"]
    assert pair.kind == "project" and pair.requirement_ns == pytest.approx(DVD_PERIOD_NS)
    # With a falling-edge user on either clock, half a period: 30 ns no longer fits.
    for kwargs in ({"users": "rising 6 falling 6 half-cycle"}, {"project_falling": 1}):
        with pytest.raises(TimingError, match=r"timing not met: project->project_clk0"):
            demo_build.parse_nextpnr(_nextpnr_with_root(**kwargs), DVD_ACHIEVED, LOG)
    assert demo_build.parse_nextpnr(
        _nextpnr_with_root(users="rising 6 falling 6 half-cycle", delay_ns=15.0), DVD_ACHIEVED, LOG
    )["project_clk0"].half_cycle


@pytest.mark.parametrize(
    "contributor",
    [
        "FDRE sys rising direct no-async",
        "FDCE project rising direct async",
        "port none rising direct no-async",
    ],
    ids=["sys flip-flop", "asynchronous clear", "top-level input"],
)
def test_nextpnr_refuses_a_root_not_made_from_the_project_clock(contributor: str) -> None:
    with pytest.raises(
        TimingError, match="unconstrained: project_clk0, the clock vsync the project"
    ):
        demo_build.parse_nextpnr(_nextpnr_with_root(contributor), DVD_ACHIEVED, LOG)


def test_nextpnr_refuses_a_root_without_facts() -> None:
    text = "\n".join(
        ln
        for ln in _nextpnr_with_root().splitlines()
        if not ln.startswith("tt-harness clock contributor")
        and not ln.startswith("tt-harness clock root")
    )
    with pytest.raises(TimingError, match="not the ones the facts describe"):
        demo_build.parse_nextpnr(text, DVD_ACHIEVED, LOG)


# dottee's root as Vivado's dottee build reports it: Vivado puts `vsync` (also `uo_out[3]`)
# on a BUFG, whose output is the root.
ROOT_PIN = "atspeed_uo_out_BUFG[3]_inst/O"


def _vivado_with_root(
    contributor: str = "FDRE project rising direct no-async",
    period: str = "79.444",
    kind: str = "register",
    extra: str = "",
) -> str:
    """The dvd Vivado facts plus dottee's clock as the roots script and
    `project_clocks.vivado_constraints` report it in Vivado's dottee build (Tcl prints
    `$tt_root(0)` substituted: the root pin), and Vivado's figures for it."""
    head = (
        f"tt-harness clock root: {ROOT_PIN}\n"
        f"tt-harness clock contributor: {ROOT_PIN} {contributor}\n"
        f"tt-harness project clock: project_clk0 on {ROOT_PIN} kind {kind}\n"
        f"tt-harness clock: project_clk0 period {period} generated 1\n"
        "tt-harness slack: project_clk0 setup 70.100\n"
        "tt-harness slack: project_clk0 hold 0.210\n"
        "tt-harness cross: project -> project_clk0 start project/rst_reg role none "
        "end project/frame_counter_reg[0] role none slack 36.500 requirement 39.722\n"
        "tt-harness cross: project_clk0 -> project start project/frame_counter_reg[3] role none "
        "end project/rgb_reg[1] role none slack 35.100 requirement 39.722\n"
    )
    facts = _text("vivado-facts.log") + "\n" + _text("vivado-check-timing.rpt")
    end = "tt-harness cross: end"
    return head + facts.replace(end, f"{extra}{end}")


def test_vivado_times_a_derived_clock_in_the_project_family() -> None:
    timing, counts = demo_build.parse_vivado(_vivado_with_root(), DVD_ACHIEVED, LOG)
    root = timing["project_clk0"]
    assert (root.kind, root.root_kind, root.root_gate_of, root.met) == (
        "project",
        "register",
        1,
        True,
    )
    for key in ("project->project_clk0", "project_clk0->project"):
        assert timing[key].kind == "project" and timing[key].met
    # Not crossings: the crossing counts are the dvd build's own.
    _plain, plain_counts = demo_build.parse_vivado(
        _text("vivado-facts.log") + "\n" + _text("vivado-check-timing.rpt"), DVD_ACHIEVED, LOG
    )
    assert counts == plain_counts
    # A register root is -edges {1 3 5} of the project clock: twice its period, no other.
    with pytest.raises(ProjectClockError, match="clock project_clk0 has period 39.722 ns"):
        demo_build.parse_vivado(_vivado_with_root(period="39.722"), DVD_ACHIEVED, LOG)
    # A failing family path fails the build.
    failing = _vivado_with_root().replace("slack 36.500", "slack -0.100")
    with pytest.raises(TimingError, match=r"timing not met: project->project_clk0"):
        demo_build.parse_vivado(failing, DVD_ACHIEVED, LOG)


def test_vivado_still_refuses_an_unmarked_path_from_a_derived_clock_to_sys() -> None:
    unmarked = (
        "tt-harness cross: project_clk0 -> sys start project/frame_counter_reg[0] role none "
        "end cpu_reg role none slack 15.000 requirement 20.000\n"
    )
    with pytest.raises(CrossingError, match="project_clk0 -> sys: project/frame_counter_reg"):
        demo_build.parse_vivado(_vivado_with_root(extra=unmarked), DVD_ACHIEVED, LOG)
    from_clock_pin = (
        "tt-harness cross unmarked: project_clk0 -> sys start project/frame_counter_reg[0] "
        "end cpu_reg\n"
    )
    with pytest.raises(CrossingError, match="starts at project/frame_counter_reg"):
        demo_build.parse_vivado(_vivado_with_root(extra=from_clock_pin), DVD_ACHIEVED, LOG)


@pytest.mark.parametrize(
    "contributor",
    [
        "FDRE sys rising direct no-async",
        "FDCE project rising direct async",
        "port none rising direct no-async",
    ],
    ids=["sys flip-flop", "asynchronous clear", "top-level input"],
)
def test_vivado_refuses_a_root_not_made_from_the_project_clock(contributor: str) -> None:
    text = _vivado_with_root(contributor, period="39.722", kind="unclassified")
    with pytest.raises(
        TimingError, match=re.escape(f"unconstrained: project_clk0, the clock {ROOT_PIN}")
    ):
        demo_build.parse_vivado(text, DVD_ACHIEVED, LOG)


def test_vivado_refuses_a_root_clock_of_another_kind_than_its_facts() -> None:
    with pytest.raises(TimingError, match="project_clk0 was written as derived, but its facts"):
        demo_build.parse_vivado(_vivado_with_root(kind="derived"), DVD_ACHIEVED, LOG)
    # A clock on a root the facts do not describe.
    other = _vivado_with_root().replace(f"project_clk0 on {ROOT_PIN}", "project_clk0 on other/O")
    with pytest.raises(TimingError, match="not the ones the facts describe"):
        demo_build.parse_vivado(other, DVD_ACHIEVED, LOG)


def test_unconstrained_domain_fails() -> None:
    # openXC7: a clock net the pre-pack script did not constrain is timed at a default.
    log = _text("nextpnr.log")
    timing = demo_build.parse_nextpnr(log, DVD_ACHIEVED, LOG)
    assert {"osc", "sys", "project"} <= set(timing)
    clock_lines = [ln for ln in log.splitlines() if ln.startswith("tt-harness clock: domain sys")]
    assert clock_lines
    without_sys = "\n".join(ln for ln in log.splitlines() if ln not in clock_lines)
    with pytest.raises(TimingError, match="unconstrained"):
        demo_build.parse_nextpnr(without_sys, DVD_ACHIEVED, LOG)
    # A domain's clock constrained at the wrong frequency (not the project clock).
    sys_mhz = re.escape("50.0 MHz")
    wrong = re.sub(rf"(tt-harness clock: domain sys .*?){sys_mhz}", r"\g<1>40.0 MHz", log)
    assert wrong != log
    with pytest.raises(TimingError, match="constrained at 40.0 MHz"):
        demo_build.parse_nextpnr(wrong, DVD_ACHIEVED, LOG)
    # Every domain constrained, but one clock net the pre-pack script did not constrain:
    # nextpnr times it at its default (12 MHz, docs/toolchains.md).
    free = [ln for ln in log.splitlines() if "net 'project_free_clk'" in ln]
    assert len(free) == 1
    default = "\n".join(ln for ln in log.splitlines() if ln not in free)
    default = re.sub(r"('project_free_clk': [\d.]+ MHz \(PASS at )[\d.]+", r"\g<1>12.00", default)
    with pytest.raises(
        TimingError, match="'project_free_clk' was timed at nextpnr's default 12.00"
    ):
        demo_build.parse_nextpnr(default, DVD_ACHIEVED, LOG)
    # No post-route report at all.
    with pytest.raises(TimingError, match="post-route"):
        demo_build.parse_nextpnr(log.replace("Info: Routing complete.", ""), DVD_ACHIEVED, LOG)

    # Vivado: a check_timing item, a missing clock, a crossing not at the budget.
    facts = _text("vivado-facts.log") + "\n" + _text("vivado-check-timing.rpt")
    timing, _ = demo_build.parse_vivado(facts, DVD_ACHIEVED, LOG)
    assert {"sys", "project", "sys->osc", "sys->project", "project->sys"} <= set(timing)
    with pytest.raises(TimingError, match="unconstrained: Vivado check_timing"):
        demo_build.parse_vivado(
            re.sub(r"checking no_clock \(0\)", "checking no_clock (3)", facts),
            DVD_ACHIEVED,
            LOG,
        )
    no_project = "\n".join(
        ln for ln in facts.splitlines() if not ln.startswith("tt-harness clock: project ")
    )
    with pytest.raises(TimingError, match=r"no clock \['project'\]"):
        demo_build.parse_vivado(no_project, DVD_ACHIEVED, LOG)
    relaxed = re.sub(
        r"(tt-harness cross: project -> sys .* requirement )[\d.]+", r"\g<1>40.000", facts, count=1
    )
    assert relaxed != facts
    with pytest.raises(TimingError, match="not the budget"):
        demo_build.parse_vivado(relaxed, DVD_ACHIEVED, LOG)


def test_clock_off_by_more_than_0_1_percent_fails(tmp_path: Path) -> None:
    demo_build.check_clock(25_175_000, DVD_ACHIEVED, LOG)  # 0.0007% off
    demo_build.check_clock(1_000_000, Fraction(1_001_000), LOG)  # exactly 0.1%: allowed
    with pytest.raises(ProjectClockError, match="0.100%"):
        demo_build.check_clock(1_000_000, Fraction(1_001_001), LOG)
    # clock_hz 0 is a stopped clock: the SoC must make none (the 0.1% check does not apply).
    demo_build.check_clock(0, Fraction(0), LOG)
    with pytest.raises(ProjectClockError, match="stopped clock, but the SoC makes"):
        demo_build.check_clock(0, Fraction(1), LOG)
    # The solver refuses rather than substituting a nearby setting.
    with pytest.raises(clocking.ClockError):
        clocking.solve(100_000_000, 1_000_000)
    # openXC7: the project clock constrained at another frequency than the setting's.
    log = _text("nextpnr.log")
    project_mhz = f"{float(DVD_ACHIEVED / 10**6)!r} MHz"
    assert project_mhz in log
    with pytest.raises(ProjectClockError, match="constrained at 25.2 MHz"):
        demo_build.parse_nextpnr(log.replace(project_mhz, "25.2 MHz"), DVD_ACHIEVED, LOG)
    # Vivado: the routed MMCM's dividers read back, and the project clock's period.
    facts = _text("vivado-facts.log")
    with pytest.raises(ProjectClockError, match="not the setting's"):
        _vivado_verify(
            _vivado_out(tmp_path / "mult"),
            facts.replace("CLKFBOUT_MULT_F 9.000", "CLKFBOUT_MULT_F 9.125"),
        )
    period = re.search(r"tt-harness clock: project period ([\d.]+)", facts).group(1)
    with pytest.raises(ProjectClockError, match="period 40.0 ns"):
        demo_build.parse_vivado(
            facts.replace(f"project period {period}", "project period 40.000")
            + _text("vivado-check-timing.rpt"),
            DVD_ACHIEVED,
            LOG,
        )


def _fake_decode(fasm: Path):
    def decode(bit: Path, part: str, out: Path, log: Path) -> Path:
        assert bit.is_file()
        shutil.copyfile(fasm, out)
        return out

    return decode


def test_the_feedback_gate_deletes_a_bitstream_it_refuses(tmp_path: Path, monkeypatch) -> None:
    # Feedback: the bitstream is decoded and the MMCM's CLKFBIN checked; a bad one is
    # deleted and no arty_demo.bit is left.
    log = tmp_path / "build.log"
    log.write_text("")
    bad_out = tmp_path / "bad"
    bad_out.mkdir()
    unchecked = bad_out / "arty_demo.unchecked.bit"
    unchecked.write_bytes(b"bits")
    monkeypatch.setattr(
        cb, "decode_bitstream", _fake_decode(FEEDBACK / "arty-openxc7-internal-bad.fasm")
    )
    with pytest.raises(BuildError, match="feedback"):
        demo_build.release_bitstream(unchecked, bad_out, log, DVD_OPENXC7)
    assert not unchecked.exists() and not (bad_out / "arty_demo.bit").exists()

    good_out = tmp_path / "good"
    good_out.mkdir()
    unchecked = good_out / "arty_demo.unchecked.bit"
    unchecked.write_bytes(b"bits")
    monkeypatch.setattr(
        cb, "decode_bitstream", _fake_decode(FEEDBACK / "arty-openxc7-zhold-good.fasm")
    )
    bitstream, source = demo_build.release_bitstream(unchecked, good_out, log, DVD_OPENXC7)
    assert bitstream == good_out / "arty_demo.bit" and bitstream.is_file()
    assert "CLKFBOUT" in source


def test_the_openxc7_bitstream_has_the_settings_dividers(tmp_path: Path) -> None:
    # The dividers are decoded from the bitstream (clock_build.mmcm_values) and must be what
    # nextpnr-xilinx writes for the setting; the real dvd build's decoded MMCM passes.
    log = tmp_path / "build.log"
    dvd = _text("openxc7-dvd-mmcm.fasm")
    assert demo_build.gate_bitstream_clock(dvd, DVD_OPENXC7, log).endswith("CLKFBOUT2IN")
    assert "MMCM dividers in the bitstream: the setting's" in log.read_text()
    # Another setting (the logo's 31.5 MHz) is refused, naming the fields.
    logo = demo_build.BitstreamClock(clocking.solve(100_000_000, 31_500_000), True)
    with pytest.raises(ProjectClockError, match="CLKOUT0_CLKOUT1_HIGH_TIME is 16, not 12"):
        demo_build.gate_bitstream_clock(dvd, logo, log)
    # One divider bit changed in the bitstream is refused.
    frac = dvd.replace("CLKOUT0_CLKOUT2_FRAC[2:0] = 3'b110", "CLKOUT0_CLKOUT2_FRAC[2:0] = 3'b111")
    assert frac != dvd
    with pytest.raises(ProjectClockError, match="CLKOUT0_CLKOUT2_FRAC is 7, not 6"):
        demo_build.gate_bitstream_clock(frac, DVD_OPENXC7, log)
    # Vivado encodes the same setting differently (an odd-integer fractional divider), which
    # is why its bitstream is not held to nextpnr's encoding: its read-back is checked.
    vivado = (FEEDBACK / "arty-vivado-internal-good.fasm").read_text()
    with pytest.raises(ProjectClockError, match="CLKOUT0_CLKOUT1_HIGH_TIME is 17, not 16"):
        demo_build.gate_bitstream_clock(vivado, DVD_OPENXC7, log)
    dvd_vivado = demo_build.BitstreamClock(DVD_OPENXC7.setting, nextpnr_dividers=False)
    assert demo_build.gate_bitstream_clock(vivado, dvd_vivado, log).endswith("CLKFBOUT2IN")


def test_the_dividers_are_nextpnr_xilinx_s_encoding() -> None:
    # mmcm_fasm.nextpnr_dividers against nextpnr-xilinx's own output for settings with every
    # kind of counter: whole, fractional with odd and even integer parts, a fractional
    # multiplier, DIVCLK 1 (NO_COUNT) and DIVCLK 4 and 8.
    cases = json.loads(_text("nextpnr-mmcm-dividers.json"))
    assert len(cases) >= 10
    for case in cases:
        got = mmcm_fasm.nextpnr_dividers(case["divclk"], case["mult"], case["div"])
        assert {k: v for k, v in got.items() if v} == case["fields"], case["name"]


def test_the_input_gate_reads_both_flows_reports(tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    # Inputs (Vivado): the routed design's drivers of the project's inputs. The saved
    # report passes; the same with one input driven by a LUT, or by a flop on sys, fails.
    found = _vivado_verify(_vivado_out(tmp_path / "inputs-good"))
    assert dict(found.input_drivers)["rst_n"].startswith("FD")
    report = _text("vivado-project-inputs.rpt")
    line = next(ln for ln in report.splitlines() if " ui_in net " in ln)
    lut = re.sub(r"driver \S+ cell (\S+)", r"driver LUT3 cell \1", line)
    lut = re.sub(r" clock \S+", "", lut)
    with pytest.raises(InputDriverError, match="LUT3"):
        _vivado_verify(
            _vivado_out(
                tmp_path / "inputs-lut", **{"project-inputs.rpt": report.replace(line, lut)}
            )
        )
    sys_clk = re.sub(r" clock \S+", " clock sys_clk", line)
    with pytest.raises(InputDriverError, match="sys_clk"):
        _vivado_verify(
            _vivado_out(
                tmp_path / "inputs-sys", **{"project-inputs.rpt": report.replace(line, sys_clk)}
            )
        )

    # Inputs (openXC7): the gate on Yosys's netlist, with the clock walked to the MMCM.
    top_v = _text("dvd-top-instance.v")
    netlist = json.loads(_text("yosys-project-inputs.json"))
    from tt_harness import input_gate

    nets = input_gate.input_nets(top_v, "project")
    drivers = input_gate.yosys_drivers(netlist, demo_build.arty_demo.TOP, nets)
    clocks = input_gate.yosys_driver_clocks(
        netlist, demo_build.arty_demo.TOP, nets, clock_sources=(("MMCME2_ADV", "CLKOUT0"),)
    )
    expected = "project_clk"
    summary = demo_build.gate_inputs(
        top_v, drivers, clocks, expected, ("BUFGCE",), ("MMCME2_ADV", "CLKOUT0"), log, "openXC7"
    )
    assert {p for p, _ in summary} == {"ui_in", "uio_in", "ena", "rst_n"}
    with pytest.raises(InputDriverError, match="project input"):
        demo_build.gate_inputs(
            top_v,
            drivers,
            clocks,
            "slot_clock_clk0",
            ("BUFGCE",),
            ("MMCME2_ADV", "CLKOUT0"),
            log,
            "openXC7",
        )


# Resources --------------------------------------------------------------------------------


def test_resources_are_read_from_both_tools() -> None:
    vivado = demo_build.vivado_resources(_text("vivado-utilization.rpt"))
    assert {"LUT", "FF", "RAMB36", "RAMB18", "BRAM_TILE"} <= set(vivado)
    yosys = demo_build.yosys_resources(_text("yosys-utilization.txt"))
    assert yosys["RAMB36"] > 0 and yosys["LUT"] > 0 and yosys["FF"] > 0


def test_more_than_the_part_has_fails_in_both_flows_even_when_placed() -> None:
    # One table of the XC7A35T's limits (Vivado's "Available" for xc7a35ticsg324-1L).
    assert demo_build.arty_demo.PART_LIMITS == {"LUT": 20_800, "FF": 41_600, "BLOCK_RAM_TILES": 50}
    ok = {"LUT": 20_800, "FF": 41_600, "RAMB36": 34, "RAMB18": 32}  # exactly at every limit
    assert demo_build.check_part(ok, "test", LOG) == 50
    for key, over in (("LUT", 20_801), ("FF", 41_601), ("RAMB18", 33)):
        with pytest.raises(
            BuildError, match=f"over the XC7A35T: .*{key if key != 'RAMB18' else 'block RAM tiles'}"
        ):
            demo_build.check_part({**ok, key: over}, "test", LOG)
    with pytest.raises(BuildError, match="test: no FF, RAMB36, RAMB18 figure"):
        demo_build.check_part({"LUT": 1}, "test", LOG)
    # The pre-cut design, which nextpnr-xilinx placed and routed (its chip database has the
    # die's 75 RAMB36): 34 RAMB36 and 37 RAMB18 are 52.5 tiles, refused.
    over = _text("nextpnr-over-35t.log")
    assert "Info: Routing complete." in over
    placed = demo_build.nextpnr_part_use(demo_build.nextpnr_resources(over))
    assert placed == {"FF": 3685, "RAMB36": 34, "RAMB18": 37}
    with pytest.raises(BuildError, match=r"52.5 block RAM tiles"):
        demo_build.check_part(placed, "nextpnr-xilinx (placed)", LOG, demo_build.NEXTPNR_PART_KEYS)
    # Yosys's figure counts each LUTRAM and SRL cell's LUT sites.
    stat = demo_build.yosys_resources(_text("yosys-utilization.txt"))
    assert stat["LUT_SITES"] >= stat["LUT"] + stat["LUTRAM"]


def _part_use(source: str, text: str) -> dict:
    if source == "vivado":
        return demo_build.vivado_part_use(demo_build.vivado_resources(text))
    if source == "yosys":
        return demo_build.yosys_part_use(demo_build.yosys_resources(text))
    return demo_build.nextpnr_part_use(demo_build.nextpnr_resources(text))


PART_SOURCES = {
    # source: (saved report, the keys it must give, a line of each key's figure)
    "vivado": (
        "vivado-utilization.rpt",
        demo_build.PART_KEYS,
        {
            "LUT": "| Slice LUTs ",
            "FF": "| Slice Registers ",
            "RAMB36": "|   RAMB36/FIFO*",
            "RAMB18": "|   RAMB18 ",
        },
    ),
    "yosys": (
        "yosys-utilization.txt",
        demo_build.PART_KEYS,
        {"LUT": "   LUT6", "FF": "   FDRE", "RAMB36": "   RAMB36E1", "RAMB18": "   RAMB18E1"},
    ),
    "nextpnr": (
        "nextpnr.log",
        demo_build.NEXTPNR_PART_KEYS,
        {"FF": " SLICE_FFX:", "RAMB36": " RAMB36E1:", "RAMB18": " RAMB18E1:"},
    ),
}


@pytest.mark.parametrize("source", PART_SOURCES)
def test_the_part_gate_refuses_a_report_without_its_figures(source: str) -> None:
    name, keys, lines = PART_SOURCES[source]
    text = _text(name)
    keyset = {"nextpnr": demo_build.NEXTPNR_PART_KEYS}.get(source, demo_build.PART_KEYS)
    assert keys == keyset and set(lines) == set(keys)
    # The saved report gives every figure.
    demo_build.check_part(_part_use(source, text), source, LOG, keys)
    # No utilisation block at all.
    with pytest.raises(BuildError, match=f"{source}: no {', '.join(keys)} figure"):
        demo_build.check_part(_part_use(source, "nothing here\n"), source, LOG, keys)
    # One figure's line missing: that key is named (Yosys: the cell table no longer adds up
    # to its total, so it gives no figure at all, rather than a 0).
    for key, marker in lines.items():
        cut = "\n".join(ln for ln in text.splitlines() if marker not in ln)
        assert cut != text, (source, key)
        missing = ", ".join(keys) if source == "yosys" else key
        with pytest.raises(BuildError, match=f"{source}: no {missing} figure"):
            demo_build.check_part(_part_use(source, cut), source, LOG, keys)


def test_the_nextpnr_utilisation_block_is_read_to_its_end() -> None:
    # Every bel, those in use 0 included, however long the block: the saved block's lines
    # padded so that its last bels lie past 4000 characters (the old window).
    text = _text("nextpnr.log")
    found = demo_build.nextpnr_resources(text)
    assert found["pnr:RAMB36E1"] == 26 and found["pnr:RAMB18E1"] == 37
    assert found["pnr:DSP48E1"] == 0
    padded = text.replace("Info: \t", "Info: \t" + " " * 100)
    block = padded[padded.rfind("Info: Device utilisation:") :]
    bels = [ln for ln in block.splitlines() if re.match(r"^Info:\s+\w+:\s+\d+/", ln)]
    assert block.index(bels[-1]) > 4000
    assert demo_build.nextpnr_resources(padded) == found
    assert len(found) == len(bels)


# The real builds ----------------------------------------------------------------------------

BUILDS = [(DVD, 25_175_000), (LOGO, 31_500_000)]


def _real_build(tmp_path: Path, project_id: str, toolchain: str) -> demo_build.DemoBuildResult:
    try:
        sources = pool.load_sources(project_id)
    except FileNotFoundError as e:
        pytest.skip(f"{project_id} is not fetched: {e}")
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    return demo_build.build(
        project_id,
        DEMOS[project_id],
        "arty",
        toolchain,
        tmp_path / toolchain,
        atspeed_clocks=ref.clocks,
        sources=sources,
    )


def _check(result: demo_build.DemoBuildResult, clock_hz: int) -> None:
    assert result.bitstream.is_file()
    assert result.clock_hz == clock_hz
    assert abs(result.achieved_clock_hz - clock_hz) <= Fraction(clock_hz, 1000)
    assert {"sys", "project", "sys->project", "project->sys"} <= set(result.timing)
    assert all(d.met for d in result.timing.values())
    assert "CLKFBOUT" in result.feedback_source
    assert {p for p, _ in result.input_drivers} == {"ui_in", "uio_in", "ena", "rst_n"}
    assert result.resources["RAMB36"] + result.resources["RAMB18"] / 2 <= 50
    record = json.loads(demo_build.record_path(result.bitstream.parent).read_text())
    assert record["bitstream_sha256"]


@pytest.mark.toolchain
@pytest.mark.parametrize(("project_id", "clock_hz"), BUILDS)
def test_openxc7_demo_build(tmp_path: Path, project_id: str, clock_hz: int) -> None:
    result = _real_build(tmp_path, project_id, "openxc7")
    _check(result, clock_hz)
    assert demo_build.LIMIT_NO_HOLD in result.limitations


@pytest.mark.vivado
@pytest.mark.parametrize(("project_id", "clock_hz"), BUILDS)
def test_vivado_demo_build(tmp_path: Path, project_id: str, clock_hz: int) -> None:
    if demo_build.tools.vivado_settings() is None:
        pytest.skip(f"Vivado is not installed at {demo_build.tools.VIVADO_SETTINGS}")
    result = _real_build(tmp_path, project_id, "vivado")
    _check(result, clock_hz)
    assert result.timing["project"].hold_slack_ns is not None
