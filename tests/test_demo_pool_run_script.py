# SPDX-License-Identifier: Apache-2.0
"""`scripts/demo_pool_run.py`: its PNG reader, the pixel difference and the gamepad check,
without a board."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from tt_harness.host import demo_console, readback
from tt_harness.host.readback import Picture

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "demo_pool_run.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("demo_pool_run_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


class _Console:
    """What `gamepad_check` asks of the console, with the firmware's time moving on."""

    def __init__(self, release_ms: int, pictures: list[Picture]) -> None:
        self.received = bytearray(f"state t_ms={release_ms} rst_n=1 source=enable\r\n".encode())
        self.t_ms = release_ms
        self.pictures = pictures
        self.commands: list[str] = []

    def state(self, timeout_s: float):
        self.t_ms += 6000
        self.commands.append(f"state {self.t_ms}")
        fields = dict.fromkeys(demo_console.SlotState.__dataclass_fields__, 0)
        return demo_console.SlotState(**{**fields, "t_ms": self.t_ms})

    def fb(self, timeout_s: float) -> Picture:
        self.commands.append("fb")
        return self.pictures.pop(0)

    def press(self, controllers, ms, timeout_s):
        self.commands.append(f"press {controllers} {ms}")
        return demo_console.Press(gamepad=1, ms=ms, until_ms=self.t_ms + ms)


def test_the_gamepad_check_waits_for_the_step_then_presses(
    script, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(script.time, "sleep", lambda s: None)
    first = _picture()
    step = _picture(lit=(1,))
    press = _picture(lit=(1, 30))
    result = SimpleNamespace(
        framebuffer=readback.write_png(first, tmp_path / "framebuffer.png"),
        boot=SimpleNamespace(fb_width=8, fb_height=4),
    )
    console = _Console(1000, [step, press])
    doc = script.gamepad_check(console, result, tmp_path)
    # Not before the step holding `a` (15 s after the release) has begun.
    assert console.commands[:3] == ["state 7000", "state 13000", "state 19000"]
    assert console.commands[3:] == [
        "fb",
        f"press {script.PRESS} {script.PRESS_MS}",
        "fb",
        "state 25000",
    ]
    assert doc["release_ms"] == 1000
    assert doc["step"]["changed_from_first_fb"]["pixels"] == 1
    assert doc["press"]["changed_from_step_fb"] == {
        "pixels": 1,
        "box": {"x0": 6, "x1": 6, "y0": 3, "y1": 3},
    }
    assert script.read_png(tmp_path / "framebuffer-press-start.png") == press


def test_a_console_without_one_release_line_is_an_error(script, tmp_path: Path) -> None:
    console = _Console(1000, [])
    console.received = bytearray(bytes(console.received) * 2)
    with pytest.raises(demo_console.ConsoleError, match="one runner release"):
        script.gamepad_check(console, SimpleNamespace(framebuffer=None), tmp_path)


def test_the_twice_designs_are_pool_designs(script) -> None:
    assert set(script.TWICE) <= set(script.pool.POOL)
    assert script.GAMEPAD in script.pool.POOL
