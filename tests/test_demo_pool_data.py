# SPDX-License-Identifier: Apache-2.0
"""The pool's `demo.json` files (`tests/data/demo/pool/`), one per design of the first test
pool, as the demo builds of `scripts/demo_pool_run.py` take them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tt_harness import pool
from tt_harness.demo.validate import Gamepad
from tt_harness.soc import core

POOL_DEMOS = Path(__file__).resolve().parent / "data" / "demo" / "pool"
GAMEPAD = "ttsky25a/tt_um_gamepad_pmod_demo"
# The design's real clock: the clock its reference ran at (docs/test-designs.md, "First test
# pool"; the reference.json files' clock_hz). urish_rings declares 0 and ran at 25.175 MHz.
CLOCK_HZ = {
    "tt07/tt_um_tinytapeout_dvd_screensaver": 25_175_000,
    "tt08/tt_um_tinytapeout_logo_screensaver": 25_175_000,
    "ttihp26a/tt_um_urish_rings": 25_175_000,
    "ttihp0p3/tt_um_algofoogle_fun_vga_clock": 25_000_000,
    "ttihp25a/tt_um_algofoogle_vga": 25_000_000,
    "ttsky26a/tt_um_algofoogle_dottee": 25_175_000,
    GAMEPAD: 25_175_000,
    "ttihp25a/tt_um_2048_vga_game": 25_175_000,
}


def demo_path(project_id: str) -> Path:
    shuttle, macro = project_id.split("/")
    return POOL_DEMOS / f"{shuttle}-{macro}.json"


def test_there_is_one_file_per_pool_design_and_no_other() -> None:
    assert set(CLOCK_HZ) == set(pool.POOL)
    assert sorted(p.name for p in POOL_DEMOS.glob("*.json")) == sorted(
        demo_path(p).name for p in pool.POOL
    )


@pytest.mark.parametrize("project_id", pool.POOL)
def test_each_is_valid_with_the_design_s_real_clock(project_id: str) -> None:
    shuttle = project_id.split("/")[0]
    entry = core.demo_entry(demo_path(project_id).read_bytes(), shuttle)  # DemoError if not
    assert entry.clock_hz == CLOCK_HZ[project_id]
    assert entry.ui_in == 0  # every pool reference ran with ui_in 0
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
