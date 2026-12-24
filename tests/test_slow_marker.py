# SPDX-License-Identifier: Apache-2.0
"""The `slow` marker hook in `conftest.py`: skipped unless asked for.

Tested on small fake configuration objects: the `pytester` plugin is not enabled here.
"""

from __future__ import annotations

import conftest
import pytest


class _Config:
    def __init__(self, run_slow: bool = False, m: str = "") -> None:
        self.opts = {"--run-slow": run_slow, "-m": m, "--board": False}

    def getoption(self, name: str):
        return self.opts[name]


class _Item:
    def __init__(self, slow: bool) -> None:
        self.slow = slow
        self.markers: list = []

    def get_closest_marker(self, name: str):
        return object() if (name == "slow" and self.slow) else None

    def add_marker(self, marker) -> None:
        self.markers.append(marker)


@pytest.mark.parametrize(
    ("run_slow", "expr", "selected"),
    [
        (False, "", False),
        (False, "not toolchain and not vivado", False),
        (True, "", True),
        (False, "slow", True),
        (False, "toolchain or slow", True),
        (False, "not slow", False),
        (False, "slow and not vivado", True),
        (False, "not slow and not toolchain", False),
        (False, "slowly", False),
    ],
)
def test_slow_tests_run_only_when_asked_for(run_slow: bool, expr: str, selected: bool) -> None:
    config = _Config(run_slow, expr)
    assert conftest.slow_selected(config) is selected
    slow, fast = _Item(True), _Item(False)
    items = [slow, fast]
    conftest.pytest_collection_modifyitems(config, items)
    assert items == [slow, fast]
    assert fast.markers == []
    assert bool(slow.markers) is (not selected)
    if slow.markers:
        assert slow.markers[0].kwargs["reason"] == "slow: run with --run-slow"


class _Marked:
    def __init__(self, *names: str) -> None:
        self.names = names
        self.markers: list = []

    def get_closest_marker(self, name: str):
        return object() if name in self.names else None

    def add_marker(self, marker) -> None:
        self.markers.append(marker)


def test_every_fpga_test_is_in_the_one_xdist_group() -> None:
    """`toolchain` and `vivado` tests share `xdist_group("fpga")`, so that under
    `--dist loadgroup` (pyproject's default) one worker runs every FPGA build in turn."""
    items = [_Marked("toolchain"), _Marked("vivado"), _Marked("toolchain", "vivado"), _Marked()]
    conftest.pytest_collection_modifyitems(_Config(run_slow=True), items)
    groups = [[m.args for m in i.markers if m.name == "xdist_group"] for i in items]
    assert groups == [[("fpga",)], [("fpga",)], [("fpga",)], []]


def test_loadgroup_is_the_default_distribution() -> None:
    text = (conftest.Path(conftest.__file__).parent.parent / "pyproject.toml").read_text()
    assert "--dist loadgroup" in text
