# SPDX-License-Identifier: Apache-2.0
"""The `build-demo` sub-command, with fetch and the build replaced: no tools, no network."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from tt_harness import cli, demo_build, fetch
from tt_harness.build import TimingDomain, TimingError
from tt_harness.demo.validate import DemoError

ID = "tt07/tt_um_tinytapeout_dvd_screensaver"
MANIFEST = Path(__file__).resolve().parent / "data" / "manifest"
REFERENCE_CLOCKS = 6_000_000  # N of the boot at-speed check comes from the reference
DEMO = (
    Path(__file__).resolve().parent / "data" / "demo_build" / "tt07-dvd-screensaver-25175000.json"
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TT_VIDEOS_REPO", str(MANIFEST))
    state = SimpleNamespace(calls=[], error=None, tmp=tmp_path)

    def fake_fetch(project, cache, videos_repo=None):
        return fetch.Sources(project=project, root=tmp_path, files=(), needs_sv=False)

    def fake_build(
        project_id, demo_json, board, toolchain, out_dir, *, atspeed_clocks, jobs, sources
    ):
        state.calls.append(
            (project_id, Path(demo_json), board, toolchain, out_dir, jobs, atspeed_clocks)
        )
        if state.error is not None:
            raise state.error
        out_dir.mkdir(parents=True, exist_ok=True)
        bit = out_dir / "arty_demo.bit"
        bit.write_bytes(b"bits")
        met = TimingDomain(25.17, 40.0, True, "project", setup_slack_ns=1.0)
        return SimpleNamespace(
            bitstream=bit,
            timing={"project": met},
            achieved_clock_hz=Fraction(3_600_000_000, 143),
            feedback_source="CLKFBOUT",
            resources={"RAMB36": 26, "RAMB18": 37, "LUT": 7000, "FF": 3700},
            limitations=("a limitation",),
            reused=False,
        )

    def fake_reference(ref_dir, project_id):
        state.reference_ids.append(project_id)
        return SimpleNamespace(clocks=REFERENCE_CLOCKS)

    state.reference_ids = []
    monkeypatch.setattr(cli.fetch, "fetch", fake_fetch)
    monkeypatch.setattr(cli.demo_build, "build", fake_build)
    monkeypatch.setattr(cli.verdict, "load_reference", fake_reference)
    monkeypatch.setattr(cli.verdict, "check_matches", lambda ref, project, reset: None)
    return state


def _run(env, capsys, *argv: str):
    code = cli.main(["build-demo", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_the_arguments_reach_the_build_and_the_bitstream_is_printed(env, capsys) -> None:
    out_dir = env.tmp / "out"
    code, out, err = _run(
        env,
        capsys,
        ID,
        "--demo",
        str(DEMO),
        "--board",
        "arty",
        "--toolchain",
        "vivado",
        "--out-dir",
        str(out_dir),
        "--jobs",
        "4",
    )
    assert code == 0, err
    assert env.calls == [(ID, DEMO, "arty", "vivado", out_dir, 4, REFERENCE_CLOCKS)]
    assert env.reference_ids == [ID]
    assert out.strip() == str(out_dir / "arty_demo.bit")
    assert "project:" in err and "met" in err
    assert "limitation: a limitation" in err
    assert "feedback: CLKFBOUT" in err
    assert f"build-demo: {ID}: built {out_dir / 'arty_demo.bit'}" in err


def test_the_default_out_dir_names_board_toolchain_and_project(env, capsys, monkeypatch) -> None:
    # The repository's own build tree holds real demo bitstreams: the fake build writes its
    # stand-in under a REPO in tmp_path instead.
    real_tree = cli.REPO / "build" / "demo"
    monkeypatch.setattr(cli, "REPO", env.tmp / "repo")
    code, _out, err = _run(
        env, capsys, ID, "--demo", str(DEMO), "--board", "arty", "--toolchain", "openxc7"
    )
    assert code == 0, err
    out_dir = env.calls[0][4]
    assert out_dir == env.tmp / "repo" / "build" / "demo" / "arty-openxc7" / "tt07" / (
        "tt_um_tinytapeout_dvd_screensaver"
    )
    assert not out_dir.is_relative_to(real_tree)


@pytest.mark.parametrize(
    ("error", "word"),
    [
        (TimingError("timing not met: project", Path("build.log")), "timing"),
        (demo_build.CrossingError("1 path(s)", Path("build.log")), "build"),
        (DemoError(["projects: one entry expected"]), "demo.json"),
    ],
)
def test_a_failed_build_exits_1_and_names_the_step(env, capsys, error, word) -> None:
    env.error = error
    code, out, err = _run(
        env, capsys, ID, "--demo", str(DEMO), "--board", "arty", "--toolchain", "vivado"
    )
    assert code == 1
    assert out == ""
    assert f"tt-harness build-demo: {ID}: {word}" in err


def test_a_missing_demo_json_is_refused_before_fetch(env, capsys) -> None:
    code, _out, err = _run(
        env,
        capsys,
        ID,
        "--demo",
        str(env.tmp / "absent.json"),
        "--board",
        "arty",
        "--toolchain",
        "vivado",
    )
    assert code == 1 and env.calls == []
    assert "absent.json" in err


def test_board_and_toolchain_are_checked_by_the_parser(env, capsys) -> None:
    with pytest.raises(SystemExit):
        cli.main(
            ["build-demo", ID, "--demo", str(DEMO), "--board", "ulx3s", "--toolchain", "vivado"]
        )
    with pytest.raises(SystemExit):
        cli.main(
            ["build-demo", ID, "--demo", str(DEMO), "--board", "arty", "--toolchain", "quartus"]
        )
