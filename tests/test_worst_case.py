# SPDX-License-Identifier: Apache-2.0
"""The worst-case time of one pool load, as each module states it beside the code that sets
its time limits (`run`: the demo session; `demo_console`: the checks;
`scripts/demo_pool_run.py`: the gamepad check), pinned to the constants each is made of.

The pins fail when a figure or a constant changes. The census below fails when a time
limit is added without being counted in a figure or named as not part of a load, and when
a wait is given a literal number instead of a named limit."""

from __future__ import annotations

import importlib.util
import re
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from tt_harness.boards import arty_demo
from tt_harness.host import demo_console as dc
from tt_harness.host import run

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "demo_pool_run.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("demo_pool_run_worst", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


def test_the_session_figure_is_its_opening_and_closing_limits() -> None:
    c = run.COMMAND_TIMEOUT_S
    assert run.DUPLEX_CLOSE_WORST_S == 3 * run.CLOSE_WAIT_S + 2 * run.JOIN_S == 50.0
    assert run.RELAY_WAIT_WORST_S == run.RELAY_EXIT_S + run.RELAY_POLL_S + 3 * c == 201.0
    opening = c + c + 3 * c + run.LISTEN_TIMEOUT_S + run.LOAD_TIMEOUT_S  # probe .. load
    closing = run.SAID_JOIN_S + run.DUPLEX_CLOSE_WORST_S + c + run.RELAY_WAIT_WORST_S
    assert run.SESSION_WORST_S == opening + closing == 826.0


def test_the_checks_figure_is_the_boot_the_commands_the_mode_and_the_read_back() -> None:
    build = SimpleNamespace(clock_hz=25_175_000, atspeed_clocks=1_000_000)
    c = dc.COMMAND_TIMEOUT_S
    assert dc.MODE_WORST_S == dc.MODE_WAIT_S + dc.MODE_POLL_S + 2 * c
    assert dc.boot_worst_s(build) == 2 * dc.BOOT_TIMEOUT_S + dc.boot_check_wait_s(build)
    fb = (320 * 240 + 64) * 10 / dc.BAUD * 1.5 + dc.FB_FRAME_WAIT_S + c
    assert dc.fb_timeout_s(320, 240) == fb
    assert dc.checks_worst_s(build, (320, 240)) == (
        dc.boot_worst_s(build) + 3 * c + dc.MODE_WORST_S + fb
    )


def test_the_gamepad_figure_and_the_load_figure(script) -> None:
    window = script.StepWindow(15_000, 45_000)
    c = dc.COMMAND_TIMEOUT_S
    fb = dc.fb_timeout_s(*arty_demo.FB_SIZE)
    wait = (15_000 + script.STEP_SETTLE_MS) / 1000 + c + script.GAMEPAD_POLL_S + c
    assert script.gamepad_worst_s(window) == c + wait + fb + c + c + fb + c
    built = SimpleNamespace(clock_hz=25_175_000, atspeed_clocks=1_000_000, achieved=Fraction(1))
    prepared = script.Prepared(built, None)
    plain = run.SESSION_WORST_S + dc.checks_worst_s(built, arty_demo.FB_SIZE)
    assert script.load_worst_s("tt07/tt_um_tinytapeout_dvd_screensaver", prepared) == plain
    assert script.load_worst_s(script.GAMEPAD, prepared) == plain + script.gamepad_worst_s(window)


# The census: every module-level time constant (`*_S`, `*_MS`) of the modules a load runs
# through, as counted in a figure, or not part of a load (and why).
COUNTED = {
    "run": {
        "COMMAND_TIMEOUT_S",
        "LOAD_TIMEOUT_S",
        "LISTEN_TIMEOUT_S",
        "CLOSE_WAIT_S",
        "JOIN_S",
        "SAID_JOIN_S",
        "RELAY_EXIT_S",
        "RELAY_POLL_S",
        "DUPLEX_CLOSE_WORST_S",
        "RELAY_WAIT_WORST_S",
        "SESSION_WORST_S",
    },
    "demo_console": {
        "BOOT_TIMEOUT_S",
        "COMMAND_TIMEOUT_S",
        "FB_FRAME_WAIT_S",
        "MODE_WAIT_S",
        "MODE_POLL_S",
        "MODE_WORST_S",
    },
}
NOT_A_LOAD = {
    "run": {
        "ACTIVE_WINDOW_S": "how recent a terminal's use counts as use, not a wait",
        "IDLE_TIMEOUT_S": "`record`'s frame receiver, not a demo load",
        "RECEIVER_EXIT_S": "`record`'s frame receiver, not a demo load",
    },
    "demo_console": {},
}
_CONSTANT = re.compile(r"^([A-Z][A-Z0-9_]*_(?:S|MS))\b\s*[:=]", re.MULTILINE)
_LITERAL_WAIT = re.compile(r"\.(?:wait|join)\(\s*\d|sleep\(\s*\d|timeout(?:_s)?=\s*\d")


@pytest.mark.parametrize("name", ["run", "demo_console"])
def test_every_time_limit_is_counted_or_named_as_not_part_of_a_load(name: str) -> None:
    text = (ROOT / "tt_harness" / "host" / f"{name}.py").read_text()
    found = set(_CONSTANT.findall(text))
    assert found == COUNTED[name] | set(NOT_A_LOAD[name]), (
        f"{name}.py: a time constant is neither in its worst-case figure nor named as not "
        f"part of a load: {sorted(found ^ (COUNTED[name] | set(NOT_A_LOAD[name])))}"
    )
    assert _LITERAL_WAIT.findall(text) == [], f"{name}.py waits on a literal, not a named limit"


def test_the_gamepad_check_waits_only_on_named_limits(script) -> None:
    text = SCRIPT.read_text()
    body = text[text.index("def gamepad_check(") : text.index("def gamepad_worst_s(")]
    assert _LITERAL_WAIT.findall(body) == []
    assert "sleep(GAMEPAD_POLL_S)" in body and "fb_timeout_s(" in body
