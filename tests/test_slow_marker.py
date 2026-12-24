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


class _Node:
    def __init__(self, *markers) -> None:
        self.own_markers = list(markers)


class _Marked:
    """A test with markers `names`, in a module with markers `module`."""

    def __init__(self, *names: str, module: _Node | None = None) -> None:
        self.names = names
        self.module = module or _Node()
        self.own_markers: list = []

    def listchain(self) -> list:
        return [self.module, self]

    def get_closest_marker(self, name: str):
        for node in (self, self.module):
            for m in node.own_markers:
                if m.name == name:
                    return m
        return object() if name in self.names else None

    def add_marker(self, marker) -> None:
        self.own_markers.append(marker.mark)

    @property
    def markers(self) -> list:
        return [*self.module.own_markers, *self.own_markers]


def test_every_fpga_test_is_in_the_one_xdist_group() -> None:
    """`toolchain` and `vivado` tests share `xdist_group("fpga")`, so that under
    `--dist loadgroup` (pyproject's default) one worker runs every FPGA build in turn."""
    items = [_Marked("toolchain"), _Marked("vivado"), _Marked("toolchain", "vivado"), _Marked()]
    conftest.pytest_collection_modifyitems(_Config(run_slow=True), items)
    groups = [[m.args for m in i.markers if m.name == "xdist_group"] for i in items]
    assert groups == [[("fpga",)], [("fpga",)], [("fpga",)], []]


def test_a_test_in_another_group_is_moved_into_the_fpga_group_alone() -> None:
    """pytest-xdist joins a test's group names: `work-sources` kept beside `fpga` would make
    the group `fpga_work-sources`, run on a second worker beside the `fpga` one."""
    work = pytest.mark.xdist_group("work-sources").mark
    module = _Node(work)  # `pytestmark` of a module: shared by its tests
    items = [
        _Marked("toolchain", module=module),
        _Marked(module=module),  # not an FPGA test, but in the module's group
        _Marked("vivado"),
    ]
    items[2].own_markers.append(work)  # a decorator on the test itself
    conftest.one_fpga_group(items)
    groups = [[m.args for m in i.markers if m.name == "xdist_group"] for i in items]
    assert groups == [[("fpga",)], [("fpga",)], [("fpga",)]]


def test_loadgroup_is_the_default_distribution() -> None:
    text = (conftest.Path(conftest.__file__).parent.parent / "pyproject.toml").read_text()
    assert "--dist loadgroup" in text


_GROUPED = """
import os
from pathlib import Path

import pytest

OUT = Path(os.environ["GROUP_PROBE_OUT"])


@pytest.mark.xdist_group("fpga")
@pytest.mark.parametrize("k", range(8))
def test_grouped(k):
    (OUT / f"grouped-{k}").write_text(os.environ["PYTEST_XDIST_WORKER"])


@pytest.mark.parametrize("k", range(8))
def test_free(k):
    (OUT / f"free-{k}").write_text(os.environ["PYTEST_XDIST_WORKER"])
"""


def test_the_installed_xdist_runs_one_group_on_one_worker(tmp_path) -> None:
    """The pytest and pytest-xdist installed here really keep a group on one worker: with
    pytest 9.2, pytest-xdist 3.8.0 spread it over all of them, silently."""
    import os
    import subprocess
    import sys

    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_grouped.py").write_text(_GROUPED)
    out = tmp_path / "out"
    out.mkdir()
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(tmp_path / "pytest.ini"),
            "--rootdir",
            str(tmp_path),
            "--basetemp",
            str(tmp_path / "basetemp"),
            "-p",
            "no:cacheprovider",
            "-n",
            "4",
            "--dist",
            "loadgroup",
            "-q",
            str(tmp_path / "test_grouped.py"),
        ],
        check=False,
        cwd=tmp_path,
        env=dict(os.environ, GROUP_PROBE_OUT=str(out)),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    grouped = {(out / f"grouped-{k}").read_text() for k in range(8)}
    assert len(grouped) == 1, f"the group ran on {sorted(grouped)}"
