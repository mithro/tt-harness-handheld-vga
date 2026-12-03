# SPDX-License-Identifier: Apache-2.0
"""Build the demo bitstream of every pool design with both toolchains, and run each on the Arty.

    uv run python scripts/demo_pool_run.py build [--toolchain T ...] [ID ...]

`build` runs `tt-harness build-demo` (every gate of `tt_harness.demo_build`) for each design
of the first test pool (`tt_harness.pool.POOL`) and toolchain, one build at a time and with
at most 16 cores, with the design's `demo.json` from `tests/data/demo/pool/` and N of the boot
at-speed check from its shared reference. The bitstreams go to the default directory
`build/demo/arty-<toolchain>/<shuttle>/<macro>/`, where `run-demo` and `run` below find them
(a build whose identity is already recorded there is reused, not rebuilt:
`tt_harness.demo_build.reusable`). The command's stderr goes to
`work/demo-pool/<shuttle>/<macro>/build-<toolchain>.log` and what it reported to
`build-<toolchain>.json` beside it: the exit status, the time, and the build record
(`arty_demo.build.json`: timing per domain, crossings, resources, limitations, the input
drivers and the feedback). A failed build is a result; nothing is retried or relaxed.

It prints one line per build with the time remaining and the expected finish time.

    uv run python scripts/demo_pool_run.py run --board-id ps1:pi3 --known-hosts F \\
        [--toolchain T ...] [ID ...]

`--board-id` (the broker's name) is the only board input: its host, port and UART come from
`BOARDS`, and the board claimed is the board loaded. `run` first finds, once, every planned
build with the current identity (`demo_build.reusable`; it never builds, and a missing build
is an error before anything else) and its reference (`prepare`). The plan is every design on
every toolchain, twice for the two designs with asynchronous resets (`TWICE`, because a
check needs a new configuration): 20 loads for the whole pool. It then claims the board
through the fpgas.online broker (`BROKER`, its CLI) for the plan's estimate `CLAIM_MARGIN`
times over plus the last load's worst case (`claim_minutes`; the broker cannot extend a
claim), and refuses to start without an idle claim. Every claim the broker names is released
on every way out, an unusable answer, an exception or Ctrl-C included; one that cannot be
released, or a claim whose state is unknown, is a loud WARNING and exit status 2. SIGTERM
and SIGHUP stop the run like Ctrl-C; the process then ends by that signal. After SIGTERM, the
release follows session cleanup, which can take up to 316 s (`run.SESSION_CLOSE_WORST_S`),
and the release itself up to 300 s (`BROKER_TIMEOUT_S`, with further signals ignored), so a
supervisor's grace period must exceed 616 s. A load
whose worst case (`load_worst_s`, the sum of its time limits) the claim's time left does not
cover is not started: "claim too short".

Each load goes through `tt_harness.host.run.demo_session` (the board host's activity check
first: a busy board stops the whole run) and runs `tt_harness.host.demo_console.run_checks`
over its console: the boot report with the boot at-speed check, `seg`, `state`, the measured
`mode`, `atspeed N` (N the reference's `clocks`) and the framebuffer read-back with its
match. For `ttsky25a/tt_um_gamepad_pmod_demo` the same load goes on (`gamepad_check`): it
waits until the demo.json step holding `a` has started (the times from the design's
demo.json, `step_window`), reads the framebuffer again, then holds `start` with the console's
`press` and reads it once more, and records which pixels changed each time; each read must
lie in its window by the firmware's clock, or the check records the error. Everything goes
to `work/demo-pool/<shuttle>/<macro>/run-<toolchain>-<k>/` (`console.log`, the PNGs) and
`run-<toolchain>-<k>.json` beside it. The exit status is 0 only when every load passed every
verdict (`load_ok`), 1 when one did not, 2 when the run stopped.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import math
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tt_harness import cli, demo_build, manifest, pool, verdict
from tt_harness.boards import arty_demo
from tt_harness.core.stimulus import RESET_CLOCKS
from tt_harness.demo.validate import gamepad_bits
from tt_harness.host import demo_console, readback
from tt_harness.host import run as hw
from tt_harness.host.readback import BlockError, Picture
from tt_harness.tools import REPO

BOARD = "arty"
WORK = REPO / "work" / "demo-pool"
DEMOS = REPO / "tests" / "data" / "demo" / "pool"
JOBS = 16
# Seconds, for the first estimate only (Task 8's demo builds); later ones use what was measured.
FIRST_GUESS_S = {"vivado": 1250.0, "openxc7": 1650.0}


def demo_json(project_id: str) -> Path:
    shuttle, macro = project_id.split("/")
    return DEMOS / f"{shuttle}-{macro}.json"


def build_dir(project_id: str, toolchain: str) -> Path:
    shuttle, macro = project_id.split("/")
    return REPO / "build" / "demo" / f"{BOARD}-{toolchain}" / shuttle / macro


def work_dir(project_id: str) -> Path:
    return WORK / project_id


def _write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")


def _eta(done_s: dict[str, list[float]], left: list[str]) -> float:
    total = 0.0
    for toolchain in left:
        seen = done_s.get(toolchain)
        total += sum(seen) / len(seen) if seen else FIRST_GUESS_S[toolchain]
    return total


def _progress(what: str, left_s: float) -> None:
    finish = datetime.now() + timedelta(seconds=left_s)
    print(
        f"{datetime.now():%H:%M:%S} {what}; about {left_s / 60:.0f} min left, "
        f"finish about {finish:%H:%M}",
        flush=True,
    )


def build_one(project_id: str, toolchain: str) -> dict:
    """`tt-harness build-demo` for one design and toolchain; what it reported."""
    out = build_dir(project_id, toolchain)
    log = work_dir(project_id) / f"build-{toolchain}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "tt_harness.cli",
        "build-demo",
        project_id,
        "--demo",
        str(demo_json(project_id)),
        "--board",
        BOARD,
        "--toolchain",
        toolchain,
        "--jobs",
        str(JOBS),
        "--out-dir",
        str(out),
    ]
    began = time.monotonic()
    with log.open("w") as f:
        done = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, check=False)
    seconds = round(time.monotonic() - began, 1)
    record_file = demo_build.record_path(out)
    record = None
    if done.returncode == 0 and record_file.is_file():
        record = json.loads(record_file.read_text())
    text = log.read_text()
    doc = {
        "id": project_id,
        "toolchain": toolchain,
        "command": cmd[2:],
        "returncode": done.returncode,
        "seconds": seconds,
        "reused": f"build-demo: {project_id}: reusing " in text,
        "log": str(log),
        "build_log": str(out / demo_build.LOG_NAME),
        "bitstream": str(out / f"{demo_build.arty_demo.TOP}.bit") if record else None,
        "record": record,
        "error": None if done.returncode == 0 else text.strip().splitlines()[-1:],
    }
    _write(work_dir(project_id) / f"build-{toolchain}.json", doc)
    return doc


def _cmd_build(args: argparse.Namespace) -> int:
    ids = args.ids or list(pool.POOL)
    todo = [(pid, tc) for tc in args.toolchain for pid in ids]
    done_s: dict[str, list[float]] = {}
    worst = 0
    _progress(f"{len(todo)} builds to do", _eta(done_s, [tc for _, tc in todo]))
    for i, (pid, toolchain) in enumerate(todo):
        print(f"{datetime.now():%H:%M:%S} build {i + 1}/{len(todo)}: {pid} {toolchain}", flush=True)
        doc = build_one(pid, toolchain)
        if not doc["reused"]:
            done_s.setdefault(toolchain, []).append(doc["seconds"])
        status = "ok" if doc["returncode"] == 0 else f"FAILED ({doc['error']})"
        reused = " (reused)" if doc["reused"] else ""
        _progress(
            f"build {i + 1}/{len(todo)} {pid} {toolchain}: {status}{reused} in {doc['seconds']} s",
            _eta(done_s, [tc for _, tc in todo[i + 1 :]]),
        )
        worst = max(worst, 0 if doc["returncode"] == 0 else 1)
    return worst


# run ------------------------------------------------------------------------------------------

# The designs with an asynchronous reset in their own sources (`always @(... or negedge
# rst_n)`), loaded twice per toolchain.
TWICE = ("ttihp26a/tt_um_urish_rings", "ttsky26a/tt_um_algofoogle_dottee")
GAMEPAD = "ttsky25a/tt_um_gamepad_pmod_demo"
STEP_BUTTONS = (("a",),)  # the demo.json step whose picture is read back
STEP_SETTLE_MS = 500  # read it this long after that step started
PRESS = (("start",),)
PRESS_MS = 20_000
_RELEASE = re.compile(rb"^state t_ms=(\d+) rst_n=1 source=enable\r?$", re.MULTILINE)


def read_png(path: Path) -> Picture:
    """A PNG `readback.write_png` wrote, back as the picture it came from."""
    data = Path(path).read_bytes()
    pos, idat, size = 8, b"", None
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        tag, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        if tag == b"IHDR":
            size = struct.unpack(">II", body[:8])
        elif tag == b"IDAT":
            idat += body
        pos += 12 + length
    width, height = size
    raw = zlib.decompress(idat)
    index = {readback.CHANNEL[c]: c for c in range(4)}
    pixels = bytearray()
    stride = 1 + 3 * width
    for y in range(height):
        row = raw[y * stride : (y + 1) * stride]
        if row[0] != 0:
            raise ValueError(f"{path}: row {y} has PNG filter {row[0]}, not 0")
        for x in range(width):
            r, g, b = row[1 + 3 * x : 4 + 3 * x]
            pixels.append(index[r] << 4 | index[g] << 2 | index[b])
    return Picture(width, height, bytes(pixels))


def changed(a: Picture, b: Picture) -> dict:
    """Which pixels differ between two pictures of one size: how many, and their bounding box."""
    xs, ys = [], []
    for i, (p, q) in enumerate(zip(a.pixels, b.pixels, strict=True)):
        if p != q:
            xs.append(i % a.width)
            ys.append(i // a.width)
    box = None if not xs else {"x0": min(xs), "x1": max(xs), "y0": min(ys), "y1": max(ys)}
    return {"pixels": len(xs), "box": box}


@dataclass(frozen=True)
class StepWindow:
    """When the demo.json step holding `STEP_BUTTONS` holds, in ms after the release."""

    start_ms: int  # the step's report is sent
    end_ms: int  # the next gamepad report, or the end of the pass (rst_n 0, the report again)


def step_window(demo: dict) -> StepWindow:
    """`StepWindow` from the gamepad design's demo.json, as the firmware's runner plays it
    (`firmware/runner.c`): one entry (no duration timer), its steps from the release; a
    `wait_ms` waits; past the last step the pass ends with a reset."""
    projects = demo["projects"]
    if len(projects) != 1:
        raise ValueError(f"the gamepad check needs one demo.json entry, not {len(projects)}")
    t, reports = 0, []
    for step in projects[0]["steps"]:
        if "wait_ms" in step:
            t += step["wait_ms"]
        elif "gamepad" in step:
            controllers = tuple(tuple(c["buttons"]) for c in step["gamepad"])
            reports.append((t, gamepad_bits(controllers)))
    want = gamepad_bits(STEP_BUTTONS)
    for i, (at, word) in enumerate(reports):
        if word == want:
            end = reports[i + 1][0] if i + 1 < len(reports) else t
            if end - at <= STEP_SETTLE_MS:
                raise ValueError(f"the step holding {STEP_BUTTONS} lasts {end - at} ms")
            return StepWindow(at, end)
    raise ValueError(f"no demo.json gamepad step holds exactly {STEP_BUTTONS}")


def gamepad_check(console: demo_console.Console, result, out: Path, window: StepWindow) -> dict:
    """On the gamepad design's load, after `run_checks`: the scripted step and a console
    press, each read back and compared with the picture before it.

    Each read must lie in its window, by the firmware's time (`state t_ms`, asked right after
    the read): the first (run_checks') before the step starts; the step's after it started
    and before it ends; the press's before both the press's release (`until_ms`) and the
    step's end, when the runner writes its own report again (a console press replaces the
    whole gamepad word until then: `firmware/main.c` `cmd_press`, `press_release`). A read
    outside its window, or one that could not be made, is the recorded `error`, and no
    difference is computed from it."""
    doc: dict = {"error": None}

    def failed(why: str) -> dict:
        doc["error"] = why
        return doc

    found = _RELEASE.findall(bytes(console.received))
    if len(found) != 1:
        return failed(f"expected one runner release line, found {found!r}")
    release_ms = int(found[0])
    start_ms, end_ms = release_ms + window.start_ms, release_ms + window.end_ms
    doc.update(release_ms=release_ms, step_start_ms=start_ms, step_end_ms=end_ms)
    if result.framebuffer is None:
        return failed(f"no first read-back: {result.framebuffer_match.verdict.detail}")
    before = read_png(result.framebuffer)
    first_ms = console.state(demo_console.COMMAND_TIMEOUT_S).t_ms
    doc["first"] = {"done_by_ms": first_ms}
    if first_ms >= start_ms:
        return failed(
            f"the first read-back finished by t_ms={first_ms}, not before the step holding "
            f"{STEP_BUTTONS} started at t_ms={start_ms}"
        )
    target_ms = start_ms + STEP_SETTLE_MS
    # The firmware's time runs with the wall's: the wait is bounded by the time left to the
    # step and one command's slack (`gamepad_worst_s`), even if that time stopped.
    wait_s = (target_ms - first_ms) / MS_PER_S + demo_console.COMMAND_TIMEOUT_S
    give_up = time.monotonic() + wait_s
    while (state := console.state(demo_console.COMMAND_TIMEOUT_S)).t_ms < target_ms:
        if time.monotonic() >= give_up:
            return failed(
                f"the firmware's time reached only t_ms={state.t_ms}, not the step's "
                f"t_ms={target_ms}, in the {wait_s:.0f} s waited"
            )
        time.sleep(GAMEPAD_POLL_S)
    doc["step"] = {"state": dataclasses.asdict(state)}
    fb_timeout = demo_console.fb_timeout_s(result.boot.fb_width, result.boot.fb_height)
    try:
        held = console.fb(fb_timeout)
    except (demo_console.ConsoleError, BlockError) as e:
        return failed(f"the step's read-back failed: {e}")
    held_ms = console.state(demo_console.COMMAND_TIMEOUT_S).t_ms
    doc["step"].update(
        done_by_ms=held_ms, png=str(readback.write_png(held, out / "framebuffer-step-a.png"))
    )
    if held_ms >= end_ms:
        return failed(
            f"the step's read-back finished by t_ms={held_ms}, after the step ended at "
            f"t_ms={end_ms}"
        )
    press = console.press(PRESS, PRESS_MS, demo_console.COMMAND_TIMEOUT_S)
    doc["press"] = dataclasses.asdict(press)
    try:
        pressed = console.fb(fb_timeout)
    except (demo_console.ConsoleError, BlockError) as e:
        return failed(f"the press's read-back failed: {e}")
    pressed_ms = console.state(demo_console.COMMAND_TIMEOUT_S).t_ms
    doc["press"].update(
        done_by_ms=pressed_ms,
        png=str(readback.write_png(pressed, out / "framebuffer-press-start.png")),
    )
    limit = min(press.until_ms, end_ms)
    if pressed_ms >= limit:
        return failed(
            f"the press's read-back finished by t_ms={pressed_ms}, after the press held "
            f"(until t_ms={press.until_ms}, the step's end t_ms={end_ms})"
        )
    if not before.width == held.width == pressed.width or not (
        before.height == held.height == pressed.height
    ):
        return failed("the three read-backs are not all one size")
    doc["step"]["changed_from_first_fb"] = changed(before, held)
    doc["press"]["changed_from_step_fb"] = changed(held, pressed)
    return doc


GAMEPAD_POLL_S = 0.5  # between two `state`s while waiting for the step
MS_PER_S = 1000  # the firmware counts its time in ms


def gamepad_worst_s(window: StepWindow, fb_size: tuple[int, int] = arty_demo.FB_SIZE) -> float:
    """The longest `gamepad_check` can take: the first `state`; the wait for the step (its
    start and settling, measured from the release, plus the wait's slack of one command, a
    last pause and a last `state`); then the read-back, a `state`, the press, the read-back
    and a `state`."""
    c = demo_console.COMMAND_TIMEOUT_S
    fb = demo_console.fb_timeout_s(*fb_size)
    wait = (window.start_ms + STEP_SETTLE_MS) / 1000 + c + GAMEPAD_POLL_S + c
    return c + wait + fb + c + c + fb + c


def gamepad_ok(doc: dict | None) -> bool:
    """No gamepad check, or one whose reads all lay in their windows and each changed the
    picture."""
    if doc is None:
        return True
    return (
        doc["error"] is None
        and doc["step"]["changed_from_first_fb"]["pixels"] > 0
        and doc["press"]["changed_from_step_fb"]["pixels"] > 0
    )


def _reference(project_id: str) -> verdict.Reference:
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    project = manifest.get(manifest.load(manifest.default_videos_repo()), project_id)
    verdict.check_matches(ref, project, RESET_CLOCKS)
    return ref


@dataclass(frozen=True)
class Prepared:
    """What one planned load needs, found before the claim: the build with the current
    identity, and the reference (no tool is asked its version while the board is held)."""

    built: demo_build.DemoBuildResult
    ref: verdict.Reference


def prepare(plan: list[tuple[str, str, int]]) -> dict[tuple[str, str], Prepared]:
    """Each planned design and toolchain's build and reference, once."""
    out: dict[tuple[str, str], Prepared] = {}
    for pid, tc, _ in plan:
        if (pid, tc) not in out:
            out[pid, tc] = Prepared(existing_build(pid, tc), _reference(pid))
    return out


def existing_build(project_id: str, toolchain: str) -> demo_build.DemoBuildResult:
    """The build in the default directory, only if it has the current identity."""
    sources = pool.load_sources(project_id)
    text = demo_json(project_id).read_bytes()
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    identity = demo_build.build_identity(
        sources.project, sources, text, BOARD, toolchain, ref.clocks, jobs=JOBS
    )
    found = demo_build.reusable(build_dir(project_id, toolchain), identity)
    if found is None:
        raise RuntimeError(
            f"{project_id} {toolchain}: no build with the current identity in "
            f"{build_dir(project_id, toolchain)}; run `build` first (run never builds)"
        )
    return found


class AfterLoadError(RuntimeError):
    """The load's checks ran, but its session did not end cleanly (our relay did not exit):
    `doc` is the load's JSON, verdicts kept, with the error beside them; the run stops."""

    def __init__(self, doc: dict, error: Exception) -> None:
        super().__init__(f"after the checks: {type(error).__name__}: {error}")
        self.doc = doc


def run_one(
    board: hw.Board,
    runner: hw.Runner,
    project_id: str,
    toolchain: str,
    k: int,
    prepared: Prepared,
) -> dict:
    built, ref = prepared.built, prepared.ref
    window = (
        step_window(json.loads(demo_json(project_id).read_text()))
        if (project_id == GAMEPAD)
        else None
    )
    out = work_dir(project_id) / f"run-{toolchain}-{k}"
    started = datetime.now(UTC).isoformat(timespec="seconds")
    began = time.monotonic()
    extra = None
    result = None
    checked = False  # the checks ran to the end: a later failure is the session's end
    after = None
    try:
        with hw.demo_session(built, board, runner) as console:
            try:
                result = demo_console.run_checks(console, built, ref, out)
                if window is not None:
                    try:
                        extra = gamepad_check(console, result, out, window)
                    except Exception as e:  # noqa: BLE001 (recorded; run_checks' verdicts kept)
                        extra = {"error": f"the gamepad check failed: {type(e).__name__}: {e}"}
            finally:
                (out / demo_console.LOG_NAME).write_bytes(bytes(console.received))
            checked = True
    except Exception as e:
        if not checked:
            raise
        after = e  # our relay did not exit, after the checks: keep their verdicts
    doc = _load_doc(built, result, extra, board, toolchain, k, started, began)
    if after is not None:
        doc["after_load_error"] = f"{type(after).__name__}: {after}"
    _write(work_dir(project_id) / f"run-{toolchain}-{k}.json", doc)
    if after is not None:
        raise AfterLoadError(doc, after)
    return doc


def _load_doc(built, result, extra, board, toolchain, k, started, began) -> dict:
    record = json.loads(demo_build.record_path(built.bitstream.parent).read_text())
    return {
        **cli.demo_doc(result),
        "run": {
            "toolchain": toolchain,
            "load": k,
            "started_utc": started,
            "seconds": round(time.monotonic() - began, 1),
            "host": board.host,
            "port": board.port,
            "uart": board.uart,
            "bitstream": str(built.bitstream),
            "bitstream_sha256": record["bitstream_sha256"],
            "prescreen_flagged": built.prescreen_flagged,
            "achieved_clock_hz": [
                built.achieved_clock_hz.numerator,
                built.achieved_clock_hz.denominator,
            ],
        },
        "gamepad": extra,
    }


# The board's claim, through the fpgas.online broker's CLI (the one way this script reaches
# the broker). `claim` refuses a board whose in-use check is not "idle" ("in use", or
# "unknown"), and so does this script.
BROKER = ("uvx", "--refresh", "--from", "fpgas-online-mcp@latest", "fpgas-online")
BROKER_TIMEOUT_S = 300.0
CLAIM_MAX_MIN = 240  # the broker's limit
CLAIM_MARGIN = 1.5  # the claim covers the plan's estimate this many times over
# Estimates of one load, wall time: ssh, the upload of the bitstream and script,
# openFPGALoader, the removal and the relay's exit (LOAD_OVERHEAD_S); the boot report with
# its at-speed check (demo_console.BOOT_TIMEOUT_S, a limit, taken whole); the commands; the
# framebuffer, 320x240 at the console's baud. The gamepad load adds its wait for the step
# and two more read-backs.
LOAD_OVERHEAD_S = 60.0
FB_READ_S = (320 * 240 + 64) * 10 / demo_console.BAUD + demo_console.FB_FRAME_WAIT_S
COMMANDS_S = 4 * demo_console.COMMAND_TIMEOUT_S


# The boards this script loads, by the broker's name: the one input (`run --board-id`), from
# which the host, port and UART follow. The broker gives none of them (its `status` and
# `boards` answers carry the id, condition and in-use verdict only), so they are here, in one
# place (docs/arty-boards.md: ps1 pi3, port 10322, the Arty with USB serial 210319A43AD3).
BOARDS = {
    "ps1:pi3": hw.Board(
        host="ps1.fpgas.online",
        port=10322,
        uart="/dev/serial/by-id/usb-Digilent_Digilent_USB_Device_210319A43AD3-if01-port0",
    ),
}
CLAIMS_COMMAND = " ".join((*BROKER, "claims"))


class BrokerError(RuntimeError):
    """The broker refused or failed, and no claim of ours is held."""


class ClaimNotReleased(BrokerError):
    """A claim we hold (`claim_id`) could not be released: it is still held."""

    def __init__(self, claim_id: str, why: object) -> None:
        super().__init__(f"the claim {claim_id} was not released: {why}")
        self.claim_id = claim_id
        self.why = why


class ClaimStateUnknown(BrokerError):
    """The broker may or may not hold a claim for us, and its claim_id is not known."""


class BrokerUnanswered(BrokerError):
    """The broker command ended without an answer: killed by a signal, or stopped at
    `BROKER_TIMEOUT_S`. What it did is not known (a claim may have been made)."""


@dataclass(frozen=True)
class Claim:
    claim_id: str
    board: str
    expires: datetime  # UTC

    def left_s(self) -> float:
        return (self.expires - datetime.now(UTC)).total_seconds()


def broker_cli(args: list[str]) -> dict:
    """One broker command (`BROKER` + `args` + `--json`), its JSON answer; `BrokerError`
    when it fails (its own message, capped)."""
    try:
        done = subprocess.run(
            [*BROKER, *args, "--json"],
            capture_output=True,
            text=True,
            timeout=BROKER_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise BrokerUnanswered(f"the broker command {args[0]} did not end: {e}") from e
    except OSError as e:
        raise BrokerError(f"the broker command {args[0]} could not run: {e}") from e
    if done.returncode < 0:
        name = signal.Signals(-done.returncode).name
        raise BrokerUnanswered(f"the broker command {args[0]} was killed by {name}")
    if done.returncode != 0:
        said = " ".join(done.stderr.split())[-400:]
        raise BrokerError(f"the broker refused {args[0]} (status {done.returncode}): {said}")
    try:
        return json.loads(done.stdout)
    except ValueError as e:
        raise BrokerError(f"the broker's answer to {args[0]} is not JSON: {e}") from e


def _capped(doc: object) -> str:
    return repr(doc)[:400]


class Broker:
    """Claims and releases a board through `call` (`broker_cli`; a fake in the tests).

    Once the broker's answer names a claim_id, that claim is ours, and `held` names it
    until it is released: `claim` releases it itself on every way out but returning it (an
    unusable answer, a claim that is not idle or is of another board, Ctrl-C), and returns
    it still `held`, for the caller to release. A release that fails is `ClaimNotReleased`
    (and the claim is no longer `held`: it is the caller's WARNING). Without a claim_id (an
    answer without one, Ctrl-C while the broker was claiming, a broker command killed by a
    signal or stopped at its time limit) the state is `ClaimStateUnknown`."""

    def __init__(self, call=broker_cli) -> None:
        self._call = call
        self.held: str | None = None

    def claim(self, board: str, purpose: str, minutes: int) -> Claim:
        try:
            doc = self._call(["claim", board, "--purpose", purpose, "--minutes", str(minutes)])
            self.held = _claim_id(doc)
            if self.held is None:
                raise ClaimStateUnknown(
                    f"the broker's claim answer has no claim_id: {_capped(doc)}"
                )
            return _parsed(doc, self.held, board)  # still held: the caller releases it
        except BaseException as e:
            claim_id = self.held
            if claim_id is None:
                if isinstance(e, KeyboardInterrupt):  # its cause: a signal is raised again
                    raise ClaimStateUnknown("interrupted while the broker was claiming") from e
                if isinstance(e, BrokerUnanswered):
                    raise ClaimStateUnknown(str(e)) from e
                raise
            try:
                self.release(claim_id)
            except ClaimNotReleased as r:  # both: why it was released, and why that failed
                raise ClaimNotReleased(
                    claim_id, f"{r.why}; it was being released because {type(e).__name__}: {e}"
                ) from e
            raise

    def release(self, claim_id: str) -> None:
        """Release `claim_id`, with SIGTERM, SIGHUP and Ctrl-C ignored while the broker
        releases it (a second one would stop the release; it ends by `BROKER_TIMEOUT_S`)."""
        try:
            with _signals_held():
                self._call(["release", claim_id])
        except Exception as e:
            raise ClaimNotReleased(claim_id, f"{type(e).__name__}: {e}") from e
        except KeyboardInterrupt:
            raise ClaimNotReleased(claim_id, "interrupted while releasing") from None
        finally:
            if self.held == claim_id:
                self.held = None  # released, or the caller's WARNING


@contextlib.contextmanager
def _signals_held():
    """SIGTERM, SIGHUP and SIGINT ignored inside (on the main thread; elsewhere signals are
    not delivered anyway), their handlers put back after. The broker's process inherits the
    ignoring."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (*HELD_SIGNALS, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def _claim_id(doc: object) -> str | None:
    found = doc.get("claim_id") if isinstance(doc, dict) else None
    return found if isinstance(found, str) and found else None


def _parsed(doc: dict, claim_id: str, board: str) -> Claim:
    """The claim the broker's answer describes; `BrokerError` unless it is an idle `board`."""
    try:
        claim = Claim(
            claim_id, str(doc["board"]), datetime.fromisoformat(doc["expires"]).astimezone(UTC)
        )
        verdict = doc["in_use"]["verdict"]
    except (KeyError, TypeError, ValueError) as e:
        raise BrokerError(
            f"the broker's claim answer is unusable ({e!r}): {_capped(doc)}; released"
        ) from e
    if verdict != "idle" or claim.board != board:
        raise BrokerError(
            f"the claim of {board} is for {claim.board!r} with the in-use check "
            f"{verdict!r}, not an idle {board}; released"
        )
    return claim


def _warn(text: str) -> None:
    """A warning the operator must act on, on stdout and stderr."""
    line = f"*** WARNING: {text}"
    print(line, flush=True)
    print(line, file=sys.stderr, flush=True)


def run_plan(ids: list[str], toolchains: list[str]) -> list[tuple[str, str, int]]:
    """Every load: each design on each toolchain, twice for the designs of `TWICE`."""
    return [
        (pid, tc, k)
        for pid in ids
        for tc in toolchains
        for k in range(1, (2 if pid in TWICE else 1) + 1)
    ]


def load_estimate_s(project_id: str) -> float:
    """The estimate of one load of `project_id`, in seconds (see `LOAD_OVERHEAD_S`)."""
    s = LOAD_OVERHEAD_S + demo_console.BOOT_TIMEOUT_S + demo_console.MODE_WAIT_S
    s += COMMANDS_S + FB_READ_S
    if project_id == GAMEPAD:
        window = step_window(json.loads(demo_json(project_id).read_text()))
        s += window.start_ms / 1000 + 2 * FB_READ_S + COMMANDS_S
    return s


def load_worst_s(project_id: str, prepared: Prepared) -> float:
    """The longest one load of `project_id` can take: the sum of each part's own figure, kept
    beside the code that sets its time limits (the session's open and close:
    `run.SESSION_WORST_S`; the checks: `demo_console.checks_worst_s`; the gamepad check:
    `gamepad_worst_s`)."""
    s = hw.SESSION_WORST_S + demo_console.checks_worst_s(prepared.built, arty_demo.FB_SIZE)
    if project_id == GAMEPAD:
        s += gamepad_worst_s(step_window(json.loads(demo_json(project_id).read_text())))
    return s


def claim_minutes(plan: list[tuple[str, str, int]], prepared: dict) -> int:
    """The claim's length for `plan`: its estimate `CLAIM_MARGIN` times over, plus the last
    load's worst case, so that a run at the estimate still has that load's worst case left
    (the broker cannot extend a claim)."""
    estimate = sum(load_estimate_s(pid) for pid, _, _ in plan) * CLAIM_MARGIN
    pid, tc, _ = plan[-1]
    return math.ceil((estimate + load_worst_s(pid, prepared[pid, tc])) / 60)


def load_ok(doc: dict) -> bool:
    """The load's verdicts all passed: at-speed exact, the read-back exact, and the gamepad
    check (if any) in its windows with both changes seen."""
    return (
        doc["atspeed"]["verdict"] == "exact"
        and doc["framebuffer"]["verdict"] == "exact"
        and gamepad_ok(doc["gamepad"])
    )


def _cmd_run(
    args: argparse.Namespace, broker: Broker | None = None, runner: hw.Runner | None = None
) -> int:
    """Every load of the plan under one claim of `args.board_id`, on that board only,
    released on every way out. 0: every load passed; 1: some verdict did not; 2: the run
    stopped (board busy, the claim, a failure: the error is in that load's JSON)."""
    board = BOARDS.get(args.board_id)
    if board is None:
        print(f"{args.board_id} is not a board this script loads: {', '.join(sorted(BOARDS))}")
        return 2
    runner = runner or hw.SshRunner(board, known_hosts=args.known_hosts)
    broker = broker or Broker()
    plan = run_plan(args.ids or list(pool.POOL), args.toolchain)
    # Every build and reference is found before the claim: nothing is built, and no tool
    # is asked its version, while the board is held.
    prepared = prepare(plan)
    minutes = claim_minutes(plan, prepared)
    if minutes > CLAIM_MAX_MIN:
        print(f"the plan needs a claim of {minutes} min, over {CLAIM_MAX_MIN}: split it")
        return 2
    purpose = f"tt-harness pool run, {len(plan)} loads"
    # SIGTERM and SIGHUP end Python without its `finally` blocks: while a claim may be held
    # they are Ctrl-C instead (`Signalled`), so that the release (or its WARNING) always runs;
    # the process then ends by that signal, as it would have.
    old = {sig: signal.getsignal(sig) for sig in (*HELD_SIGNALS, signal.SIGINT)}
    for sig in HELD_SIGNALS:
        signal.signal(sig, _interrupted)
    signal.signal(signal.SIGINT, _ctrl_c)
    try:
        return _claimed_run(args, broker, board, runner, plan, prepared, minutes, purpose)
    except Signalled as e:
        stopped_by = e
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    _end_by(stopped_by)
    raise stopped_by  # not reached: the process has ended by the signal


HELD_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class Signalled(KeyboardInterrupt):
    """SIGTERM or SIGHUP (`signum`) while a claim may be held."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"signal {signal.Signals(signum).name}")
        self.signum = signum


LATER_SIGNALS: list[int] = []  # signals after the first, recorded and otherwise ignored


def _disarm() -> None:
    """From the first signal on, SIGTERM, SIGHUP and SIGINT are only recorded: none can cut
    the session's cleanup, the release or its WARNING short (`_cmd_run` puts the handlers
    back at the end)."""
    for sig in (*HELD_SIGNALS, signal.SIGINT):
        signal.signal(sig, _record)


def _record(signum: int, frame) -> None:
    LATER_SIGNALS.append(signum)


def _interrupted(signum: int, frame) -> None:
    _disarm()
    raise Signalled(signum)


def _ctrl_c(signum: int, frame) -> None:
    _disarm()
    raise KeyboardInterrupt


def _end_by(e: Signalled) -> None:
    """End this process by the signal that stopped the run (its exit status says so)."""
    if LATER_SIGNALS:
        later = ", ".join(signal.Signals(n).name for n in LATER_SIGNALS)
        print(f"ignored after the first signal, until the claim was settled: {later}")
    sys.stdout.flush()
    sys.stderr.flush()
    signal.signal(e.signum, signal.SIG_DFL)
    os.kill(os.getpid(), e.signum)


def _raise_signal(e: BaseException) -> None:
    """Raise the `Signalled` that caused `e`, if one did."""
    if isinstance(e.__cause__, Signalled):
        raise e.__cause__


def _hold_signals() -> None:
    """For the release: SIGTERM, SIGHUP and Ctrl-C are ignored, so that a second one cannot
    stop it (it ends by `BROKER_TIMEOUT_S`; the broker's process inherits the ignoring).
    `_cmd_run` puts the handlers back."""
    for sig in (*HELD_SIGNALS, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)


def _claimed_run(args, broker, board, runner, plan, prepared, minutes, purpose) -> int:
    """`_cmd_run` from the claim on: the claim (`broker.held` from the moment the broker
    names it) released on every way out, its failure a WARNING and exit status 2 (but for a
    signal, which is raised again); else what stopped the run is raised again."""
    released = False
    stopped: BaseException | None = None  # an exception or Ctrl-C, raised once released
    code = 2
    try:
        try:
            claim = broker.claim(args.board_id, purpose, minutes)
        except ClaimNotReleased as e:
            _warn(
                f"{e}. It is still held: release it with "
                f"`{' '.join((*BROKER, 'release', e.claim_id))}`"
            )
            _raise_signal(e)
            return 2
        except ClaimStateUnknown as e:
            _warn(
                f"the state of the claim of {args.board_id} is unknown ({e}). Check it with "
                f"`{CLAIMS_COMMAND}` and release any claim of ours"
            )
            _raise_signal(e)
            return 2
        except BrokerError as e:
            print(f"no claim of {args.board_id}, not starting: {e}", flush=True)
            return 2
        print(
            f"claimed {claim.board} until {claim.expires:%H:%M} UTC ({claim.claim_id})", flush=True
        )
        if claim.board != args.board_id:  # the claimed board is the one loaded, or none is
            print(f"the claim {claim.claim_id} is of {claim.board}, not {args.board_id}: no load")
        else:
            code = _run_claimed(board, runner, plan, prepared, claim)
    except BaseException as e:  # noqa: BLE001 (raised again once the claim is released)
        stopped, code = e, 2
    finally:
        held = broker.held
        if held is None:
            released = True  # none was made, or claim's own path released or warned of it
        else:
            _hold_signals()
            try:
                broker.release(held)
                released = True
                print(f"released {held}", flush=True)
            except ClaimNotReleased as e:
                _warn(
                    f"{e}. It is still held: release it with "
                    f"`{' '.join((*BROKER, 'release', held))}`"
                )
    if isinstance(stopped, Signalled):
        raise stopped  # after the release or its WARNING: the process ends by the signal
    if not released:
        return 2  # after the WARNING, whatever stopped the run
    if stopped is not None:
        raise stopped
    return code


def _stop(pid: str, tc: str, k: int, why: str) -> int:
    print(f"run {pid} {tc} {k} stopping: {why}", flush=True)
    _write(work_dir(pid) / f"run-{tc}-{k}.json", {"id": pid, "error": why})
    return 2


def _run_claimed(
    board: hw.Board, runner: hw.Runner, plan: list, prepared: dict, claim: Claim
) -> int:
    worst = 0
    for i, (pid, tc, k) in enumerate(plan):
        need = load_worst_s(pid, prepared[pid, tc])
        if claim.left_s() < need:
            return _stop(
                pid,
                tc,
                k,
                f"claim too short: {claim.left_s():.0f} s left on {claim.claim_id}, this "
                f"load's worst case is {need:.0f} s, and the broker cannot extend a claim",
            )
        left = sum(load_estimate_s(p) for p, _, _ in plan[i:])
        _progress(f"run {i + 1}/{len(plan)}: {pid} {tc} load {k}", left)
        try:
            doc = run_one(board, runner, pid, tc, k, prepared[pid, tc])
        except hw.BoardBusy as e:
            return _stop(pid, tc, k, f"board busy: {'; '.join(e.reasons)}")
        except AfterLoadError as e:  # its JSON has the verdicts and the error
            print(f"run {pid} {tc} {k} checked, then stopping: {e}", flush=True)
            return 2
        except BaseException as e:
            why = f"{type(e).__name__}: {e}"
            if not isinstance(e, Exception):  # Ctrl-C: recorded, then the claim is released
                _write(work_dir(pid) / f"run-{tc}-{k}.json", {"id": pid, "error": why})
                raise
            return _stop(pid, tc, k, f"FAILED: {why}")
        fb = doc["framebuffer"]
        line = (
            f"run {i + 1}/{len(plan)} {pid} {tc} load {k}: atspeed {doc['atspeed']['verdict']}"
            f" mode {doc['mode'] and doc['mode']['name']} fb {fb['verdict']}"
            f" ({fb['differing_pixels']} px, frame {fb['frame']}) in {doc['run']['seconds']} s"
        )
        if doc["gamepad"]:
            g = doc["gamepad"]
            if g["error"]:
                line += f"; gamepad check ERROR: {g['error']}"
            else:
                line += (
                    f"; step a changed {g['step']['changed_from_first_fb']}"
                    f"; press start changed {g['press']['changed_from_step_fb']}"
                )
        ok = load_ok(doc)
        print(f"{datetime.now():%H:%M:%S} {line}{'' if ok else ' [NOT OK]'}", flush=True)
        worst = max(worst, 0 if ok else 1)
    return worst


# longmatch: a read-back against a longer local simulation (investigation, not a verdict) ----

LONG_S = 12  # seconds of the design's time to simulate


def long_match(project_id: str, toolchain: str, k: int, seconds: int = LONG_S) -> dict:
    """The run's first read-back against every frame of a local Verilator simulation of
    `seconds` of the design's time (`tt_harness.reference.simulate`, the stimulus of the
    shared reference), whose first `clocks` must equal the shared reference's dump byte for
    byte. The shared reference spans 6,000,000 clocks, about 14 frames; a moving picture read
    back seconds after the release is not among them. This says whether it is a later frame
    of the same simulation. Written to `longmatch-<toolchain>-<k>.json`."""
    from tt_harness import reference

    run_doc = json.loads((work_dir(project_id) / f"run-{toolchain}-{k}.json").read_text())
    if run_doc["framebuffer"]["png"] is None:
        doc = {
            "id": project_id,
            "toolchain": toolchain,
            "load": k,
            "error": f"no read-back to match: {run_doc['framebuffer']['detail']}",
        }
        _write(work_dir(project_id) / f"longmatch-{toolchain}-{k}.json", doc)
        return doc
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    sources = pool.load_sources(project_id)
    clocks = ref.clock_hz * seconds
    out = WORK / "longsim" / project_id
    began = time.monotonic()
    dump = reference.simulate(sources, clocks, out)
    samples = dump.read_bytes()
    prefix_equal = samples[: ref.clocks] == ref.samples[: ref.clocks]
    picture = read_png(Path(run_doc["framebuffer"]["png"]))
    match = readback.framebuffer_match(
        picture, samples, ref.clock_hz, run_doc["run"]["prescreen_flagged"]
    )
    dump.unlink()  # hundreds of megabytes; the simulation is repeatable
    doc = {
        "id": project_id,
        "toolchain": toolchain,
        "load": k,
        "simulated_clocks": clocks,
        "prefix_equals_shared_reference": prefix_equal,
        "shared_reference_clocks": ref.clocks,
        "verdict": match.verdict.kind,
        "detail": match.verdict.detail,
        "frame": match.frame,
        "differing_pixels": match.differing_pixels,
        "compared_pixels": match.compared_pixels,
        "frames": match.reference_frames,
        "seconds": round(time.monotonic() - began, 1),
    }
    _write(work_dir(project_id) / f"longmatch-{toolchain}-{k}.json", doc)
    return doc


def _cmd_longmatch(args: argparse.Namespace) -> int:
    for path in sorted(WORK.glob("*/*/run-*.json")):
        doc = json.loads(path.read_text())
        if "framebuffer" not in doc or doc["framebuffer"]["verdict"] == "exact":
            continue
        pid = doc["id"]
        if args.ids and pid not in args.ids:
            continue
        found = long_match(pid, doc["run"]["toolchain"], doc["run"]["load"])
        if "error" in found:
            print(f"{pid} {found['toolchain']} load {found['load']}: {found['error']}", flush=True)
            continue
        print(
            f"{pid} {found['toolchain']} load {found['load']}: prefix equal "
            f"{found['prefix_equals_shared_reference']}; {found['verdict']}: {found['detail']}",
            flush=True,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build every pool design's demo bitstream")
    b.add_argument("--toolchain", action="append", choices=demo_build.TOOLCHAINS, default=None)
    b.add_argument("ids", nargs="*", metavar="ID", help="default: every pool design")
    b.set_defaults(func=_cmd_build)
    r = sub.add_parser("run", help="load each pool build on the board and check it")
    r.add_argument(
        "--board-id",
        required=True,
        choices=sorted(BOARDS),
        help="the broker's name of the board: its host, port and UART follow from it",
    )
    r.add_argument("--known-hosts", type=Path, required=True)
    r.add_argument("--toolchain", action="append", choices=demo_build.TOOLCHAINS, default=None)
    r.add_argument("ids", nargs="*", metavar="ID", help="default: every pool design")
    r.set_defaults(func=_cmd_run)
    m = sub.add_parser(
        "longmatch", help="match each non-exact read-back against a longer local simulation"
    )
    m.add_argument("ids", nargs="*", metavar="ID", help="default: every pool design")
    m.set_defaults(func=_cmd_longmatch, toolchain=["vivado", "openxc7"])
    args = parser.parse_args(argv)
    if args.toolchain is None:
        args.toolchain = ["vivado", "openxc7"]
    for pid in getattr(args, "ids", []) or []:
        if pid not in pool.POOL:
            parser.error(f"{pid} is not a pool design")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
