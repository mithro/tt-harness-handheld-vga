# SPDX-License-Identifier: Apache-2.0
"""Project-clock roots (`tt_harness.project_clocks`): classification and Vivado constraints.

The facts are the `tt-harness clock root:` / `tt-harness clock contributor:` lines both
flows print. PROBE is what Vivado 2025.2 printed for tests/data/projects/clocks, and FALLCLK
for tests/data/projects/fallclk, on 2026-11-24.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tt_harness import project_clocks as pc

PROBE = """\
tt-harness clock root: project/div_reg/Q
tt-harness clock contributor: project/div_reg/Q FDRE pclk rising direct no-async
tt-harness clock root: project/capg[1]_i_1/O
tt-harness clock contributor: project/capg[1]_i_1/O FDRE pclk rising direct no-async
tt-harness clock contributor: project/capg[1]_i_1/O FDRE pclk rising direct no-async
tt-harness clock root: project/div2_reg/Q
tt-harness clock contributor: project/div2_reg/Q FDRE root:project/div_reg/Q rising direct no-async
tt-harness clock root: project/r2_reg/Q
tt-harness clock contributor: project/r2_reg/Q FDRE pclk rising direct no-async
"""

FALLCLK = """\
tt-harness clock root: project/lq_reg/Q
tt-harness clock contributor: project/lq_reg/Q LDCE pclk falling direct no-async
tt-harness clock root: project/nq_reg/Q
tt-harness clock contributor: project/nq_reg/Q FDRE pclk falling direct no-async
"""


def _classify(text: str) -> dict[str, pc.Classified]:
    return pc.classify(pc.parse_roots(text), "pclk")


def _one(*contributors: str) -> pc.Classified:
    text = "tt-harness clock root: r\n" + "".join(
        f"tt-harness clock contributor: r {c}\n" for c in contributors
    )
    return _classify(text)["r"]


def test_parse_roots_keeps_order_and_contributors() -> None:
    roots = pc.parse_roots("noise\n" + PROBE + "more noise\n")
    assert list(roots) == [
        "project/div_reg/Q",
        "project/capg[1]_i_1/O",
        "project/div2_reg/Q",
        "project/r2_reg/Q",
    ]
    assert roots["project/div2_reg/Q"] == (
        pc.Contributor("FDRE", "root:project/div_reg/Q", False, True, False),
    )
    assert len(roots["project/capg[1]_i_1/O"]) == 2


def test_parse_roots_refuses_a_contributor_of_an_unknown_root() -> None:
    with pytest.raises(ValueError, match="unknown root"):
        pc.parse_roots("tt-harness clock contributor: ghost FDRE pclk rising direct no-async\n")


def test_parse_roots_refuses_a_malformed_line() -> None:
    with pytest.raises(ValueError, match="cannot read"):
        pc.parse_roots("tt-harness clock root: r\ntt-harness clock contributor: r FDRE pclk\n")


def test_probe_roots_are_all_register_class() -> None:
    classes = _classify(PROBE)
    assert {name: c.kind for name, c in classes.items()} == {
        "project/div_reg/Q": "register",
        "project/capg[1]_i_1/O": "register",  # a gate of two rising-edge pclk flip-flops
        "project/div2_reg/Q": "register",  # a ripple stage on a register-class clock
        "project/r2_reg/Q": "register",
    }
    assert all(c.signed_off and c.from_pclk for c in classes.values())
    assert classes["project/capg[1]_i_1/O"].gate_of == 2
    assert classes["project/capg[1]_i_1/O"].reason == (
        "a gate of 2 flip-flops clocked on pclk rising edges drives it"
    )
    assert classes["project/div_reg/Q"].gate_of == 1
    assert classes["project/div2_reg/Q"].reason == (
        "a flip-flop clocked on pclk rising edges drives it"
    )


def test_fallclk_roots() -> None:
    classes = _classify(FALLCLK)
    nq, lq = classes["project/nq_reg/Q"], classes["project/lq_reg/Q"]
    assert nq.kind == "derived" and nq.signed_off
    assert "falling edge of pclk" in nq.reason
    assert lq.kind == "unclassified" and not lq.signed_off
    assert "LDCE" in lq.reason


@pytest.mark.parametrize(
    "contributors, kind",
    [
        (["FDRE pclk rising direct no-async"], "register"),
        (["FDSE pclk rising direct no-async", "FDRE pclk rising direct no-async"], "register"),
        (["FDCE pclk rising direct no-async"], "register"),  # async pin tied off
        (["FDRE_1 pclk falling direct no-async"], "derived"),
        (["FDRE pclk falling direct no-async"], "derived"),
        (["FDRE pclk rising direct no-async", "FDRE pclk falling direct no-async"], "derived"),
        # pclk reaches the flip-flop through logic, or is itself an input of the gate: the
        # gate's other inputs are not examined, so its edges cannot be placed.
        (["FDRE pclk rising through-logic no-async"], "unclassified"),
        (["FDRE pclk falling through-logic no-async"], "unclassified"),
        (["clock pclk rising through-logic no-async"], "unclassified"),
        (["LDCE pclk rising direct no-async"], "unclassified"),
        (["FDCE pclk rising direct async"], "unclassified"),
        (["FDRE sys rising direct no-async"], "unclassified"),
        (["FDRE none rising direct no-async"], "unclassified"),
        (["port none rising direct no-async"], "unclassified"),
        (["RAMB18E1 pclk rising direct no-async"], "unclassified"),
        (["FDRE pclk rising direct no-async", "FDRE sys rising direct no-async"], "unclassified"),
        ([], "unclassified"),
    ],
)
def test_classify_one_root(contributors: list[str], kind: str) -> None:
    c = _one(*contributors)
    assert c.kind == kind
    assert c.signed_off == (kind != "unclassified")


def test_classify_ripple_stages() -> None:
    text = (
        "tt-harness clock root: a\n"
        "tt-harness clock contributor: a FDRE pclk rising direct no-async\n"
        "tt-harness clock root: b\n"  # rising edge of a: still only pclk rising edges
        "tt-harness clock contributor: b FDRE root:a rising direct no-async\n"
        "tt-harness clock root: c\n"  # falling edge of a register-class clock: derived
        "tt-harness clock contributor: c FDRE root:a falling direct no-async\n"
        "tt-harness clock root: d\n"  # on a derived clock
        "tt-harness clock contributor: d FDRE root:c rising direct no-async\n"
        "tt-harness clock root: e\n"  # third stage
        "tt-harness clock contributor: e FDRE root:b rising direct no-async\n"
        "tt-harness clock root: f\n"  # on a root the tool did not report
        "tt-harness clock contributor: f FDRE root:ghost rising direct no-async\n"
    )
    kinds = {name: c.kind for name, c in _classify(text).items()}
    assert kinds == {
        "a": "register",
        "b": "register",
        "c": "derived",
        "d": "derived",
        "e": "register",
        "f": "unclassified",
    }


def test_classify_a_loop_of_roots_is_unclassified() -> None:
    text = (
        "tt-harness clock root: a\n"
        "tt-harness clock contributor: a FDRE root:b rising direct no-async\n"
        "tt-harness clock root: b\n"
        "tt-harness clock contributor: b FDRE root:a rising direct no-async\n"
    )
    classes = _classify(text)
    assert {c.kind for c in classes.values()} == {"unclassified"}
    assert not any(c.from_pclk for c in classes.values())


def test_classify_order_does_not_matter() -> None:
    text = (
        "tt-harness clock root: b\n"
        "tt-harness clock contributor: b FDRE root:a rising direct no-async\n"
        "tt-harness clock root: a\n"
        "tt-harness clock contributor: a FDRE pclk rising direct no-async\n"
    )
    assert {n: c.kind for n, c in _classify(text).items()} == {"b": "register", "a": "register"}


# Vivado constraints --------------------------------------------------------------------------

BUFG = "[get_pins pclk_bufg/O]"
# A deliberate settle-2 case: `vivado_constraints` takes the pclk period as an argument,
# and these tests give it 60 ns (settle 2 on the Arty), so the delays below are 60 ns (one
# period) and 30 ns (half). Nothing here depends on the build's default settle, which
# `tests/test_build.py` covers.
SETTLE_2_PCLK_PERIOD_NS = 60.0


def _tcl(text: str) -> str:
    return pc.vivado_constraints(
        pc.parse_roots(text), "pclk_bufg/O", SETTLE_2_PCLK_PERIOD_NS, "pclk"
    )


def test_vivado_constraints_for_register_roots() -> None:
    tcl = _tcl(PROBE)
    lines = tcl.splitlines()
    # Both edges on pclk rising edges, from the pclk BUFG output; the pin objects are the
    # ones the collecting script stored, by position.
    for i in range(4):
        assert (
            f"create_generated_clock -name project_clk{i} -edges {{1 3 5}} -source {BUFG} "
            f"$tt_root({i})"
        ) in lines
    assert 'puts "tt-harness project clock: project_clk1 on $tt_root(1) kind register"' in lines
    assert "-divide_by" not in tcl
    # Two different register-made clocks: one pclk period for setup, the same pclk edge
    # for hold, on every ordered pair.
    for a in range(4):
        for b in range(4):
            pair = f"-from [get_clocks project_clk{a}] -to [get_clocks project_clk{b}]"
            assert (f"set_max_delay 60.000 {pair}" in lines) == (a != b)
            assert (f"set_min_delay 0.000 {pair}" in lines) == (a != b)
    assert "[get_clocks pclk]" not in tcl  # pclk <-> register clocks follow from the waveforms
    assert "[get_clocks sys]" not in tcl


def test_vivado_constraints_for_derived_and_unclassified_roots() -> None:
    tcl = _tcl(FALLCLK)
    lines = tcl.splitlines()
    # pclk's own waveform (either sense): an edge on each pclk edge.
    for i in range(2):
        assert (
            f"create_generated_clock -name project_clk{i} -divide_by 1 -source {BUFG} $tt_root({i})"
        ) in lines
    assert 'puts "tt-harness project clock: project_clk0 on $tt_root(0) kind unclassified"' in lines
    assert 'puts "tt-harness project clock: project_clk1 on $tt_root(1) kind derived"' in lines
    # Half a pclk period for setup and the same edge for hold, against pclk and every other
    # project clock, both ways.
    for a, b in [
        ("project_clk0", "pclk"),
        ("pclk", "project_clk0"),
        ("project_clk1", "pclk"),
        ("pclk", "project_clk1"),
        ("project_clk0", "project_clk1"),
        ("project_clk1", "project_clk0"),
    ]:
        pair = f"-from [get_clocks {a}] -to [get_clocks {b}]"
        assert f"set_max_delay 30.000 {pair}" in lines
        assert f"set_min_delay 0.000 {pair}" in lines
    assert "set_max_delay 60.000" not in tcl


def test_vivado_constraints_mixed_pairs_use_the_tighter_requirement() -> None:
    text = PROBE.split("tt-harness clock root: project/capg")[0] + FALLCLK
    lines = _tcl(text).splitlines()  # project_clk0 register, 1 unclassified, 2 derived
    for a, b in [("project_clk0", "project_clk1"), ("project_clk2", "project_clk0")]:
        pair = f"-from [get_clocks {a}] -to [get_clocks {b}]"
        assert f"set_max_delay 30.000 {pair}" in lines
        assert f"set_min_delay 0.000 {pair}" in lines
        assert f"set_max_delay 60.000 {pair}" not in lines
    # The register clock against pclk is left to the waveforms.
    assert not any("project_clk0" in ln and "[get_clocks pclk]" in ln for ln in lines)


def test_vivado_constraints_for_a_root_pclk_does_not_reach() -> None:
    lines = _tcl(
        "tt-harness clock root: r\ntt-harness clock contributor: r FDRE sys rising direct no-async\n"
    ).splitlines()
    # No path from pclk to make a generated clock on: a primary clock with pclk's waveform.
    assert (
        "create_clock -name project_clk0 -period 60.000 -waveform {0.000 30.000} $tt_root(0)"
        in (lines)
    )
    assert 'puts "tt-harness project clock: project_clk0 on $tt_root(0) kind unclassified"' in lines
    assert "set_max_delay 30.000 -from [get_clocks pclk] -to [get_clocks project_clk0]" in lines


def test_vivado_constraints_without_roots() -> None:
    tcl = _tcl("")
    assert "create_" not in tcl and "set_m" not in tcl
    assert 'puts "tt-harness: 0 project clock(s)"' in tcl.splitlines()


def test_command_line_writes_the_constraints(tmp_path: Path) -> None:
    # As Vivado's Tcl runs it: an isolated interpreter on the file itself.
    facts = tmp_path / "clock-roots.txt"
    facts.write_text(PROBE)
    out = tmp_path / "project-clocks.tcl"
    script = Path(pc.__file__)
    subprocess.run(
        [
            sys.executable,
            "-I",
            str(script),
            str(facts),
            str(out),
            "pclk_bufg/O",
            "60.0",
        ],
        check=True,
        env={},
    )
    assert out.read_text() == _tcl(PROBE)


# What is assumed for a root that is not signed off ---------------------------------------------

ASYNC = (
    "tt-harness clock root: project/adiv_reg/Q\n"
    "tt-harness clock contributor: project/adiv_reg/Q FDCE pclk rising direct async\n"
)


def test_async_flop_on_pclk_is_a_generated_clock_of_pclk() -> None:
    # The usual reset idiom, `always @(posedge clk or negedge rst_n)`, used as a clock: pclk
    # reaches the root, so it carries pclk's insertion delay; it is still not signed off.
    c = _classify(ASYNC)["project/adiv_reg/Q"]
    assert c.kind == "unclassified" and not c.signed_off
    assert c.from_pclk
    assert c.reason == "a FDCE with an asynchronous set or clear drives it"
    assert c.assumption == pc.ASSUME_ASYNC
    assert c.assumption == (
        "its edges are modelled on pclk edges, but an asynchronous set or clear can move one"
    )
    lines = _tcl(ASYNC).splitlines()
    assert (
        f"create_generated_clock -name project_clk0 -divide_by 1 -source {BUFG} $tt_root(0)"
    ) in lines
    assert not any(ln.startswith("create_clock") for ln in lines)
    for a, b in [("pclk", "project_clk0"), ("project_clk0", "pclk")]:
        pair = f"-from [get_clocks {a}] -to [get_clocks {b}]"
        assert f"set_max_delay 30.000 {pair}" in lines
        assert f"set_min_delay 0.000 {pair}" in lines


def test_ripple_stage_on_an_async_flop_clock_is_still_from_pclk() -> None:
    text = ASYNC + (
        "tt-harness clock root: r\n"
        "tt-harness clock contributor: r FDRE root:project/adiv_reg/Q rising direct no-async\n"
    )
    c = _classify(text)["r"]
    assert c.kind == "unclassified" and c.from_pclk
    assert c.assumption == pc.ASSUME_EDGES
    assert "create_clock" not in _tcl(text)


@pytest.mark.parametrize(
    "contributors, assumption, from_pclk",
    [
        (["LDCE pclk rising direct no-async"], pc.ASSUME_EDGES, True),
        (["FDRE pclk rising through-logic no-async"], pc.ASSUME_EDGES, True),
        (["clock pclk rising through-logic no-async"], pc.ASSUME_EDGES, True),
        (["FDPE pclk falling direct async"], pc.ASSUME_ASYNC, True),
        # An async flip-flop beside a latch: the wider assumption is the one stated.
        (
            ["FDCE pclk rising direct async", "LDCE pclk rising direct no-async"],
            pc.ASSUME_EDGES,
            True,
        ),
        # pclk does not reach these: a primary clock, with no insertion delay modelled.
        (["FDRE sys rising direct no-async"], pc.ASSUME_PRIMARY, False),
        (["FDCE sys rising direct async"], pc.ASSUME_PRIMARY, False),
        (["port none rising direct no-async"], pc.ASSUME_PRIMARY, False),
        ([], pc.ASSUME_PRIMARY, False),
    ],
)
def test_what_is_assumed_for_an_unclassified_root(
    contributors: list[str], assumption: str, from_pclk: bool
) -> None:
    c = _one(*contributors)
    assert c.kind == "unclassified"
    assert c.from_pclk is from_pclk
    assert c.assumption == assumption


def test_signed_off_roots_assume_nothing() -> None:
    assert all(c.assumption is None for c in _classify(PROBE).values())
    assert _one("FDRE pclk falling direct no-async").assumption is None
    assert "no modelled insertion delay relative to pclk and sys" in pc.ASSUME_PRIMARY
    assert "indicative only" in pc.ASSUME_PRIMARY


def test_through_logic_reason_names_the_gate() -> None:
    c = _one("FDRE pclk falling through-logic no-async")
    assert c.reason == (
        "a flip-flop clocked by pclk through logic, whose other inputs are not examined, drives it"
    )


# The reference clock's name (the demo build's is `project`) -------------------------------------

DOTTEE = (
    "tt-harness clock root: project/hvsync_gen/vsync_reg/Q\n"
    "tt-harness clock contributor: project/hvsync_gen/vsync_reg/Q FDRE project rising direct "
    "no-async\n"
)


def test_classify_reads_the_reference_clock_by_its_name() -> None:
    roots = pc.parse_roots(DOTTEE)
    found = pc.classify(roots, "project")["project/hvsync_gen/vsync_reg/Q"]
    assert (found.kind, found.from_pclk, found.signed_off) == ("register", True, True)
    assert found.reason == "a flip-flop clocked on project rising edges drives it"
    # Under the compare build's name the same facts name an unknown clock: not signed off.
    assert pc.classify(roots, "pclk")["project/hvsync_gen/vsync_reg/Q"].kind == "unclassified"


def test_vivado_constraints_relate_the_named_reference_clock() -> None:
    falling = DOTTEE.replace("FDRE project rising", "FDRE project falling")
    tcl = pc.vivado_constraints(pc.parse_roots(falling), "bufgce/O", 40.0, "project")
    assert "-source [get_pins bufgce/O] $tt_root(0)" in tcl
    assert "set_max_delay 20.000 -from [get_clocks project] -to [get_clocks project_clk0]" in tcl
    assert "pclk" not in tcl


def test_command_line_takes_the_reference_clock_as_a_fifth_argument(tmp_path: Path) -> None:
    facts = tmp_path / "clock-roots.txt"
    facts.write_text(DOTTEE)
    out = tmp_path / "project-clocks.tcl"
    cmd = [sys.executable, "-I", str(Path(pc.__file__)), str(facts), str(out), "b/O", "40.0"]
    subprocess.run([*cmd, "project"], check=True, env={})
    assert out.read_text() == pc.vivado_constraints(pc.parse_roots(DOTTEE), "b/O", 40.0, "project")
    extra = [*cmd, "project", "extra"]
    done = subprocess.run(extra, check=False, capture_output=True, text=True, env={})
    assert done.returncode != 0 and "too many arguments" in done.stderr


def test_the_root_scripts_name_the_given_clocks() -> None:
    tcl = pc.vivado_roots_tcl(Path("/r.txt"), "project", "bufgce/O", "sys")
    assert "set tt_facts [open {/r.txt} w]" in tcl
    assert "set tt_pclk_pin [get_pins bufgce/O]" in tcl
    assert "[lsearch -exact $clocks project] >= 0" in tcl and "set clock project\n" in tcl
    assert "pclk]" not in tcl
    py = pc.nextpnr_roots("project", "PROJECT_NET_EXPR", "sys", "SYS_NET_EXPR")
    assert "PCLK_NET = PROJECT_NET_EXPR\n" in py and "SYS_NET = SYS_NET_EXPR\n" in py
    assert '        return "project"\n' in py
    compile(py, "<nextpnr_roots>", "exec")
