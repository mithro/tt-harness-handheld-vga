# SPDX-License-Identifier: Apache-2.0
"""Command-line entry point.  Later tasks add sub-commands via `add_subparsers`."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path

from tt_harness import (
    __version__,
    build,
    demo_build,
    fetch,
    manifest,
    pool,
    prescreen,
    reference,
    verdict,
)
from tt_harness.compare.recorder import frame_length
from tt_harness.core.stimulus import RESET_CLOCKS
from tt_harness.demo.validate import DemoError
from tt_harness.host import broker, demo_console, frame, longmatch
from tt_harness.host import run as hw
from tt_harness.tools import REPO


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tt-harness",
        description="Run Tiny Tapeout VGA designs on handheld-console FPGA boards.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    fetch_p = sub.add_parser("fetch", help="fetch a design's sources and print the source root")
    fetch_p.add_argument("project", metavar="SHUTTLE/MACRO")
    fetch_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    fetch_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    fetch_p.set_defaults(func=_cmd_fetch)

    ref_p = sub.add_parser(
        "reference", help="simulate a design with Verilator and dump uo_out once per clock"
    )
    ref_p.add_argument("project", metavar="SHUTTLE/MACRO")
    ref_p.add_argument("--clocks", type=_positive_int, required=True, help="clocks to simulate")
    ref_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    ref_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    ref_p.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="default: <repo>/work/reference/<shuttle>/<macro> (this project's own simulation; "
        "not the shared <shuttle>/<macro>/ideal/reference.json)",
    )
    ref_p.set_defaults(func=_cmd_reference)

    bc_p = sub.add_parser(
        "build-compare", help="build the compare bitstream for a design and check its timing"
    )
    bc_p.add_argument("project", metavar="SHUTTLE/MACRO")
    bc_p.add_argument("--board", required=True, choices=sorted(build.BOARDS))
    bc_p.add_argument("--toolchain", required=True, choices=build.TOOLCHAINS)
    bc_p.add_argument(
        "--clocks", type=_positive_int, default=6_000_000, help="project clocks to record"
    )
    bc_p.add_argument("--baud", type=_positive_int, default=1_000_000, help="UART baud rate")
    bc_p.add_argument(
        "--no-vivado-nettype-rewrite",
        dest="vivado_nettype_rewrite",
        action="store_false",
        help="fail instead of letting Vivado read `default_nettype wire` copies (Synth 8-6735)",
    )
    bc_p.add_argument(
        "--jobs", type=_positive_int, default=build.MAX_JOBS, help="cores the tools may use"
    )
    bc_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    bc_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    bc_p.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="default: <repo>/build/compare/<board>-<toolchain>/<shuttle>/<macro>",
    )
    bc_p.set_defaults(func=_cmd_build_compare)

    bd_p = sub.add_parser(
        "build-demo",
        help="build the demo bitstream (HarnessSoC with one project) and check every gate",
    )
    bd_p.add_argument("project", metavar="SHUTTLE/MACRO")
    bd_p.add_argument(
        "--demo", required=True, type=Path, help="demo.json with one entry, for this project"
    )
    bd_p.add_argument("--board", required=True, choices=sorted(demo_build.BOARDS))
    bd_p.add_argument("--toolchain", required=True, choices=demo_build.TOOLCHAINS)
    bd_p.add_argument(
        "--jobs", type=_positive_int, default=demo_build.MAX_JOBS, help="cores the tools may use"
    )
    bd_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    bd_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    bd_p.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="default: <repo>/build/demo/<board>-<toolchain>/<shuttle>/<macro>",
    )
    bd_p.add_argument(
        "--reference-dir",
        type=Path,
        default=None,
        help="shared reference files, for N of the boot at-speed check (its `clocks`) "
        "(default: $TT_REFERENCE_DIR)",
    )
    bd_p.set_defaults(func=_cmd_build_demo)

    verdict_p = sub.add_parser(
        "verdict",
        help="compare a compare-build UART recording with the shared reference; print JSON",
        description=(
            "Decode a recording (raw UART bytes), pre-screen the design and compare the "
            "recording with the reference clock by clock. Exit 0 for exact, 1 for mismatch "
            "or nondeterministic, 2 for inconclusive or any error."
        ),
    )
    verdict_p.add_argument("project", metavar="SHUTTLE/MACRO")
    verdict_p.add_argument("recording", type=Path, metavar="RECORDING")
    verdict_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    verdict_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    verdict_p.add_argument(
        "--reference-dir",
        type=Path,
        default=None,
        help="shared reference files, <shuttle>/<macro>/ideal/reference.json, schema 3 "
        "(default: $TT_REFERENCE_DIR)",
    )
    verdict_p.set_defaults(func=_cmd_verdict)

    rc_p = sub.add_parser(
        "run-compare",
        help="build, run on a real board, record and compare with the reference; print JSON",
        description=(
            "Build the compare bitstream (or reuse the one already built for the same "
            "settings), load it on a board through its host over SSH, record the UART frame "
            "and print the verdict JSON. Exit codes as `verdict`; a busy board, a failed "
            "build or a failed run is an error (2)."
        ),
    )
    rc_p.add_argument("project", metavar="SHUTTLE/MACRO")
    rc_p.add_argument("--host", required=True, help="the board host (SSH)")
    rc_p.add_argument("--port", type=_positive_int, required=True, help="its SSH port")
    rc_p.add_argument("--uart", required=True, help="the board's /dev/serial/by-id/... path")
    rc_p.add_argument("--user", default="pi", help="SSH user (default: pi)")
    rc_p.add_argument("--board", default="arty", choices=sorted(build.BOARDS))
    rc_p.add_argument("--toolchain", default="vivado", choices=build.TOOLCHAINS)
    rc_p.add_argument(
        "--clocks", type=_positive_int, default=6_000_000, help="project clocks to record"
    )
    rc_p.add_argument("--baud", type=_positive_int, default=1_000_000, help="UART baud rate")
    rc_p.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="seconds the receiver waits for the frame (default: from --clocks and --baud)",
    )
    rc_p.add_argument("--rebuild", action="store_true", help="build even if a build exists")
    rc_p.add_argument(
        "--known-hosts",
        type=Path,
        default=None,
        help="accept only host keys in this file (default: as the user's ssh configuration)",
    )
    rc_p.add_argument(
        "--jobs", type=_positive_int, default=build.MAX_JOBS, help="cores the tools may use"
    )
    rc_p.add_argument(
        "--build-dir",
        type=Path,
        default=None,
        help="default: <repo>/build/compare/<board>-<toolchain>/<shuttle>/<macro>",
    )
    rc_p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="the recording (default: <repo>/work/runs/<shuttle>/<macro>/<toolchain>.bin)",
    )
    rc_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    rc_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    rc_p.add_argument(
        "--reference-dir",
        type=Path,
        default=None,
        help="shared reference files, <shuttle>/<macro>/ideal/reference.json, schema 3 "
        "(default: $TT_REFERENCE_DIR)",
    )
    rc_p.set_defaults(func=_cmd_run_compare)

    rd_p = sub.add_parser(
        "run-demo",
        help="build the demo bitstream, run it on a real board, check it at speed; print JSON",
        description=(
            "Build the demo bitstream, claim the board through the fpgas.online broker, load "
            "the bitstream through the board's host over SSH, and over "
            "its console: read the boot report, the seven-segment and slot state and the VGA "
            "mode, run the at-speed check over the reference's span and read the framebuffer "
            "back. Print the result as JSON. Exit 0 when both verdicts are exact (the "
            "framebuffer's may also be outside_reference: a read after the reference's span "
            "that matches none of its frames, not checked), 1 for a mismatch or "
            "nondeterministic, 2 for inconclusive, a harness error display (sevenseg_error) "
            "or any error."
        ),
    )
    rd_p.add_argument("project", metavar="SHUTTLE/MACRO")
    rd_p.add_argument(
        "--demo", required=True, type=Path, help="demo.json with one entry, for this project"
    )
    rd_p.add_argument(
        "--board-id",
        required=True,
        choices=sorted(broker.BOARDS),
        help="the fpgas.online broker's name of the board: its host, port and UART follow "
        "from it, and the board is claimed through the broker before the load and released "
        "after",
    )
    rd_p.add_argument("--user", default="pi", help="SSH user (default: pi)")
    rd_p.add_argument("--board", default="arty", choices=sorted(demo_build.BOARDS))
    rd_p.add_argument("--toolchain", default="vivado", choices=demo_build.TOOLCHAINS)
    rd_p.add_argument(
        "--jobs", type=_positive_int, default=demo_build.MAX_JOBS, help="cores the tools may use"
    )
    rd_p.add_argument(
        "--known-hosts",
        type=Path,
        default=None,
        help="accept only host keys in this file (default: as the user's ssh configuration)",
    )
    rd_p.add_argument(
        "--build-dir",
        type=Path,
        default=None,
        help="default: <repo>/build/demo/<board>-<toolchain>/<shuttle>/<macro>",
    )
    rd_p.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="the console log and the PNGs (default: <repo>/work/demo-runs/<shuttle>/<macro>/"
        "<toolchain>)",
    )
    rd_p.add_argument(
        "--videos-repo",
        type=Path,
        default=None,
        help="tinytapeout-vga-videos checkout (default: $TT_VIDEOS_REPO)",
    )
    rd_p.add_argument(
        "--cache", type=Path, default=REPO / "work" / "sources", help="default: <repo>/work/sources"
    )
    rd_p.add_argument(
        "--reference-dir",
        type=Path,
        default=None,
        help="shared reference files, <shuttle>/<macro>/ideal/reference.json, schema 3 "
        "(default: $TT_REFERENCE_DIR)",
    )
    rd_p.add_argument(
        "--extend-reference",
        action="store_true",
        help="match a read after the reference's span (outside_reference) against a local "
        "simulation extended up to the read's time, after the board is released "
        "(tt_harness.host.longmatch)",
    )
    rd_p.set_defaults(func=_cmd_run_demo)
    pool.add_parser(sub)
    return parser


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, not {value}")
    return value


def _fetch(project: manifest.Project, args: argparse.Namespace) -> fetch.Sources:
    """Fetch with the sub-command's `--cache` and `--videos-repo`; print the fetch's warnings."""
    sources = fetch.fetch(project, args.cache, args.videos_repo)
    for warning in sources.warnings:
        print(f"tt-harness {args.command}: warning: {warning}", file=sys.stderr)
    return sources


def _cmd_fetch(args: argparse.Namespace) -> int:
    try:
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        sources = _fetch(manifest.get(projects, args.project), args)
    except (KeyError, FileNotFoundError, fetch.FetchError) as e:
        print(f"tt-harness fetch: {e.args[0] if isinstance(e, KeyError) else e}", file=sys.stderr)
        return 1
    print(sources.root)
    return 0


def _cmd_reference(args: argparse.Namespace) -> int:
    try:
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        sources = _fetch(project, args)
        out_dir = args.out_dir or REPO / "work" / "reference" / project.shuttle / project.macro
        dump = reference.simulate(sources, args.clocks, out_dir)
    except (KeyError, FileNotFoundError, fetch.FetchError, reference.ReferenceError) as e:
        print(
            f"tt-harness reference: {e.args[0] if isinstance(e, KeyError) else e}",
            file=sys.stderr,
        )
        return 1
    print(dump)
    return 0


def _cmd_build_compare(args: argparse.Namespace) -> int:
    step = "manifest"
    try:
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        step = "fetch"
        sources = _fetch(project, args)
        out_dir = args.out_dir or (
            REPO
            / "build"
            / "compare"
            / f"{args.board}-{args.toolchain}"
            / project.shuttle
            / project.macro
        )
        step = "build"
        result = build.build_compare(
            project,
            sources,
            args.board,
            args.toolchain,
            out_dir,
            args.clocks,
            baud=args.baud,
            jobs=args.jobs,
            vivado_nettype_rewrite=args.vivado_nettype_rewrite,
        )
    except build.TimingError as e:
        print(f"tt-harness build-compare: {args.project}: timing: {e}", file=sys.stderr)
        return 1
    except (
        KeyError,
        ValueError,
        FileNotFoundError,
        fetch.FetchError,
        build.BuildError,
    ) as e:
        text = e.args[0] if isinstance(e, KeyError) else e
        print(f"tt-harness build-compare: {args.project}: {step}: {text}", file=sys.stderr)
        return 1
    # build_compare itself warns on stderr about rewritten sources and disagreements.
    for name, d in sorted(result.timing.items()):
        print(f"{name}: {build.describe(d)}, {'met' if d.met else 'NOT MET'}", file=sys.stderr)
    print(f"sources read as {result.language}", file=sys.stderr)
    for item in result.limitations:
        print(f"limitation: {item}", file=sys.stderr)
    print(result.bitstream)
    return 0


def _cmd_build_demo(args: argparse.Namespace) -> int:
    where = f"tt-harness build-demo: {args.project}"
    if not args.demo.is_file():
        print(f"{where}: demo.json: no file {args.demo}", file=sys.stderr)
        return 1
    step = "manifest"
    try:
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        step = "reference"
        ref = verdict.load_reference(
            args.reference_dir or verdict.default_reference_dir(), args.project
        )
        verdict.check_matches(ref, project, RESET_CLOCKS)
        step = "fetch"
        sources = _fetch(project, args)
        out_dir = args.out_dir or (
            REPO
            / "build"
            / "demo"
            / f"{args.board}-{args.toolchain}"
            / project.shuttle
            / project.macro
        )
        step = "build"
        result = demo_build.build(
            args.project,
            args.demo,
            args.board,
            args.toolchain,
            out_dir,
            atspeed_clocks=ref.clocks,
            jobs=args.jobs,
            sources=sources,
        )
    except DemoError as e:
        print(f"{where}: demo.json: {'; '.join(e.errors)}", file=sys.stderr)
        return 1
    except build.TimingError as e:
        print(f"{where}: timing: {e}", file=sys.stderr)
        return 1
    except (
        KeyError,
        ValueError,  # ReferenceInvalid is a ValueError
        OSError,
        fetch.FetchError,
        build.BuildError,
    ) as e:
        text = e.args[0] if isinstance(e, KeyError) else e
        print(f"{where}: {step}: {text}", file=sys.stderr)
        return 1
    print(f"{where}: {'reusing' if result.reused else 'built'} {result.bitstream}", file=sys.stderr)
    print(f"project clock: {float(result.achieved_clock_hz):.3f} Hz", file=sys.stderr)
    for name, d in sorted(result.timing.items()):
        print(f"{name}: {build.describe(d)}, {'met' if d.met else 'NOT MET'}", file=sys.stderr)
    print(f"feedback: {result.feedback_source}", file=sys.stderr)
    print(f"resources: {result.resources}", file=sys.stderr)
    for item in result.limitations:
        print(f"limitation: {item}", file=sys.stderr)
    print(result.bitstream)
    return 0


_VERDICT_EXIT = {
    "exact": 0,
    "outside_reference": 0,
    "mismatch": 1,
    "nondeterministic": 1,
    "inconclusive": 2,
}


def _cmd_verdict(args: argparse.Namespace) -> int:
    try:
        # The reference first: a missing or invalid one is reported before fetch and Yosys.
        ref = verdict.load_reference(
            args.reference_dir or verdict.default_reference_dir(), args.project
        )
        rec = frame.decode(args.recording.read_bytes())
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        verdict.check_matches(ref, project, RESET_CLOCKS)
        sources = _fetch(project, args)
        screen = prescreen.check(sources)
    except (
        KeyError,
        OSError,
        ValueError,
        fetch.FetchError,
        prescreen.PrescreenError,
    ) as e:  # ReferenceInvalid is a ValueError
        message = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        print(f"tt-harness verdict: {' '.join(str(message).split())}", file=sys.stderr)
        return 2
    doc = _verdict_doc(project, ref, rec, screen)
    print(json.dumps(doc))
    return _VERDICT_EXIT[doc["verdict"]]


def _verdict_doc(
    project: manifest.Project,
    ref: verdict.Reference,
    rec: frame.Recording,
    screen: prescreen.Prescreen,
) -> dict:
    result = verdict.compare(rec, ref.samples[: ref.clocks], screen.flagged)
    return {
        "id": project.id,
        "verdict": result.kind,
        "first_diff_clock": result.first_diff_clock,
        "detail": result.detail,
        "clocks": ref.clocks,
        "recording": {
            "clocks": rec.clocks,
            "received": len(rec.samples),
            "ok": rec.ok,
            "problem": rec.problem,
        },
        "prescreen": {
            "latches": screen.latches,
            "comb_loops": screen.comb_loops,
            "derived_clocks": screen.derived_clocks,
            "flagged": screen.flagged,
            "sv_retried": screen.sv_retried,
            "log": str(screen.log),
        },
        "reference": {"path": str(ref.path), "sha256": ref.sha256},
    }


def _existing_build(
    project: manifest.Project,
    sources: fetch.Sources,
    board: str,
    toolchain: str,
    clocks: int,
    baud: int,
    out_dir: Path,
) -> tuple[Path, dict] | None:
    """The bitstream in `out_dir` and its record, if built for exactly this, else None.

    A build matches only when its record (`build.build_record`) exists and all of these
    hold: every identity field (`build.build_identity`: project, repo, commit, patch,
    board, toolchain, part, clocks, baud, settle, harness version, the flow sources' hash and
    the tool versions) is equal; the current
    source files hash to the recorded `inputs` (the same files, unchanged); the bitstream
    hashes to the recorded value; and the board top generated now is byte for byte the one
    in `out_dir`. A build without a record is not reused: it is rebuilt.
    """
    board_mod = build.BOARDS[board]
    top_v = out_dir / f"{board_mod.MODULE_NAME}.v"
    bitstream = out_dir / f"{board_mod.MODULE_NAME}.bit"
    record_file = build.record_path(out_dir, board)
    if not (top_v.is_file() and bitstream.is_file() and record_file.is_file()):
        return None
    try:
        record = json.loads(record_file.read_text())
    except json.JSONDecodeError as e:
        raise ValueError(f"build record {record_file} is not JSON ({e}); use --rebuild") from e
    if not isinstance(record, dict):
        raise ValueError(  # noqa: TRY004 - a bad file, reported as the CLI reports bad data
            f"build record {record_file} is not a JSON object ({type(record).__name__}); "
            "use --rebuild"
        )
    identity = build.build_identity(project, board, toolchain, clocks, baud)
    if any(record.get(key) != value for key, value in identity.items()):
        return None
    if record.get("inputs") != build.source_hashes(sources):
        return None
    if record.get("bitstream_sha256") != hashlib.sha256(bitstream.read_bytes()).hexdigest():
        return None
    fresh = out_dir / f"{board_mod.MODULE_NAME}.check.v"
    try:
        top = board_mod.Top(project, baud, clocks, settle=build.SETTLE)
        same = board_mod.to_verilog(top, fresh).read_bytes() == top_v.read_bytes()
    finally:
        fresh.unlink(missing_ok=True)
    return (bitstream, record) if same else None


def _cmd_run_compare(args: argparse.Namespace) -> int:
    step = "board"
    try:
        board = hw.Board(host=args.host, port=args.port, uart=args.uart, user=args.user)
        hw.check_board(board)
        step = "reference"
        # The reference first, as `verdict` does: without one there is nothing to run for.
        ref = verdict.load_reference(
            args.reference_dir or verdict.default_reference_dir(), args.project
        )
        step = "manifest"
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        verdict.check_matches(ref, project, RESET_CLOCKS)
        if args.clocks < ref.clocks:
            raise ValueError(
                f"{project.id}: --clocks {args.clocks} is less than the reference span "
                f"{ref.clocks}; the recording could not cover it"
            )
        step = "fetch"
        sources = _fetch(project, args)
        step = "pre-screen"
        screen = prescreen.check(sources)
        step = "build"
        build_dir = args.build_dir or (
            REPO
            / "build"
            / "compare"
            / f"{args.board}-{args.toolchain}"
            / project.shuttle
            / project.macro
        )
        existing = None
        if not args.rebuild:
            existing = _existing_build(
                project, sources, args.board, args.toolchain, args.clocks, args.baud, build_dir
            )
        reused = existing is not None
        if existing is not None:
            bitstream, record = existing
            source_rewrites = record["source_rewrites"]
        else:
            result = build.build_compare(
                project,
                sources,
                args.board,
                args.toolchain,
                build_dir,
                args.clocks,
                baud=args.baud,
                jobs=args.jobs,
            )
            bitstream = result.bitstream
            source_rewrites = [list(r) for r in result.source_rewrites]
        print(
            f"tt-harness run-compare: {'reusing' if reused else 'built'} {bitstream}",
            file=sys.stderr,
        )
        step = "run"
        out = args.out or (
            REPO / "work" / "runs" / project.shuttle / project.macro / f"{args.toolchain}.bin"
        )
        # Ten bit times per byte, a quarter more, and time for the load.
        frame_s = frame_length(args.clocks) * 10 / args.baud
        timeout_s = args.timeout if args.timeout is not None else frame_s * 1.25 + 30
        runner = hw.SshRunner(board, known_hosts=args.known_hosts)
        hw.record(board, bitstream, args.clocks, args.baud, out, timeout_s, runner=runner)
        step = "decode"
        data = out.read_bytes()
        rec = frame.decode(data)
        meta = json.loads(hw.meta_path(out).read_text())
    except hw.BoardBusy as e:
        print(f"tt-harness run-compare: {args.project}: board busy:", file=sys.stderr)
        for reason in e.reasons:
            print(f"  {reason}", file=sys.stderr)
        return 2
    except build.TimingError as e:
        print(f"tt-harness run-compare: {args.project}: timing: {e}", file=sys.stderr)
        return 2
    except (
        KeyError,
        OSError,
        ValueError,
        fetch.FetchError,
        prescreen.PrescreenError,
        build.BuildError,
        hw.RunError,
    ) as e:
        message = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        text = " ".join(str(message).split())
        print(f"tt-harness run-compare: {args.project}: {step}: {text}", file=sys.stderr)
        return 2
    doc = _verdict_doc(project, ref, rec, screen)
    receiver = meta.get("receiver", {})
    doc["run"] = {
        "host": board.host,
        "port": board.port,
        "uart": board.uart,
        "board": args.board,
        "toolchain": args.toolchain,
        "baud": args.baud,
        "commit": project.commit,
        # Project files given to the tool modified (`build.BuildResult.source_rewrites`).
        "source_rewrites": source_rewrites,
        "bitstream": str(bitstream),
        "bitstream_sha256": meta["bitstream_sha256"],
        "bitstream_reused": reused,
        "recording": str(out),
        "bytes_received": len(data),
        "load_s": meta.get("load_s"),
        "receive_s": meta.get("receive_s"),
        "receiver_stopped": receiver.get("stopped"),
        # Bytes the receiver got before the frame header (a line glitch at configuration,
        # say): how many, and the first 16 in hex. None when no header arrived.
        "pre_header_count": receiver.get("pre_header_count"),
        "pre_header_hex": receiver.get("pre_header_hex"),
        "uart_errors": _uart_errors(receiver),
    }
    count = doc["run"]["pre_header_count"]
    print(
        "tt-harness run-compare: bytes before the frame header: "
        + ("unknown" if count is None else str(count))
        + (f" ({doc['run']['pre_header_hex']})" if count else ""),
        file=sys.stderr,
    )
    print(json.dumps(doc))
    return _VERDICT_EXIT[doc["verdict"]]


def _cmd_run_demo(args: argparse.Namespace) -> int:
    where = f"tt-harness run-demo: {args.project}"
    if not args.demo.is_file():
        print(f"{where}: demo.json: no file {args.demo}", file=sys.stderr)
        return 2
    step = "board"
    try:
        found = broker.BOARDS[args.board_id]
        board = hw.Board(host=found.host, port=found.port, uart=found.uart, user=args.user)
        hw.check_board(board)
        step = "reference"
        ref = verdict.load_reference(
            args.reference_dir or verdict.default_reference_dir(), args.project
        )
        step = "manifest"
        projects = manifest.load(args.videos_repo or manifest.default_videos_repo())
        project = manifest.get(projects, args.project)
        verdict.check_matches(ref, project, RESET_CLOCKS)
        step = "fetch"
        sources = _fetch(project, args)
        step = "build"
        build_dir = args.build_dir or (
            REPO
            / "build"
            / "demo"
            / f"{args.board}-{args.toolchain}"
            / project.shuttle
            / project.macro
        )
        built = demo_build.build(
            project.id,
            args.demo,
            args.board,
            args.toolchain,
            build_dir,
            atspeed_clocks=ref.clocks,
            jobs=args.jobs,
            sources=sources,
        )
        print(
            f"{where}: {'reusing' if built.reused else 'built'} {built.bitstream}",
            file=sys.stderr,
        )
        step = "claim"
        out_dir = args.out_dir or (
            REPO / "work" / "demo-runs" / project.shuttle / project.macro / args.toolchain
        )
        runner = hw.SshRunner(board, known_hosts=args.known_hosts)
        minutes = claim_minutes(built, demo_build.BOARDS[args.board].FB_SIZE)
        with broker.claimed(
            broker.Broker(), args.board_id, f"tt-harness run-demo {project.id}", minutes
        ) as claim:
            print(
                f"{where}: claimed {claim.board} until {claim.expires:%H:%M} UTC "
                f"({claim.claim_id})",
                file=sys.stderr,
            )
            step = "run"
            result = hw.run_demo(built, board, ref, out_dir=out_dir, runner=runner)
        if args.extend_reference:  # after the release: the board is not held for it
            step = "extend"
            result = longmatch.extend(
                result, sources, ref, built.prescreen_flagged, built.achieved_clock_hz
            )
    except broker.BrokerError as e:
        print(f"{where}: no claim of {args.board_id}, not loading: {e}", file=sys.stderr)
        return 2
    except DemoError as e:
        print(f"{where}: demo.json: {'; '.join(e.errors)}", file=sys.stderr)
        return 2
    except hw.BoardBusy as e:
        print(f"{where}: board busy:", file=sys.stderr)
        for reason in e.reasons:
            print(f"  {reason}", file=sys.stderr)
        return 2
    except (
        KeyError,
        OSError,
        ValueError,
        fetch.FetchError,
        prescreen.PrescreenError,
        build.BuildError,
        build.TimingError,
        hw.RunError,
        demo_console.ConsoleError,
        reference.ReferenceError,
    ) as e:
        message = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
        print(f"{where}: {step}: {' '.join(str(message).split())}", file=sys.stderr)
        return 2
    doc = demo_doc(result)
    error = result.sevenseg.error
    if error:
        print(
            f"{where}: SEVENSEG ERROR {demo_console.describe_error_pattern(error)}: the "
            "harness's error display is lit; the firmware refused demo.json and the project "
            "is held off",
            file=sys.stderr,
        )
        for message in result.boot.errors:
            print(f"  {message}", file=sys.stderr)
    for name, v in (
        ("at-speed", result.atspeed),
        ("framebuffer", result.framebuffer_match.verdict),
    ):
        print(f"{where}: {name}: {v.kind}{': ' + v.detail if v.detail else ''}", file=sys.stderr)
    print(json.dumps(doc))
    code = max(
        _VERDICT_EXIT[result.atspeed.kind], _VERDICT_EXIT[result.framebuffer_match.verdict.kind]
    )
    return 2 if error else code


def claim_minutes(built: demo_build.DemoBuildResult, fb_size: tuple[int, int]) -> int:
    """The claim `run-demo` asks for: the load's worst case (the session's open and close,
    `run.SESSION_WORST_S`, and the checks, `demo_console.checks_worst_s`), in whole minutes,
    and one minute more for the broker's own commands (the broker cannot extend a claim)."""
    worst_s = hw.SESSION_WORST_S + demo_console.checks_worst_s(built, fb_size)
    return math.ceil(worst_s / 60) + 1


def demo_doc(result: demo_console.DemoRunResult) -> dict:
    """A `DemoRunResult` as the JSON `run-demo` prints."""
    match = result.framebuffer_match
    return {
        "id": result.project,
        "atspeed": {
            "verdict": result.atspeed.kind,
            "detail": result.atspeed.detail,
            "clocks": result.atspeed_clocks,
            "crc": None if result.atspeed_crc is None else f"0x{result.atspeed_crc:08x}",
            "reference_crc": f"0x{result.reference_crc:08x}",
        },
        "framebuffer": {
            "verdict": match.verdict.kind,
            "detail": match.verdict.detail,
            "png": None if result.framebuffer is None else str(result.framebuffer),
            "frame": match.frame,
            "differing_pixels": match.differing_pixels,
            "compared_pixels": match.compared_pixels,
            "reference_frames": match.reference_frames,
            "capture": None if match.capture is None else dataclasses.asdict(match.capture),
            # when it was read (`readback.ReadTime`); None when no block came
            "read": None if result.read is None else dataclasses.asdict(result.read),
            "extended": longmatch.extension_doc(result.extended),
        },
        "boot": {**dataclasses.asdict(result.boot), "ok": result.boot.ok},
        "sevenseg": {
            "duty": dict(zip(demo_console.SEGMENTS, result.sevenseg.duty, strict=True)),
            "error": result.sevenseg.error,
        },
        "state": dataclasses.asdict(result.state),
        "mode": None if result.mode is None else dataclasses.asdict(result.mode),
        "console_log": str(result.console_log),
    }


def _uart_errors(receiver: dict) -> dict | None:
    """How far the kernel's serial error counters moved during the reception, if known."""
    before, after = receiver.get("icount_before"), receiver.get("icount_after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    return {
        name: after[name] - before[name]
        for name in ("frame", "overrun", "parity", "brk", "buf_overrun")
        if name in before and name in after
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
