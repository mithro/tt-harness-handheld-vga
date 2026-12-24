# SPDX-License-Identifier: Apache-2.0
"""A framebuffer read matched against a reference extended by simulation.

The shared reference spans `clocks` project clocks (`tt_harness.verdict.Reference`); a
moving picture read after that span is in none of its frames, and `run-demo` calls it
`outside_reference` (`tt_harness.host.readback.timed_match`). `extend_reference` simulates
the design locally (`tt_harness.reference.simulate`: Verilator, the shared reference's
stimulus, `ui_in`, `uio_in` and reset) for as many clocks as the read needs, checks that the
first `clocks` of that dump are the shared reference's byte for byte (else the local
simulation is not the reference's, and the verdict is `inconclusive`), and matches the read
against every whole frame of the dump with `readback.framebuffer_match`: the best frame, the
fewest differing pixels. The dump (hundreds of megabytes) is deleted after; the simulation
can be repeated.

Used by `tt-harness run-demo --extend-reference` (up to the read's `ReadTime.latest_clocks`)
and by `scripts/demo_pool_run.py longmatch` (a fixed number of seconds, for the pool runs
recorded before the read's time was).
"""

from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from pathlib import Path

from tt_harness import reference
from tt_harness.fetch import Sources
from tt_harness.host import readback
from tt_harness.host.demo_console import DemoRunResult
from tt_harness.host.readback import FramebufferMatch, Picture
from tt_harness.verdict import Reference

SIM_DIR = "extended-reference"  # under the run's output directory


@dataclass(frozen=True)
class Extension:
    match: FramebufferMatch  # against the extended reference
    simulated_clocks: int
    prefix_equal: bool  # its first `shared_clocks` are the shared reference's
    shared_clocks: int
    seconds: float  # the simulation and the match, wall time


def extend_reference(
    picture: Picture,
    sources: Sources,
    ref: Reference,
    clocks: int,
    flagged: bool,
    out_dir: Path,
) -> Extension:
    """`picture` against `clocks` clocks of a local simulation (at least the shared
    reference's span); see the module docstring."""
    clocks = max(clocks, ref.clocks)
    began = time.monotonic()
    dump = reference.simulate(sources, clocks, out_dir, reset_clocks=ref.reset_clocks)
    try:
        samples = dump.read_bytes()
    finally:
        dump.unlink()
    prefix_equal = samples[: ref.clocks] == ref.samples[: ref.clocks]
    if prefix_equal:
        match = readback.framebuffer_match(picture, samples, ref.clock_hz, flagged)
    else:
        match = readback.unusable(
            f"the local simulation's first {ref.clocks} clocks are not the shared reference's "
            f"({ref.path}): it cannot extend it"
        )
    return Extension(
        match=match,
        simulated_clocks=clocks,
        prefix_equal=prefix_equal,
        shared_clocks=ref.clocks,
        seconds=round(time.monotonic() - began, 1),
    )


def extend(
    result: DemoRunResult, sources: Sources, ref: Reference, flagged: bool, achieved_hz
) -> DemoRunResult:
    """`result` with an `outside_reference` read matched again against the reference
    extended up to the read's time (`ReadTime.latest_clocks` at `achieved_hz`); any other
    result unchanged. The simulation goes under the run's output directory (`SIM_DIR`)."""
    if result.framebuffer_match.verdict.kind != "outside_reference":
        return result
    picture = readback.read_png(result.framebuffer)
    clocks = result.read.latest_clocks(achieved_hz)
    out = result.console_log.parent / SIM_DIR
    found = extend_reference(picture, sources, ref, clocks, flagged, out)
    return dataclasses.replace(result, framebuffer_match=found.match, extended=found)


def extension_doc(found: Extension | None) -> dict | None:
    """An `Extension` as JSON (`run-demo`'s `framebuffer.extended`)."""
    if found is None:
        return None
    return {
        "simulated_clocks": found.simulated_clocks,
        "prefix_equals_shared_reference": found.prefix_equal,
        "shared_reference_clocks": found.shared_clocks,
        "seconds": found.seconds,
    }
