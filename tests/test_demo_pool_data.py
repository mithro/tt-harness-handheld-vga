# SPDX-License-Identifier: Apache-2.0
"""The pool's `demo.json` files (`tests/data/demo/pool/`), one per design of the first test
pool, as the demo builds of `scripts/demo_pool_run.py` take them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tt_harness import pool, verdict
from tt_harness.demo.validate import Gamepad
from tt_harness.soc import core

POOL_DEMOS = Path(__file__).resolve().parent / "data" / "demo" / "pool"
GAMEPAD = "ttsky25a/tt_um_gamepad_pmod_demo"


def demo_path(project_id: str) -> Path:
    shuttle, macro = project_id.split("/")
    return POOL_DEMOS / f"{shuttle}-{macro}.json"


def reference_doc(project_id: str) -> dict:
    """The design's shared reference.json (not its dump): the clock and inputs it ran with."""
    ref_dir = verdict.default_reference_dir()
    if not ref_dir.is_dir():
        pytest.skip(f"no shared reference directory {ref_dir} (set TT_REFERENCE_DIR)")
    return json.loads(verdict.reference_path(ref_dir, project_id).read_text())


def test_there_is_one_file_per_pool_design_and_no_other() -> None:
    assert sorted(p.name for p in POOL_DEMOS.glob("*.json")) == sorted(
        demo_path(p).name for p in pool.POOL
    )


@pytest.mark.parametrize("project_id", pool.POOL)
def test_each_is_valid_with_the_clock_and_inputs_its_reference_ran_with(project_id: str) -> None:
    shuttle = project_id.split("/")[0]
    entry = core.demo_entry(demo_path(project_id).read_bytes(), shuttle)  # DemoError if not
    ref = reference_doc(project_id)
    # The design's real clock is the one its reference ran at (urish_rings declares 0 and
    # ran at 25.175 MHz).
    assert entry.clock_hz == ref["clock_hz"]
    assert entry.ui_in == ref["ui_in"] == 0  # every pool reference ran with ui_in 0
    gamepad_steps = [s for s in entry.steps if isinstance(s, Gamepad)]
    if project_id == GAMEPAD:
        # Not present (as the reference's idle pins leave the receiver) for 15 s, then A
        # held for 30 s: a scripted press the picture shows.
        assert [s.controllers for s in gamepad_steps] == [(), (("a",),)]
    else:
        assert entry.steps == ()  # no steps: the runner never resets the design


def test_the_files_are_plain_json_objects() -> None:
    for path in POOL_DEMOS.glob("*.json"):
        assert isinstance(json.loads(path.read_text()), dict)
