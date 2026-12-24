# SPDX-License-Identifier: Apache-2.0
"""The worst-case time of one pool load, as each module states it beside the code that sets
its time limits (`run`: the demo session; `demo_console`: the checks;
`scripts/demo_pool_run.py`: the gamepad check), pinned to the constants each is made of.

The pins fail when a figure or a constant changes. The census below fails when a time
limit is added without being counted in a figure or named as not part of a load, and when
a wait is given a literal number instead of a named limit."""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
import time_census

from tt_harness.boards import arty_demo
from tt_harness.host import broker, run
from tt_harness.host import demo_console as dc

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
    assert run.SESSION_CLOSE_WORST_S == closing == 316.0
    assert run.SESSION_WORST_S == opening + closing == 826.0


def test_the_checks_figure_is_the_boot_the_commands_the_mode_and_the_read_back() -> None:
    build = SimpleNamespace(clock_hz=25_175_000, atspeed_clocks=1_000_000)
    c = dc.COMMAND_TIMEOUT_S
    assert dc.MODE_WORST_S == dc.MODE_WAIT_S + dc.MODE_POLL_S + 2 * c
    assert dc.boot_worst_s(build) == 2 * dc.BOOT_TIMEOUT_S + dc.boot_check_wait_s(build)
    fb = (320 * 240 + 64) * 10 / dc.BAUD * 1.5 + dc.FB_FRAME_WAIT_S + c
    assert dc.fb_timeout_s(320, 240) == fb
    assert dc.checks_worst_s(build, (320, 240)) == (
        dc.boot_worst_s(build) + 4 * c + dc.MODE_WORST_S + fb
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


# The census (`time_census`, an AST scan): every value a load waits on, in `run.py`,
# `demo_console.py` and the pool script's load path, is a named constant, never a literal;
# and every such constant, with every module-level time constant (`*_S`, `*_MS`) of the two
# modules, is counted in a figure or named here as not part of a load (and why).
HOST = ROOT / "tt_harness" / "host"
SOURCES = {"run": HOST / "run.py", "demo_console": HOST / "demo_console.py", "script": SCRIPT}
LOAD_PATH = frozenset({"run_one", "gamepad_check", "_run_claimed"})  # the script's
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
        "SESSION_CLOSE_WORST_S",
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
    "script": {"COMMAND_TIMEOUT_S", "GAMEPAD_POLL_S", "STEP_SETTLE_MS"},
}
NOT_A_LOAD = {
    "run": {
        "ACTIVE_WINDOW_S": "how recent a terminal's use counts as use, not a wait",
        "IDLE_TIMEOUT_S": "`record`'s frame receiver, not a demo load",
        "RECEIVER_EXIT_S": "`record`'s frame receiver, not a demo load",
        "RECEIVE_SLACK_S": "`record`'s frame receiver, not a demo load",
        "CONNECT_TIMEOUT_S": "ssh's connect, inside each command's own time limit",
    },
    "demo_console": {},
    "script": {"MS_PER_S": "a unit: the firmware's time is in ms"},
}
_CONSTANT = re.compile(r"[A-Z][A-Z0-9_]*_(?:S|MS)")


def _census(name: str, source: str | None = None) -> time_census.Census:
    texts = {k: p.read_text() for k, p in SOURCES.items()}
    if source is not None:
        texts[name] = source
    positions = time_census.time_positions([ast.parse(t) for t in texts.values()])
    return time_census.census(texts[name], positions, LOAD_PATH if name == "script" else None)


def _known(name: str) -> set[str]:
    return COUNTED[name] | set(NOT_A_LOAD[name])


@pytest.mark.parametrize("name", ["run", "demo_console", "script"])
def test_every_wait_is_on_a_named_limit_counted_or_named_as_not_part_of_a_load(name) -> None:
    found = _census(name)
    assert found.literals == [], f"{name}: a wait on a literal, not a named limit"
    everywhere = set().union(*(_known(k) for k in COUNTED))
    assert found.names <= everywhere, (
        f"{name}: waits on {sorted(found.names - everywhere)}, in no worst-case figure"
    )


@pytest.mark.parametrize("name", ["run", "demo_console"])
def test_every_time_constant_is_counted_or_named_as_not_part_of_a_load(name: str) -> None:
    tree = ast.parse(SOURCES[name].read_text())
    found = {
        t.id
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(t, ast.Name) and _CONSTANT.fullmatch(t.id)
    }
    assert found == _known(name), (
        f"{name}.py: a time constant is neither in its worst-case figure nor named as not "
        f"part of a load: {sorted(found ^ _known(name))}"
    )


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("run", "self._proc.wait(CLOSE_WAIT_S)", "self._proc.wait(10)"),
        ("run", "t.join(JOIN_S)", "t.join(JOIN_S + 5)"),
        ("run", "timeout=LOAD_TIMEOUT_S", "timeout=180"),
        ("run", "connect_timeout_s: int = CONNECT_TIMEOUT_S", "connect_timeout_s: int = 15"),
        ("demo_console", "time.sleep(MODE_POLL_S)", "time.sleep(0.1)"),
        ("demo_console", "console.mode(COMMAND_TIMEOUT_S)", "console.mode(10)"),
        (
            "script",
            "give_up = time.monotonic() + wait_s",
            "give_up = time.monotonic() + wait_s + 2",
        ),
        ("script", "time.sleep(GAMEPAD_POLL_S)", "time.sleep(0.5)"),
        # through a local name: assigned, then given to the wait
        (
            "script",
            "wait_s = (target_ms - first_ms) / MS_PER_S + ",
            "wait_s = (target_ms - first_ms) / MS_PER_S + 3 + ",
        ),
        (
            "run",
            "        deadline = time.monotonic() + timeout_s\n",
            "        timeout_s += 30\n        deadline = time.monotonic() + timeout_s\n",
        ),
        (
            "demo_console",
            "    deadline = console.deadline(wait_s)\n",
            "    slack = 2\n    deadline = console.deadline(wait_s + slack)\n",
        ),
    ],
)
def test_an_inlined_literal_fails_the_census(name: str, old: str, new: str) -> None:
    text = SOURCES[name].read_text()
    assert old in text
    assert _census(name, text.replace(old, new, 1)).literals != []


def test_an_uncounted_constant_fails_the_census() -> None:
    text = SOURCES["demo_console"].read_text()
    old = "console.mode(COMMAND_TIMEOUT_S)"
    found = _census("demo_console", text.replace(old, "console.mode(NEW_LIMIT_S)", 1))
    assert "NEW_LIMIT_S" in found.names
    assert not found.names <= set().union(*(_known(k) for k in COUNTED))


def test_the_documented_grace_period_is_the_session_close_and_the_release(script) -> None:
    close = int(run.SESSION_CLOSE_WORST_S)
    release = int(broker.BROKER_TIMEOUT_S)
    grace = close + release
    for text in (
        (ROOT / "docs" / "arty-boards.md").read_text(),
        " ".join(script.__doc__.split()),
    ):
        text = " ".join(text.split())
        assert f"up to {close} s" in text and f"up to {release} s" in text
        assert f"must exceed {grace} s" in text
