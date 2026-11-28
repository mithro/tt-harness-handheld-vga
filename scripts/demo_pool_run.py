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

    uv run python scripts/demo_pool_run.py run --host H --port P --uart U \\
        --known-hosts F [--toolchain T ...] [ID ...]

`run` loads each of those bitstreams on the board, one load at a time, through
`tt_harness.host.run.demo_session` (the board host's activity check first: a busy board
stops the whole run) and runs `tt_harness.host.demo_console.run_checks` over its console: the
boot report with the boot at-speed check, `seg`, `state`, the measured `mode`, `atspeed N`
(N the reference's `clocks`) and the framebuffer read-back with its match. It never builds:
a design whose build in the default directory does not have the current identity
(`demo_build.reusable`) is an error for that design. The two designs with asynchronous resets
(`TWICE`) are loaded twice per toolchain, because a check needs a new configuration. For
`ttsky25a/tt_um_gamepad_pmod_demo` the same load goes on (`gamepad_check`): it waits until
the demo.json step holding `a` has started, reads the framebuffer again, then holds `start`
with the console's `press` and reads it once more, and records which pixels changed each
time. Everything goes to `work/demo-pool/<shuttle>/<macro>/run-<toolchain>-<k>/`
(`console.log`, the PNGs) and `run-<toolchain>-<k>.json` beside it.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import struct
import subprocess
import sys
import time
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tt_harness import cli, demo_build, manifest, pool, verdict
from tt_harness.core.stimulus import RESET_CLOCKS
from tt_harness.host import demo_console, readback
from tt_harness.host import run as hw
from tt_harness.host.readback import Picture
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
GAMEPAD_STEP_MS = 15_000  # the demo.json step holding `a` starts this long after the release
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


def _fb_timeout_s(boot: demo_console.Boot) -> float:
    fb_s = (boot.fb_width * boot.fb_height + 64) * 10 / demo_console.BAUD
    return fb_s * 1.5 + demo_console.FB_FRAME_WAIT_S + demo_console.COMMAND_TIMEOUT_S


def gamepad_check(console: demo_console.Console, result, out: Path) -> dict:
    """On the gamepad design's load, after `run_checks`: the scripted press and a console
    press, each read back and compared with the picture before it."""
    found = _RELEASE.findall(bytes(console.received))
    if len(found) != 1:
        raise demo_console.ConsoleError(f"expected one runner release line, found {found!r}")
    release_ms = int(found[0])
    before = read_png(result.framebuffer)
    while (state := console.state(demo_console.COMMAND_TIMEOUT_S)).t_ms < (
        release_ms + GAMEPAD_STEP_MS + 500
    ):
        time.sleep(0.5)
    step_state = dataclasses.asdict(state)
    held = console.fb(_fb_timeout_s(result.boot))
    readback.write_png(held, out / "framebuffer-step-a.png")
    press = console.press(PRESS, PRESS_MS, demo_console.COMMAND_TIMEOUT_S)
    pressed = console.fb(_fb_timeout_s(result.boot))
    readback.write_png(pressed, out / "framebuffer-press-start.png")
    after = console.state(demo_console.COMMAND_TIMEOUT_S)
    return {
        "release_ms": release_ms,
        "step": {
            "state": step_state,
            "png": str(out / "framebuffer-step-a.png"),
            "changed_from_first_fb": changed(before, held),
        },
        "press": {
            **dataclasses.asdict(press),
            "png": str(out / "framebuffer-press-start.png"),
            "changed_from_step_fb": changed(held, pressed),
            "state_after_fb": dataclasses.asdict(after),
        },
    }


def _reference(project_id: str) -> verdict.Reference:
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    project = manifest.get(manifest.load(manifest.default_videos_repo()), project_id)
    verdict.check_matches(ref, project, RESET_CLOCKS)
    return ref


def existing_build(project_id: str, toolchain: str) -> demo_build.DemoBuildResult:
    """The build in the default directory, only if it has the current identity."""
    sources = pool.load_sources(project_id)
    text = demo_json(project_id).read_bytes()
    ref = verdict.load_reference(verdict.default_reference_dir(), project_id)
    identity = demo_build.build_identity(
        sources.project, sources, text, BOARD, toolchain, ref.clocks
    )
    found = demo_build.reusable(build_dir(project_id, toolchain), identity)
    if found is None:
        raise RuntimeError(
            f"{project_id} {toolchain}: no build with the current identity in "
            f"{build_dir(project_id, toolchain)}; run `build` first (run never builds)"
        )
    return found


def run_one(board: hw.Board, runner: hw.Runner, project_id: str, toolchain: str, k: int) -> dict:
    built = existing_build(project_id, toolchain)
    ref = _reference(project_id)
    out = work_dir(project_id) / f"run-{toolchain}-{k}"
    started = datetime.now(UTC).isoformat(timespec="seconds")
    began = time.monotonic()
    extra = None
    with hw.demo_session(built, board, runner) as console:
        try:
            result = demo_console.run_checks(console, built, ref, out)
            if project_id == GAMEPAD:
                extra = gamepad_check(console, result, out)
        finally:
            (out / demo_console.LOG_NAME).write_bytes(bytes(console.received))
    record = json.loads(demo_build.record_path(built.bitstream.parent).read_text())
    doc = {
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
    _write(work_dir(project_id) / f"run-{toolchain}-{k}.json", doc)
    return doc


def _cmd_run(args: argparse.Namespace) -> int:
    board = hw.Board(host=args.host, port=args.port, uart=args.uart, user=args.user)
    runner = hw.SshRunner(board, known_hosts=args.known_hosts)
    ids = args.ids or list(pool.POOL)
    plan = [
        (pid, tc, k)
        for pid in ids
        for tc in args.toolchain
        for k in range(1, (2 if pid in TWICE else 1) + 1)
    ]
    # Every build is checked before the first load: nothing is built while holding the board.
    for pid, tc, _ in plan:
        existing_build(pid, tc)
    worst, times = 0, []
    for i, (pid, tc, k) in enumerate(plan):
        guess = (sum(times) / len(times) if times else 40.0) * (len(plan) - i)
        _progress(f"run {i + 1}/{len(plan)}: {pid} {tc} load {k}", guess)
        try:
            doc = run_one(board, runner, pid, tc, k)
        except hw.BoardBusy as e:
            print(f"board busy, stopping: {'; '.join(e.reasons)}", flush=True)
            return 2
        except (hw.RunError, demo_console.ConsoleError, OSError, ValueError) as e:
            print(f"run {pid} {tc} {k} FAILED, stopping: {type(e).__name__}: {e}", flush=True)
            _write(work_dir(pid) / f"run-{tc}-{k}.json", {"id": pid, "error": str(e)})
            return 2
        times.append(doc["run"]["seconds"])
        fb = doc["framebuffer"]
        line = (
            f"run {i + 1}/{len(plan)} {pid} {tc} load {k}: atspeed {doc['atspeed']['verdict']}"
            f" mode {doc['mode'] and doc['mode']['name']} fb {fb['verdict']}"
            f" ({fb['differing_pixels']} px, frame {fb['frame']}) in {doc['run']['seconds']} s"
        )
        if doc["gamepad"]:
            line += (
                f"; step a changed {doc['gamepad']['step']['changed_from_first_fb']}"
                f"; press start changed {doc['gamepad']['press']['changed_from_step_fb']}"
            )
        print(f"{datetime.now():%H:%M:%S} {line}", flush=True)
        worst = max(worst, 0 if doc["atspeed"]["verdict"] == "exact" else 1)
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
    r.add_argument("--host", required=True)
    r.add_argument("--port", type=int, required=True)
    r.add_argument("--uart", required=True)
    r.add_argument("--user", default="pi")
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
