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
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from tt_harness import demo_build, pool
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build every pool design's demo bitstream")
    b.add_argument("--toolchain", action="append", choices=demo_build.TOOLCHAINS, default=None)
    b.add_argument("ids", nargs="*", metavar="ID", help="default: every pool design")
    b.set_defaults(func=_cmd_build)
    args = parser.parse_args(argv)
    if getattr(args, "toolchain", None) is None and args.command == "build":
        args.toolchain = ["vivado", "openxc7"]
    for pid in getattr(args, "ids", []) or []:
        if pid not in pool.POOL:
            parser.error(f"{pid} is not a pool design")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
