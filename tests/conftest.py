# SPDX-License-Identifier: Apache-2.0
"""Tests marked `board` touch a real FPGA board over SSH and run only with `--board`.

Tests marked `slow` (exhaustive simulation sweeps) are skipped, with the reason
"slow: run with --run-slow", unless `--run-slow` is given or the `-m` expression names `slow`.

A test session must not write into the default build tree `build/compare/`, which holds
the bitstreams the CLI and the pool script built and ran: `_default_build_tree_untouched`
fails the session if a file there was created, removed or modified while it ran. (So do
not run the tests while a build into that tree is in progress.)

Tests marked `toolchain` or `vivado` build with the FPGA tools. Under xdist they are all put
in one group, `xdist_group("fpga")`, and pyproject's `addopts` makes `--dist loadgroup` the
default, so one worker runs them one after the other: one FPGA build at a time, whatever
`-n` is (the global constraint, and the cause of the clock-build race when two workers
built into one directory). A test in another group (`work-sources`, the tests that fetch
into the shared `work/sources` cache) is moved into `fpga` too: pytest-xdist joins all of a
test's group names into one, so an FPGA test that kept `work-sources` would be in a group
of its own, `fpga_work-sources`, on a second worker.
"""

from __future__ import annotations

import re
from pathlib import Path

import build_tree
import pytest
from _pytest.mark.expression import Expression

SLOW_REASON = "slow: run with --run-slow"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--board", action="store_true", default=False, help="run tests that use a real board"
    )
    parser.addoption(
        "--run-slow",
        action="store_true",
        default=False,
        help="also run tests marked slow (exhaustive simulation sweeps)",
    )


def slow_selected(config: pytest.Config) -> bool:
    """`slow` tests run when asked for: `--run-slow`, or a `-m` expression that names `slow`
    and is true for a test whose only marker is `slow` (so `slow` and `toolchain or slow`
    select them; `not slow` and the standard fast command, which does not mention it, do not)."""
    if config.getoption("--run-slow"):
        return True
    expr = config.getoption("-m") or ""
    if not re.search(r"\bslow\b", expr):
        return False
    return Expression.compile(expr).evaluate(lambda name: name == "slow")


FPGA_GROUP = "fpga"
FPGA_MARKERS = ("toolchain", "vivado")


def one_fpga_group(items: list[pytest.Item]) -> None:
    """Put every FPGA test, and every test already in an xdist group, in `FPGA_GROUP` and in
    no other group."""
    chosen = [
        item
        for item in items
        if item.get_closest_marker("xdist_group") is not None
        or any(item.get_closest_marker(m) for m in FPGA_MARKERS)
    ]
    # Decided for all first: a module's markers are shared by its tests.
    for item in chosen:
        for node in item.listchain():
            node.own_markers[:] = [m for m in node.own_markers if m.name != "xdist_group"]
        item.add_marker(pytest.mark.xdist_group(FPGA_GROUP))


# First, so every later hook sees the group (pytest-xdist reads it after collection).
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    one_fpga_group(items)
    if not slow_selected(config):
        skip_slow = pytest.mark.skip(reason=SLOW_REASON)
        for item in items:
            if item.get_closest_marker("slow"):
                item.add_marker(skip_slow)
    if config.getoption("--board"):
        return
    chosen, dropped = [], []
    for item in items:
        (dropped if item.get_closest_marker("board") else chosen).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = chosen


@pytest.fixture(scope="session", autouse=True)
def _default_build_tree_untouched():
    before = build_tree.state(build_tree.DEFAULT_COMPARE_TREE)
    yield
    changed = build_tree.changes(before, build_tree.state(build_tree.DEFAULT_COMPARE_TREE))
    assert not changed, (
        f"the test session wrote into {build_tree.DEFAULT_COMPARE_TREE}, the tree of the CLI "
        f"and the pool script ({len(changed)} files): " + "; ".join(changed[:10])
    )


@pytest.fixture(scope="session")
def build_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where real-build tests build: under pytest's temporary directory."""
    return tmp_path_factory.mktemp("compare-builds")
