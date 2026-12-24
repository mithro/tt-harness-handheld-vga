# SPDX-License-Identifier: Apache-2.0
"""`scripts/demo_pool_run.py` without a board: its PNG reader, the pixel difference, the
gamepad check and its windows, the run's plan, its claim of the board through a fake broker,
its stops and its exit status."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from board_fakes import UART

from tt_harness.host import broker, demo_console, readback
from tt_harness.host import broker as broker_mod
from tt_harness.host import run as hw
from tt_harness.host.readback import Picture

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "demo_pool_run.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("demo_pool_run_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up there
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


def _picture(width: int = 8, height: int = 4, lit: tuple[int, ...] = ()) -> Picture:
    pixels = bytearray(i % 64 for i in range(width * height))
    for i in lit:
        pixels[i] = 0b001100  # green
    return Picture(width, height, bytes(pixels))


def test_read_png_gives_back_the_picture_write_png_wrote(script, tmp_path: Path) -> None:
    pic = _picture(320, 240)
    assert script.read_png(readback.write_png(pic, tmp_path / "a.png")) == pic


def test_changed_counts_pixels_and_bounds_them(script) -> None:
    a = _picture()
    b = _picture(lit=(9, 10, 18))  # (1,1) (2,1) (2,2)
    assert script.changed(a, a) == {"pixels": 0, "box": None}
    assert script.changed(a, b) == {"pixels": 3, "box": {"x0": 1, "x1": 2, "y0": 1, "y1": 2}}


# the gamepad check ---------------------------------------------------------------------------


def _demo(steps: list[dict], projects: int = 1) -> dict:
    entry = {"duration_ms": 60000, "steps": steps}
    return {"projects": [entry] * projects}


def test_the_step_window_comes_from_the_gamepad_designs_demo_json(script) -> None:
    doc = json.loads(script.demo_json(script.GAMEPAD).read_text())
    # no controller; 15 s; `a`; 30 s: `a` holds from 15 s until the pass ends at 45 s.
    assert script.step_window(doc) == script.StepWindow(15_000, 45_000)
    a = {"gamepad": [{"buttons": ["a"]}]}
    later = {"gamepad": [{"buttons": ["b"]}]}
    assert script.step_window(
        _demo([a, {"wait_ms": 2000}, later, {"wait_ms": 9000}])
    ) == script.StepWindow(0, 2000)
    for bad, why in (
        (_demo([later, {"wait_ms": 9000}]), "no demo.json gamepad step"),
        (_demo([a, {"wait_ms": 9000}], projects=2), "one demo.json entry"),
        (_demo([a, {"wait_ms": 100}]), "lasts 100 ms"),
    ):
        with pytest.raises(ValueError, match=why):
            script.step_window(bad)


class _Console:
    """What `gamepad_check` asks of the console, the firmware's time moving on by `steps`
    (ms per `state`, the last repeated) and the press held for its ms."""

    def __init__(self, release_ms: int, pictures: list[Picture], steps=(6000,)) -> None:
        self.received = bytearray(f"state t_ms={release_ms} rst_n=1 source=enable\r\n".encode())
        self.t_ms = release_ms
        self.pictures = pictures
        self.steps = list(steps)
        self.commands: list[str] = []

    def state(self, timeout_s: float):
        self.t_ms += self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        self.commands.append(f"state {self.t_ms}")
        fields = dict.fromkeys(demo_console.SlotState.__dataclass_fields__, 0)
        return demo_console.SlotState(**{**fields, "t_ms": self.t_ms})

    def fb(self, timeout_s: float) -> Picture:
        self.commands.append("fb")
        return self.pictures.pop(0)

    def press(self, controllers, ms, timeout_s):
        self.commands.append(f"press {controllers} {ms}")
        return demo_console.Press(gamepad=1, ms=ms, until_ms=self.t_ms + ms)


WINDOW = (15_000, 45_000)


def _result(tmp_path: Path, first: Picture | None):
    return SimpleNamespace(
        framebuffer=None if first is None else readback.write_png(first, tmp_path / "fb.png"),
        framebuffer_match=SimpleNamespace(verdict=SimpleNamespace(detail="no usable block")),
        boot=SimpleNamespace(fb_width=8, fb_height=4),
    )


def _check(script, tmp_path, console, first=None):
    result = _result(tmp_path, _picture() if first is None else first)
    return script.gamepad_check(console, result, tmp_path, script.StepWindow(*WINDOW))


def test_the_gamepad_check_waits_for_the_step_then_presses(script, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    step = _picture(lit=(1,))
    press = _picture(lit=(1, 30))
    console = _Console(1000, [step, press])
    doc = _check(script, tmp_path, console)
    # The first read-back was done by 7000, before the step at 16000; not read before
    # 16500; each read is followed by a `state` that dates it.
    assert console.commands == [
        "state 7000",
        "state 13000",
        "state 19000",
        "fb",
        "state 25000",
        f"press {script.PRESS} {script.PRESS_MS}",
        "fb",
        "state 31000",
    ]
    assert doc["error"] is None
    assert (doc["release_ms"], doc["step_start_ms"], doc["step_end_ms"]) == (1000, 16000, 46000)
    assert (doc["first"]["done_by_ms"], doc["step"]["done_by_ms"]) == (7000, 25000)
    assert doc["press"]["done_by_ms"] == 31000 and doc["press"]["until_ms"] == 45000
    assert doc["step"]["changed_from_first_fb"]["pixels"] == 1
    assert doc["press"]["changed_from_step_fb"] == {
        "pixels": 1,
        "box": {"x0": 6, "x1": 6, "y0": 3, "y1": 3},
    }
    assert script.read_png(tmp_path / "framebuffer-press-start.png") == press
    assert script.gamepad_ok(doc)


@pytest.mark.parametrize(
    ("steps", "why"),
    [
        # the first read-back is dated after the step began
        ((16000,), "first read-back finished by t_ms=17000, not before"),
        # the step's read-back ends after the step: 7000, 19000, then 47000
        ((6000, 12000, 28000), "step's read-back finished by t_ms=47000, after the step ended"),
        # the press's read-back ends after the press: until 45000, done by 45000
        ((6000, 12000, 6000, 20000), "press's read-back finished by t_ms=45000, after the press"),
    ],
    ids=["first-late", "step-late", "press-late"],
)
def test_a_read_outside_its_window_is_a_recorded_error_not_no_change(
    script, tmp_path, monkeypatch, steps, why
) -> None:
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    console = _Console(1000, [_picture(lit=(1,)), _picture(lit=(1, 30))], steps=steps)
    doc = _check(script, tmp_path, console)
    assert why in doc["error"]
    assert "changed_from_first_fb" not in doc.get("step", {})
    assert "changed_from_step_fb" not in doc.get("press", {})
    assert not script.gamepad_ok(doc)


def test_no_first_read_back_or_no_release_line_is_a_recorded_error(script, tmp_path) -> None:
    console = _Console(1000, [])
    result = _result(tmp_path, None)
    doc = script.gamepad_check(console, result, tmp_path, script.StepWindow(*WINDOW))
    assert doc["error"] == "no first read-back: no usable block" and console.commands == []
    console.received = bytearray(bytes(console.received) * 2)
    doc = script.gamepad_check(console, result, tmp_path, script.StepWindow(*WINDOW))
    assert "expected one runner release line" in doc["error"]


def test_a_failed_read_back_in_the_check_is_a_recorded_error(script, tmp_path, monkeypatch):
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    console = _Console(1000, [])

    def broken(timeout_s):
        raise readback.BlockError("no block: the answer was 'error msg=busy'")

    console.fb = broken
    doc = _check(script, tmp_path, console)
    assert doc["error"].startswith("the step's read-back failed: no block")


def test_no_change_is_not_ok(script) -> None:
    unchanged = {"pixels": 0, "box": None}
    doc = {
        "error": None,
        "step": {"changed_from_first_fb": {"pixels": 3}},
        "press": {"changed_from_step_fb": unchanged},
    }
    assert not script.gamepad_ok(doc) and script.gamepad_ok(None)


# the plan, the claim and the stops -------------------------------------------------------------


def test_the_plan_is_every_design_on_both_toolchains_twice_for_twice(script) -> None:
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    assert len(script.pool.POOL) == 8 and len(plan) == 20
    assert "ttsky26a/tt_um_algofoogle_dottee" in {pid for pid, _, _ in plan}
    for pid in script.TWICE:
        assert [(tc, k) for p, tc, k in plan if p == pid] == [
            ("vivado", 1),
            ("vivado", 2),
            ("openxc7", 1),
            ("openxc7", 2),
        ]
    assert set(script.TWICE) <= set(script.pool.POOL) and script.GAMEPAD in script.pool.POOL


def _built(**changes):
    """What the claim's sizing reads of a build."""
    return SimpleNamespace(clock_hz=25_175_000, atspeed_clocks=1_000_000, **changes)


def _prepared(script, plan):
    return {(pid, tc): script.Prepared(_built(), None) for pid, tc, _ in plan}


def test_the_claim_is_sized_from_the_plan_and_the_last_loads_worst_case(script) -> None:
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    prepared = _prepared(script, plan)
    plain = script.load_estimate_s("tt07/tt_um_tinytapeout_dvd_screensaver")
    gamepad = script.load_estimate_s(script.GAMEPAD)
    assert gamepad > plain + 15  # it waits 15 s for the step and reads back twice more
    pid, tc, _ = plan[-1]
    worst = script.load_worst_s(pid, prepared[pid, tc])
    total = (18 * plain + 2 * gamepad) * script.CLAIM_MARGIN + worst
    assert script.claim_minutes(plan, prepared) == -(-total // 60)
    assert script.claim_minutes(plan, prepared) <= script.CLAIM_MAX_MIN
    # The worst case is every time limit of a load, more than its estimate.
    for p in ("tt07/tt_um_tinytapeout_dvd_screensaver", script.GAMEPAD):
        assert script.load_worst_s(p, prepared[p, "vivado"]) > script.load_estimate_s(p)
    assert script.load_worst_s(script.GAMEPAD, prepared[script.GAMEPAD, "vivado"]) > (
        script.load_worst_s(pid, prepared[pid, tc]) + 15
    )


def test_the_broker_is_reached_only_through_its_cli(script) -> None:
    assert script.BROKER == (
        "uvx",
        "--refresh",
        "--from",
        "fpgas-online-mcp@latest",
        "fpgas-online",
    )
    assert script.CLAIMS_COMMAND == (
        "uvx --refresh --from fpgas-online-mcp@latest fpgas-online claims"
    )


class FakeCli:
    """The broker's CLI (`Broker`'s `call`): its claim answer, and whether release works."""

    def __init__(self, script, answer=None, minutes_left: float = 120, release_fails: bool = False):
        self.script = script
        expires = (datetime.now(UTC) + timedelta(minutes=minutes_left)).isoformat()
        self.answer = (
            answer
            if answer is not None
            else {
                "claim_id": "c-1",
                "board": "ps1:pi3",
                "expires": expires,
                "in_use": {"verdict": "idle"},
            }
        )
        self.release_fails = release_fails
        self.calls: list[list[str]] = []

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "release":
            if self.release_fails:
                raise self.script.BrokerError("the broker refused release (status 1): boom")
            return {"released": args[1]}
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    @property
    def claimed(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] == "claim"]

    @property
    def released(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "release"]


def _ok_doc(pid: str, gamepad=None, fb="exact") -> dict:
    return {
        "atspeed": {"verdict": "exact"},
        "framebuffer": {"verdict": fb, "differing_pixels": 0, "frame": 0},
        "mode": {"name": "640x480"},
        "run": {"seconds": 1.0},
        "gamepad": gamepad,
    }


@pytest.fixture
def run_env(script, tmp_path: Path, monkeypatch):
    """`_cmd_run` with no board: the builds exist, loads are `loads(pid, tc, k)`, and the
    board each load went to is recorded."""
    monkeypatch.setattr(script, "WORK", tmp_path / "work")
    monkeypatch.setattr(script, "existing_build", lambda pid, tc: _built())
    monkeypatch.setattr(script, "_reference", lambda pid: None)
    calls: list[tuple] = []
    boards: list = []
    env = SimpleNamespace(calls=calls, boards=boards, loads=lambda pid, tc, k: _ok_doc(pid))

    def run_one(board, runner, pid, tc, k, prepared):
        calls.append((pid, tc, k))
        boards.append(board)
        return env.loads(pid, tc, k)

    monkeypatch.setattr(script, "run_one", run_one)
    env.args = SimpleNamespace(
        board_id="ps1:pi3", known_hosts=None, toolchain=["vivado", "openxc7"], ids=[]
    )
    return env


def _run(script, run_env, cli: FakeCli) -> int:
    return script._cmd_run(run_env.args, script.Broker(cli), runner=object())


def test_a_run_claims_then_loads_the_plan_on_the_claimed_board_and_releases(
    script, run_env
) -> None:
    cli = FakeCli(script)
    assert _run(script, run_env, cli) == 0
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    assert run_env.calls == plan
    minutes = script.claim_minutes(plan, _prepared(script, plan))
    assert cli.claimed == [
        [
            "claim",
            "ps1:pi3",
            "--purpose",
            "tt-harness pool run, 20 loads",
            "--minutes",
            str(minutes),
        ]
    ]
    assert cli.released == ["c-1"]
    # The loads go to the claimed board, whose host, port and UART follow from its id.
    assert set(run_env.boards) == {script.BOARDS["ps1:pi3"]}
    assert script.BOARDS["ps1:pi3"].port == 10322


def test_no_host_port_or_uart_can_be_given_and_an_unknown_board_is_refused(
    script, run_env, capsys
) -> None:
    with pytest.raises(SystemExit):
        script.main(["run", "--board-id", "ps1:pi3", "--known-hosts", "k", "--host", "x"])
    with pytest.raises(SystemExit):
        script.main(["run", "--board-id", "ps1:pi5", "--known-hosts", "k"])
    run_env.args.board_id = "ps1:pi5"  # past the parser: still no claim and no load
    cli = FakeCli(script)
    assert _run(script, run_env, cli) == 2
    assert cli.calls == [] and run_env.calls == []


def test_a_claim_of_another_board_loads_nothing_and_is_released(script, run_env) -> None:
    cli = FakeCli(script)
    cli.answer = {**cli.answer, "board": "ps1:pi7"}
    assert _run(script, run_env, cli) == 2
    assert run_env.calls == [] and cli.released == ["c-1"]
    # A broker that hands back another board's claim all the same: the guard in _cmd_run.
    other = SimpleNamespace(held=None, released=[])

    def claim(board, purpose, minutes):
        other.held = "c-2"
        return script.Claim("c-2", "ps1:pi7", datetime.now(UTC) + timedelta(hours=2))

    other.claim = claim
    other.release = other.released.append
    assert script._cmd_run(run_env.args, other, runner=object()) == 2
    assert run_env.calls == [] and other.released == ["c-2"]


def test_a_refused_claim_means_no_load(script, run_env) -> None:
    cli = FakeCli(script, answer=script.BrokerError("the broker refused claim (status 1): in use"))
    assert _run(script, run_env, cli) == 2
    assert run_env.calls == [] and cli.released == []


@pytest.mark.parametrize(
    "answer",
    [
        {"claim_id": "c-1", "board": "ps1:pi3", "expires": "soon", "in_use": {"verdict": "idle"}},
        {"claim_id": "c-1", "board": "ps1:pi3", "in_use": {"verdict": "idle"}},
        {"claim_id": "c-1", "board": "ps1:pi3", "expires": "2099-01-01T00:00:00Z"},
        {
            "claim_id": "c-1",
            "board": "ps1:pi3",
            "expires": "2099-01-01T00:00:00Z",
            "in_use": {"verdict": "unknown"},
        },
    ],
    ids=["bad expires", "no expires", "no in-use", "not idle"],
)
def test_an_unusable_or_busy_claim_answer_with_a_claim_id_is_released(
    script, run_env, answer, capfd
) -> None:
    cli = FakeCli(script, answer=answer)
    assert _run(script, run_env, cli) == 2
    assert run_env.calls == [] and cli.released == ["c-1"]
    assert "WARNING" not in capfd.readouterr().out


def test_a_claim_that_cannot_be_released_after_a_bad_answer_is_a_loud_warning(
    script, run_env, capfd
) -> None:
    cli = FakeCli(script, release_fails=True)
    cli.answer = {**cli.answer, "in_use": {"verdict": "in use"}}
    assert _run(script, run_env, cli) == 2
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the claim c-1 was not released" in stream
        assert "fpgas-online release c-1" in stream
    assert run_env.calls == []


@pytest.mark.parametrize(
    "answer",
    [{"board": "ps1:pi3"}, ["not", "an", "object"], KeyboardInterrupt()],
    ids=["no claim_id", "not an object", "ctrl-c while claiming"],
)
def test_a_claim_in_an_unknown_state_is_a_loud_warning_with_the_claims_command(
    script, run_env, answer, capfd
) -> None:
    cli = FakeCli(script, answer=answer)
    assert _run(script, run_env, cli) == 2
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the state of the claim of ps1:pi3 is unknown" in stream
        assert script.CLAIMS_COMMAND in stream
    assert run_env.calls == [] and cli.released == []


def test_ctrl_c_while_reading_the_claim_answer_still_releases_it(
    script, run_env, monkeypatch
) -> None:
    cli = FakeCli(script)

    def interrupted(text):
        raise KeyboardInterrupt

    # The broker module's name for datetime, so that reading the answer's expiry is interrupted.
    monkeypatch.setattr(
        broker, "datetime", SimpleNamespace(fromisoformat=interrupted, now=datetime.now)
    )
    with pytest.raises(KeyboardInterrupt):
        _run(script, run_env, cli)
    assert cli.released == ["c-1"] and run_env.calls == []


def test_a_release_that_fails_after_the_run_is_a_loud_warning_and_exit_2(
    script, run_env, capfd
) -> None:
    cli = FakeCli(script, release_fails=True)
    assert _run(script, run_env, cli) == 2
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the claim c-1 was not released" in stream
        assert "fpgas-online release c-1" in stream
    assert len(run_env.calls) == 20  # every load passed; the claim is still held: 2


def test_a_busy_board_stops_the_run_writes_the_error_and_releases(script, run_env) -> None:
    def loads(pid, tc, k):
        if len(run_env.calls) == 3:
            raise hw.BoardBusy(hw.Board("h", 1, UART), ("terminal /dev/pts/2 was active 5 s ago",))
        return _ok_doc(pid)

    run_env.loads = loads
    cli = FakeCli(script)
    assert _run(script, run_env, cli) == 2
    assert len(run_env.calls) == 3 and cli.released == ["c-1"]
    pid, tc, k = run_env.calls[-1]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert doc == {"id": pid, "error": "board busy: terminal /dev/pts/2 was active 5 s ago"}


@pytest.mark.parametrize(
    "raised",
    [
        hw.RunError("loading the bitstream failed with status 1: JTAG init failed"),
        KeyError("pid"),  # e.g. a probe answer of another layout
        RuntimeError("unexpected"),
    ],
    ids=["RunError", "KeyError", "RuntimeError"],
)
def test_any_failed_load_writes_its_error_json_and_releases(script, run_env, raised) -> None:
    def loads(pid, tc, k):
        raise raised

    run_env.loads = loads
    cli = FakeCli(script)
    assert _run(script, run_env, cli) == 2
    pid, tc, k = run_env.calls[0]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert doc["error"].startswith(f"FAILED: {type(raised).__name__}: ")
    assert cli.released == ["c-1"]


def test_ctrl_c_during_a_load_writes_its_error_json_and_releases(script, run_env) -> None:
    def loads(pid, tc, k):
        raise KeyboardInterrupt

    run_env.loads = loads
    cli = FakeCli(script)
    with pytest.raises(KeyboardInterrupt):
        _run(script, run_env, cli)
    pid, tc, k = run_env.calls[0]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert doc["error"].startswith("KeyboardInterrupt") and cli.released == ["c-1"]


def test_a_relay_that_did_not_exit_after_a_good_load_keeps_its_verdicts(script, run_env) -> None:
    def loads(pid, tc, k):
        doc = {**_ok_doc(pid), "after_load_error": "RunError: our console relay did not exit"}
        script._write(script.work_dir(pid) / f"run-{tc}-{k}.json", doc)
        raise script.AfterLoadError(doc, hw.RunError("our console relay did not exit"))

    run_env.loads = loads
    cli = FakeCli(script)
    assert _run(script, run_env, cli) == 2
    pid, tc, k = run_env.calls[0]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert (
        doc["atspeed"] == {"verdict": "exact"} and "relay did not exit" in doc["after_load_error"]
    )
    assert len(run_env.calls) == 1 and cli.released == ["c-1"]


def test_a_load_the_claim_cannot_cover_at_its_worst_is_not_started(script, run_env) -> None:
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    first, tc, _ = plan[0]
    worst_min = script.load_worst_s(first, _prepared(script, plan)[first, tc]) / 60
    cli = FakeCli(
        script, minutes_left=worst_min - 0.5
    )  # more than its estimate, less than its worst
    assert script.load_estimate_s(first) / 60 < worst_min - 0.5
    assert _run(script, run_env, cli) == 2
    assert run_env.calls == [] and cli.released == ["c-1"]
    doc = json.loads((script.work_dir(first) / "run-vivado-1.json").read_text())
    assert doc["error"].startswith("claim too short: ")
    assert "worst case" in doc["error"] and "cannot extend a claim" in doc["error"]


def test_the_exit_status_counts_every_verdict(script, run_env) -> None:
    unchanged = {
        "error": None,
        "step": {"changed_from_first_fb": {"pixels": 0, "box": None}},
        "press": {"changed_from_step_fb": {"pixels": 5, "box": None}},
    }
    for loads in (
        lambda pid, tc, k: _ok_doc(pid, fb="mismatch"),
        lambda pid, tc, k: _ok_doc(pid, fb="inconclusive"),  # an unusable read-back
        lambda pid, tc, k: _ok_doc(pid, gamepad=unchanged if pid == script.GAMEPAD else None),
        lambda pid, tc, k: _ok_doc(
            pid, gamepad={"error": "late"} if pid == script.GAMEPAD else None
        ),
    ):
        run_env.loads = loads
        run_env.calls.clear()
        assert _run(script, run_env, FakeCli(script)) == 1


def test_a_claim_that_is_not_idle_is_released_and_refused(script) -> None:
    cli = FakeCli(script)
    cli.answer = {**cli.answer, "claim_id": "c-9", "in_use": {"verdict": "unknown"}}
    with pytest.raises(script.BrokerError, match="'unknown'"):
        script.Broker(cli).claim("ps1:pi3", "p", 30)
    assert cli.calls[-1] == ["release", "c-9"]
    assert cli.calls[0] == ["claim", "ps1:pi3", "--purpose", "p", "--minutes", "30"]


def test_longmatch_with_no_read_back_records_why(script, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(script, "WORK", tmp_path)
    pid = "ttsky26a/tt_um_algofoogle_dottee"
    run_doc = {"id": pid, "framebuffer": {"png": None, "detail": "no usable framebuffer: x"}}
    script._write(script.work_dir(pid) / "run-vivado-1.json", run_doc)
    doc = script.long_match(pid, "vivado", 1)
    assert doc["error"] == "no read-back to match: no usable framebuffer: x"


# the broker's failures, the exit status, signals, and run_one's own logic -------------------


def test_a_release_that_fails_in_any_way_is_claim_not_released(script) -> None:
    def call(args):
        raise RuntimeError("uvx is not installed")

    with pytest.raises(script.ClaimNotReleased, match="RuntimeError: uvx is not installed") as e:
        script.Broker(call).release("c-3")
    assert e.value.claim_id == "c-3"


def test_a_failed_release_after_a_refused_claim_reports_both(script) -> None:
    cli = FakeCli(script, release_fails=True)
    cli.answer = {**cli.answer, "in_use": {"verdict": "in use"}}
    with pytest.raises(script.ClaimNotReleased) as e:
        script.Broker(cli).claim("ps1:pi3", "p", 30)
    said = str(e.value)
    assert "boom" in said  # why the release failed
    assert "BrokerError" in said and "'in use'" in said  # why it was being released


def test_ctrl_c_and_a_failed_release_is_the_warning_and_exit_2(script, run_env, capfd) -> None:
    def loads(pid, tc, k):
        raise KeyboardInterrupt

    run_env.loads = loads
    cli = FakeCli(script, release_fails=True)
    assert _run(script, run_env, cli) == 2  # not KeyboardInterrupt: the claim is still held
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the claim c-1 was not released" in stream
    pid, tc, k = run_env.calls[0]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert doc["error"].startswith("KeyboardInterrupt")


def test_the_signal_handlers_are_restored_after_a_run(script, run_env) -> None:
    before = {sig: signal.getsignal(sig) for sig in script.HELD_SIGNALS}
    assert _run(script, run_env, FakeCli(script)) == 0
    assert {sig: signal.getsignal(sig) for sig in script.HELD_SIGNALS} == before


# A run in its own process, its load blocked, its broker a fake that writes down each call;
# with "slow-release", the release takes `RELEASE_S` and says when it starts and ends.
_DRIVER = """
import importlib.util, json, os, signal, sys, time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

script_path, work, out, mode = sys.argv[1:5]
script_path, work, out = map(Path, (script_path, work, out))
spec = importlib.util.spec_from_file_location("dpr", script_path)
m = importlib.util.module_from_spec(spec)
sys.modules["dpr"] = m
spec.loader.exec_module(m)
m.WORK = work
m.existing_build = lambda pid, tc: SimpleNamespace(clock_hz=25_175_000, atspeed_clocks=1_000_000)
m._reference = lambda pid: None


def run_one(*args):
    (out / "loading").write_text("")
    time.sleep(120)


m.run_one = run_one
calls = []


def call(args):
    calls.append(args)
    (out / "calls.json").write_text(json.dumps(calls))
    if args[0] == "claim":
        expires = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        return {"claim_id": "c-1", "board": "ps1:pi3", "expires": expires,
                "in_use": {"verdict": "idle"}}
    if mode == "slow-release":
        (out / "releasing").write_text("")
        time.sleep(RELEASE_S)
        (out / "release-done").write_text("")
    return {"released": args[1]}


class Broker(m.Broker):
    # "held-getter": a second SIGTERM as the run's finally first reads `held`, once the
    # load started (before the release's own signal handling).
    @property
    def held(self):
        if mode == "held-getter" and (out / "loading").exists() and not (out / "sent2").exists():
            (out / "sent2").write_text("")
            os.kill(os.getpid(), signal.SIGTERM)
        return self.__dict__.get("_held")

    @held.setter
    def held(self, value):
        self.__dict__["_held"] = value


args = SimpleNamespace(board_id="ps1:pi3", known_hosts=None, toolchain=["vivado"],
                       ids=["tt07/tt_um_tinytapeout_dvd_screensaver"])
code = m._cmd_run(args, Broker(call), runner=object())
(out / "result").write_text(f"returned {code}")
""".replace("RELEASE_S", "2.0")


def _signalled_run(tmp_path: Path, sig, mode: str = "plain"):
    """Run `_DRIVER`, send `sig` once its load started (and again once its release started,
    for "slow-release"); its exit status, output and out directory."""
    driver, work, out = tmp_path / "driver.py", tmp_path / "work", tmp_path / "out"
    driver.write_text(_DRIVER)
    out.mkdir()
    proc = subprocess.Popen(
        [sys.executable, str(driver), str(SCRIPT), str(work), str(out), mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    def wait_for(name: str) -> None:
        deadline = time.monotonic() + 60
        while not (out / name).exists():
            assert proc.poll() is None, proc.stdout.read().decode(errors="replace")
            assert time.monotonic() < deadline, f"never {name}"
            time.sleep(0.02)

    try:
        wait_for("loading")
        proc.send_signal(sig)
        if mode == "slow-release":
            wait_for("releasing")
            proc.send_signal(sig)  # a second one, while the broker releases
            proc.send_signal(signal.SIGINT)  # and Ctrl-C
        said = proc.communicate(timeout=30)[0].decode(errors="replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
    return proc.returncode, said, work, out


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_signal_during_a_load_releases_the_claim_then_ends_the_process_by_it(
    tmp_path: Path, sig
) -> None:
    status, said, work, out = _signalled_run(tmp_path, sig)
    assert status == -sig, said  # the process ends by that signal, not exit 1 or SIGINT
    assert not (out / "result").exists()
    calls = json.loads((out / "calls.json").read_text())
    assert calls[-1] == ["release", "c-1"], said
    assert "released c-1" in said
    (record,) = work.rglob("run-vivado-1.json")
    name = signal.Signals(sig).name
    assert json.loads(record.read_text())["error"] == f"Signalled: signal {name}"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_second_signal_during_the_release_does_not_stop_it(tmp_path: Path, sig) -> None:
    status, said, _, out = _signalled_run(tmp_path, sig, "slow-release")
    assert (out / "release-done").exists(), said
    assert "released c-1" in said and "WARNING" not in said, said
    assert status == -sig, said


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_second_signal_before_the_release_starts_does_not_stop_it(tmp_path: Path, sig) -> None:
    # The second SIGTERM lands as the finally reads `broker.held`: from the first signal on,
    # later ones are only recorded, so the release still runs.
    status, said, _, out = _signalled_run(tmp_path, sig, "held-getter")
    assert (out / "sent2").exists(), said
    calls = json.loads((out / "calls.json").read_text())
    assert calls[-1] == ["release", "c-1"], said
    assert "released c-1" in said and "WARNING" not in said, said
    assert "ignored after the first signal, until the claim was settled: SIGTERM" in said
    assert status == -sig, said  # the first signal, not the second


def test_a_signal_while_claiming_is_the_warning_then_the_signal(script, run_env, capfd) -> None:
    def call(args):
        raise script.Signalled(signal.SIGTERM)

    with pytest.raises(script.Signalled):
        script._claimed_run(run_env.args, script.Broker(call), None, None, [], {}, 5, "p")
    out = capfd.readouterr()
    assert "*** WARNING: the state of the claim of ps1:pi3 is unknown" in out.out
    assert script.CLAIMS_COMMAND in out.out


def test_a_claim_is_released_even_when_stopped_right_after_the_broker_answered(
    script, run_env, monkeypatch
) -> None:
    class Late:  # formatting the claim's expiry: the first thing after `claim` returns
        def __format__(self, spec):
            raise KeyboardInterrupt

    def parsed(doc, claim_id, board):
        return script.Claim(claim_id, board, Late())

    monkeypatch.setattr(broker, "_parsed", parsed)
    cli = FakeCli(script)
    with pytest.raises(KeyboardInterrupt):
        _run(script, run_env, cli)
    assert cli.released == ["c-1"] and run_env.calls == []


@pytest.mark.parametrize(
    "broker",
    [("sh", "-c", "kill -TERM $$", "sh"), ("sh", "-c", "exec sleep 30", "sh")],
    ids=["killed", "timed-out"],
)
def test_a_broker_command_that_ends_unanswered_leaves_the_claim_unknown(
    script, run_env, monkeypatch, capfd, broker
) -> None:
    monkeypatch.setattr(broker_mod, "BROKER", broker)
    monkeypatch.setattr(broker_mod, "BROKER_TIMEOUT_S", 0.5)
    with pytest.raises(script.ClaimStateUnknown, match="killed by SIGTERM|did not end"):
        script.Broker().claim("ps1:pi3", "p", 30)
    assert script._cmd_run(run_env.args, script.Broker(), runner=object()) == 2
    out = capfd.readouterr()
    for stream in (out.out, out.err):
        assert "*** WARNING: the state of the claim of ps1:pi3 is unknown" in stream
        assert script.CLAIMS_COMMAND in stream
    assert "no claim of" not in out.out and run_env.calls == []


@pytest.fixture
def session_env(script, tmp_path: Path, monkeypatch):
    """The real `run_one` over a fake session: `checks` stands for run_checks, `close` is
    raised as the session ends, `gamepad` stands for gamepad_check."""
    monkeypatch.setattr(script, "WORK", tmp_path / "work")
    env = SimpleNamespace(checks=lambda: "the verdicts", close=None, gamepad=None)

    @contextlib.contextmanager
    def demo_session(built, board, runner):
        yield SimpleNamespace(received=bytearray(b"demo ok\r\n"))
        if env.close is not None:
            raise env.close

    def run_checks(console, built, ref, out):
        out.mkdir(parents=True, exist_ok=True)
        return env.checks()

    monkeypatch.setattr(script.hw, "demo_session", demo_session)
    monkeypatch.setattr(script.demo_console, "run_checks", run_checks)
    monkeypatch.setattr(script, "gamepad_check", lambda console, result, out, w: env.gamepad())
    monkeypatch.setattr(
        script,
        "_load_doc",
        lambda built, result, extra, *rest: {"result": result, "gamepad": extra},
    )
    env.run = lambda pid: script.run_one(
        hw.Board("h", 1, UART), object(), pid, "vivado", 1, script.Prepared(_built(), None)
    )
    return env


PLAIN = "tt07/tt_um_tinytapeout_dvd_screensaver"


def test_run_one_keeps_the_verdicts_when_the_session_fails_to_end(script, session_env) -> None:
    session_env.close = hw.RunError("our console relay (pid 4242) did not exit")
    with pytest.raises(script.AfterLoadError) as e:
        session_env.run(PLAIN)
    doc = json.loads((script.work_dir(PLAIN) / "run-vivado-1.json").read_text())
    assert doc == e.value.doc
    assert doc["result"] == "the verdicts"
    assert doc["after_load_error"] == "RunError: our console relay (pid 4242) did not exit"
    log = script.work_dir(PLAIN) / "run-vivado-1" / demo_console.LOG_NAME
    assert log.read_bytes() == b"demo ok\r\n"


def test_run_one_raises_a_failure_of_the_checks_themselves(script, session_env) -> None:
    def checks():
        raise demo_console.ConsoleError("no demo line")

    session_env.checks = checks
    with pytest.raises(demo_console.ConsoleError, match="no demo line"):
        session_env.run(PLAIN)
    assert not (script.work_dir(PLAIN) / "run-vivado-1.json").exists()  # _run_claimed writes it
    log = script.work_dir(PLAIN) / "run-vivado-1" / demo_console.LOG_NAME
    assert log.read_bytes() == b"demo ok\r\n"  # the console's bytes are kept all the same


def test_run_one_keeps_the_verdicts_when_the_gamepad_check_raises(script, session_env) -> None:
    def gamepad():
        raise demo_console.ConsoleError("state: no reply")

    session_env.gamepad = gamepad
    doc = session_env.run(script.GAMEPAD)
    assert doc["result"] == "the verdicts"
    assert doc["gamepad"] == {"error": "the gamepad check failed: ConsoleError: state: no reply"}
    assert not script.gamepad_ok(doc["gamepad"])
    assert json.loads((script.work_dir(script.GAMEPAD) / "run-vivado-1.json").read_text()) == doc
