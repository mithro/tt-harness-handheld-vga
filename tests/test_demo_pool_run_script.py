# SPDX-License-Identifier: Apache-2.0
"""`scripts/demo_pool_run.py` without a board: its PNG reader, the pixel difference, the
gamepad check and its windows, the run's plan, its claim of the board through a fake broker,
its stops and its exit status."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from board_fakes import UART

from tt_harness.host import demo_console, readback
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


def test_the_claim_is_sized_from_the_plan(script) -> None:
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    plain = script.load_estimate_s("tt07/tt_um_tinytapeout_dvd_screensaver")
    gamepad = script.load_estimate_s(script.GAMEPAD)
    assert gamepad > plain + 15  # it waits 15 s for the step and reads back twice more
    total = 18 * plain + 2 * gamepad
    assert script.claim_minutes(plan) == -(-total * script.CLAIM_MARGIN // 60)
    assert script.claim_minutes(plan) <= script.CLAIM_MAX_MIN


def test_the_broker_is_reached_only_through_its_cli(script) -> None:
    assert script.BROKER == (
        "uvx",
        "--refresh",
        "--from",
        "fpgas-online-mcp@latest",
        "fpgas-online",
    )


class FakeBroker:
    def __init__(self, fail: Exception | None = None, minutes_left: float = 120) -> None:
        self.fail = fail
        self.minutes_left = minutes_left
        self.claimed: list[tuple] = []
        self.released: list[str] = []

    def claim(self, board, purpose, minutes):
        if self.fail:
            raise self.fail
        self.claimed.append((board, purpose, minutes))
        expires = datetime.now(UTC) + timedelta(minutes=self.minutes_left)
        return SimpleNamespace(
            claim_id="c-1",
            board=board,
            expires=expires,
            left_s=lambda: (expires - datetime.now(UTC)).total_seconds(),
        )

    def release(self, claim_id):
        self.released.append(claim_id)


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
    """`_cmd_run` with no board: the builds exist, loads are `loads(pid, tc, k)`."""
    monkeypatch.setattr(script, "WORK", tmp_path / "work")
    monkeypatch.setattr(script, "existing_build", lambda pid, tc: None)
    calls: list[tuple] = []
    env = SimpleNamespace(calls=calls, loads=lambda pid, tc, k: _ok_doc(pid))

    def run_one(board, runner, pid, tc, k):
        calls.append((pid, tc, k))
        return env.loads(pid, tc, k)

    monkeypatch.setattr(script, "run_one", run_one)
    env.args = SimpleNamespace(
        board_id="ps1:pi3",
        host="ps1.fpgas.online",
        port=10322,
        uart=UART,
        user="pi",
        known_hosts=None,
        toolchain=["vivado", "openxc7"],
        ids=[],
    )
    return env


def test_a_run_claims_then_loads_the_plan_and_releases(script, run_env) -> None:
    broker = FakeBroker()
    assert script._cmd_run(run_env.args, broker) == 0
    plan = script.run_plan(list(script.pool.POOL), ["vivado", "openxc7"])
    assert run_env.calls == plan
    assert broker.claimed == [
        ("ps1:pi3", "tt-harness pool run, 20 loads", script.claim_minutes(plan))
    ]
    assert broker.released == ["c-1"]


def test_no_claim_means_no_load(script, run_env) -> None:
    broker = FakeBroker(fail=script.BrokerError("the board is in use"))
    assert script._cmd_run(run_env.args, broker) == 2
    assert run_env.calls == [] and broker.released == []


def test_a_busy_board_stops_the_run_writes_the_error_and_releases(script, run_env) -> None:
    def loads(pid, tc, k):
        if len(run_env.calls) == 3:
            raise hw.BoardBusy(hw.Board("h", 1, UART), ("terminal /dev/pts/2 was active 5 s ago",))
        return _ok_doc(pid)

    run_env.loads = loads
    broker = FakeBroker()
    assert script._cmd_run(run_env.args, broker) == 2
    assert len(run_env.calls) == 3 and broker.released == ["c-1"]
    pid, tc, k = run_env.calls[-1]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert doc == {"id": pid, "error": "board busy: terminal /dev/pts/2 was active 5 s ago"}


def test_a_failed_load_writes_its_error_json_and_releases(script, run_env) -> None:
    def loads(pid, tc, k):
        raise hw.RunError("loading the bitstream failed with status 1: JTAG init failed")

    run_env.loads = loads
    broker = FakeBroker()
    assert script._cmd_run(run_env.args, broker) == 2
    pid, tc, k = run_env.calls[0]
    doc = json.loads((script.work_dir(pid) / f"run-{tc}-{k}.json").read_text())
    assert "JTAG init failed" in doc["error"] and broker.released == ["c-1"]


@pytest.mark.parametrize("raised", [RuntimeError("unexpected"), KeyboardInterrupt()])
def test_an_exception_or_ctrl_c_still_releases_the_claim(script, run_env, raised) -> None:
    def loads(pid, tc, k):
        raise raised

    run_env.loads = loads
    broker = FakeBroker()
    with pytest.raises(type(raised)):
        script._cmd_run(run_env.args, broker)
    assert broker.released == ["c-1"]


def test_a_load_the_claim_cannot_cover_is_not_started(script, run_env) -> None:
    broker = FakeBroker(minutes_left=1)
    assert script._cmd_run(run_env.args, broker) == 2
    assert run_env.calls == [] and broker.released == ["c-1"]
    pid = next(iter(script.pool.POOL))
    doc = json.loads((script.work_dir(pid) / "run-vivado-1.json").read_text())
    assert "the claim has" in doc["error"] and "this load needs about" in doc["error"]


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
        assert script._cmd_run(run_env.args, FakeBroker()) == 1


def test_a_claim_that_is_not_idle_is_released_and_refused(script) -> None:
    calls: list[list[str]] = []
    expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()

    def call(args):
        calls.append(args)
        if args[0] == "release":
            return {"released": args[1]}
        return {
            "claim_id": "c-9",
            "board": "ps1:pi3",
            "expires": expires,
            "in_use": {"verdict": "unknown"},
        }

    with pytest.raises(script.BrokerError, match="'unknown'"):
        script.Broker(call).claim("ps1:pi3", "p", 30)
    assert calls[-1] == ["release", "c-9"]
    assert calls[0] == ["claim", "ps1:pi3", "--purpose", "p", "--minutes", "30"]


def test_longmatch_with_no_read_back_records_why(script, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(script, "WORK", tmp_path)
    pid = "ttsky26a/tt_um_algofoogle_dottee"
    run_doc = {"id": pid, "framebuffer": {"png": None, "detail": "no usable framebuffer: x"}}
    script._write(script.work_dir(pid) / "run-vivado-1.json", run_doc)
    doc = script.long_match(pid, "vivado", 1)
    assert doc["error"] == "no read-back to match: no usable framebuffer: x"
