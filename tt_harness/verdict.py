# SPDX-License-Identifier: Apache-2.0
"""Read a shared reference dump and compare a recording against it, clock by clock.

The reference is `tt-harness-fpga-vga`'s
`<ref_dir>/<shuttle>/<macro>/<profile>/reference.json` (schema 3 only, commit 112ff4b,
2026-11-25) with its dump beside it: one byte per clock, byte i being `uo_out` after the
rising edge of clock i, clock 0 being the first reset clock. `dump_sha256` is of the
uncompressed bytes. This harness drives every project input itself, so it reads the
`ideal` profile only (`PROFILE`); a reference whose `ui_in_unmet` or `uio_in_unmet` is
non-zero (requested input bits the profile could not apply) is refused, and so is one
without `key.repo` and `key.commit`, the sources it was simulated from; `check_matches`
refuses a reference whose sources or inputs are not the compare build's. A design whose
simulation failed has a `reference-fail.json` and no `reference.json`; that is reported
with its status and reason. Nothing older than schema 3 is read.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tt_harness.host.frame import Recording
from tt_harness.manifest import Project

SCHEMA = 3
PROFILE = "ideal"
DEFAULT_REFERENCE_DIR = "~/github/TinyTapeout/tt-harness-fpga-vga/work/reference"
_COMPARE_BLOCK = 1 << 16
_COMMIT = re.compile(r"[0-9a-f]{40}")


def default_reference_dir() -> Path:
    """The shared reference files: `$TT_REFERENCE_DIR`, else the conventional sibling path."""
    return Path(os.environ.get("TT_REFERENCE_DIR", DEFAULT_REFERENCE_DIR)).expanduser()


class ReferenceInvalid(ValueError):
    """A reference file is missing, malformed, or does not match its dump."""


class ReferenceMismatch(ValueError):
    """A valid reference made from other sources or under other inputs than the build's.

    Comparing against it would give a `mismatch` that is not the design's or the harness's
    fault, so it is an error instead.
    """


def reference_path(ref_dir: Path, project_id: str) -> Path:
    """Where the reference for `project_id` ("<shuttle>/<macro>") lives: the one place that
    knows the layout `<ref_dir>/<shuttle>/<macro>/<profile>/reference.json`."""
    parts = project_id.split("/")
    if len(parts) != 2 or not all(parts) or any(p in (".", "..") for p in parts):
        raise ReferenceInvalid(f"project id {project_id!r} is not <shuttle>/<macro>")
    return Path(ref_dir) / parts[0] / parts[1] / PROFILE / "reference.json"


def _fail_reason(fail_path: Path, project_id: str) -> str:
    """The message for a `reference-fail.json` that stands where `reference.json` should be."""
    try:
        doc = json.loads(fail_path.read_text())
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ReferenceInvalid(f"{fail_path}: unreadable reference-fail.json: {e}") from e
    if not isinstance(doc, dict):
        raise ReferenceInvalid(f"{fail_path}: reference-fail.json is not a JSON object")
    status, reason = doc.get("status"), doc.get("reason")
    if not isinstance(status, str) or not status:
        raise ReferenceInvalid(f"{fail_path}: reference-fail.json status is {status!r}")
    if reason is not None and not isinstance(reason, str):
        raise ReferenceInvalid(f"{fail_path}: reference-fail.json reason is {reason!r}")
    return f"{project_id}: the reference simulation failed: {status}: {reason or ''} ({fail_path})"


@dataclass(frozen=True)
class Reference:
    clocks: int  # the reference span: compare samples[:clocks]
    reset_clocks: int
    ui_in: int
    uio_in: int
    clock_hz: int
    samples: bytes  # the whole uncompressed dump; len(samples) >= clocks
    path: Path  # the reference.json read
    sha256: str  # dump_sha256, verified
    repo: str  # key.repo: the repository the simulated sources came from
    commit: str  # key.commit: the commit of those sources


@dataclass(frozen=True)
class Verdict:
    # outside_reference: a framebuffer read after the reference's span that matches none of
    # its frames (`tt_harness.host.readback.timed_match`): not checked, not a failure.
    kind: Literal["exact", "mismatch", "inconclusive", "nondeterministic", "outside_reference"]
    first_diff_clock: int | None
    detail: str


def _int_field(doc: dict, name: str, path: Path, lo: int, hi: int | None = None) -> int:
    value = doc.get(name)
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        bound = f"{lo}..{hi}" if hi is not None else f">= {lo}"
        raise ReferenceInvalid(f"{path}: {name} is {value!r}, expected an integer {bound}")
    return value


def load_reference(ref_dir: Path, project_id: str) -> Reference:
    """Load and verify the reference for `project_id` ("<shuttle>/<macro>")."""
    path = reference_path(ref_dir, project_id)
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        fail = path.with_name("reference-fail.json")
        if fail.exists():
            raise ReferenceInvalid(_fail_reason(fail, project_id)) from None
        raise ReferenceInvalid(
            f"{project_id}: no reference was made: looked for schema {SCHEMA} {path}"
        ) from None
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ReferenceInvalid(f"{path}: unreadable: {e}") from e
    if not isinstance(doc, dict):
        raise ReferenceInvalid(f"{path}: not a JSON object")
    if type(doc.get("schema")) is not int or doc["schema"] != SCHEMA:
        raise ReferenceInvalid(f"{path}: schema is {doc.get('schema')!r}, expected {SCHEMA}")
    if doc.get("id") != project_id:
        raise ReferenceInvalid(f"{path}: id is {doc.get('id')!r}, expected {project_id!r}")

    if doc.get("profile") != PROFILE:
        raise ReferenceInvalid(f"{path}: profile is {doc.get('profile')!r}, expected {PROFILE!r}")
    for unmet in ("ui_in_unmet", "uio_in_unmet"):
        if _int_field(doc, unmet, path, 0, 255):
            raise ReferenceInvalid(
                f"{path}: {unmet} is {doc[unmet]}: requested input bits were not applied"
            )

    clocks = _int_field(doc, "clocks", path, 1)  # an empty span would match anything
    reset_clocks = _int_field(doc, "reset_clocks", path, 0)
    ui_in = _int_field(doc, "ui_in", path, 0, 255)
    uio_in = _int_field(doc, "uio_in", path, 0, 255)
    clock_hz = _int_field(doc, "clock_hz", path, 1)
    repo, commit = _key_identity(doc, path)

    dump = doc.get("dump")
    if not isinstance(dump, str) or not dump or Path(dump).name != dump or dump in (".", ".."):
        raise ReferenceInvalid(f"{path}: dump {dump!r} is not a file name beside reference.json")
    sha = doc.get("dump_sha256")
    if not isinstance(sha, str) or len(sha) != 64:
        raise ReferenceInvalid(f"{path}: dump_sha256 {sha!r} is not a SHA-256 hex digest")
    dump_path = path.parent / dump
    try:
        raw = dump_path.read_bytes()
        samples = gzip.decompress(raw) if dump.endswith(".gz") else raw
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile) as e:
        raise ReferenceInvalid(f"{path}: cannot read dump {dump_path}: {e}") from e
    actual = hashlib.sha256(samples).hexdigest()
    if actual != sha.lower():
        raise ReferenceInvalid(
            f"{path}: dump_sha256 {sha} does not match the uncompressed {dump} ({actual})"
        )
    if clocks > len(samples):
        raise ReferenceInvalid(f"{path}: clocks {clocks} exceeds the dump's {len(samples)} bytes")
    return Reference(
        clocks, reset_clocks, ui_in, uio_in, clock_hz, samples, path, actual, repo, commit
    )


def _key_identity(doc: dict, path: Path) -> tuple[str, str]:
    """`key.repo` and `key.commit`: where the simulated sources came from."""
    key = doc.get("key")
    if not isinstance(key, dict):
        raise ReferenceInvalid(f"{path}: key is {key!r}, expected an object with repo and commit")
    repo, commit = key.get("repo"), key.get("commit")
    if not isinstance(repo, str) or not repo:
        raise ReferenceInvalid(f"{path}: key.repo is {repo!r}, expected a repository")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ReferenceInvalid(f"{path}: key.commit is {commit!r}, expected a 40-digit commit")
    return repo, commit


def check_matches(ref: Reference, project: Project, reset_clocks: int) -> None:
    """Refuse a reference made from other sources or under other inputs than the build's.

    The build's sources are `project`'s repository at its commit (the manifest's), its
    inputs `project.ui_in` and `project.uio_in`, its reset `reset_clocks` clocks long.
    Raises `ReferenceMismatch` naming the first field that differs and the reference file.
    """
    for name, theirs, ours in (
        ("repo", ref.repo, project.repo),
        ("commit", ref.commit, project.commit),
        ("ui_in", f"0x{ref.ui_in:02x}", f"0x{project.ui_in:02x}"),
        ("uio_in", f"0x{ref.uio_in:02x}", f"0x{project.uio_in:02x}"),
        ("reset_clocks", ref.reset_clocks, reset_clocks),
    ):
        if theirs != ours:
            raise ReferenceMismatch(
                f"{project.id}: reference {name} {theirs} differs from the build's "
                f"{ours} ({ref.path})"
            )


def _first_difference(a: bytes, b: bytes) -> int | None:
    """Index of the first byte where equal-length `a` and `b` differ, or None."""
    for start in range(0, len(a), _COMPARE_BLOCK):
        end = start + _COMPARE_BLOCK
        if a[start:end] != b[start:end]:
            return next(i for i in range(start, min(end, len(a))) if a[i] != b[i])
    return None


def compare(rec: Recording, ref_samples: bytes, flagged: bool) -> Verdict:
    """Compare a recording with the reference span `ref_samples`, byte for byte.

    A recording that is not intact, or does not cover the whole span, is `inconclusive`
    whatever its bytes are: only a complete, checksummed recording can be `exact` or not.
    An empty span proves nothing, so it is `inconclusive` too.
    """
    if not rec.ok:
        return Verdict("inconclusive", None, f"recording not usable: {rec.problem}")
    span = len(ref_samples)
    if span == 0:
        return Verdict("inconclusive", None, "the reference span is empty")
    if len(rec.samples) < span:
        return Verdict(
            "inconclusive",
            None,
            f"recording has {len(rec.samples)} clocks, the reference span is {span}",
        )
    diff = _first_difference(rec.samples[:span], ref_samples)
    if diff is None:
        return Verdict("exact", None, "")
    got, want = rec.samples[diff], ref_samples[diff]
    detail = f"first difference at clock {diff}: uo_out 0x{got:02x}, reference 0x{want:02x}"
    if flagged:
        return Verdict("nondeterministic", diff, f"{detail} (pre-screen flagged the design)")
    return Verdict("mismatch", diff, detail)


def compare_crc(crc: int, ref_span: bytes, flagged: bool) -> Verdict:
    """The at-speed check's verdict: its CRC-32 of the first N `uo_out` bytes against the CRC
    of the reference span `ref_span` (its first N bytes).

    `exact` when equal; otherwise `mismatch`, or `nondeterministic` for a design the pre-screen
    flagged, as in `compare`. A CRC does not say where the outputs differ, so
    `first_diff_clock` is always None. An empty span proves nothing: `inconclusive`. A check
    that did not report a CRC is `inconclusive` too, decided by its caller.
    """
    if not ref_span:
        return Verdict("inconclusive", None, "the reference span is empty")
    want = zlib.crc32(ref_span)
    if crc == want:
        return Verdict("exact", None, "")
    detail = f"CRC-32 over {len(ref_span)} clocks: board 0x{crc:08x}, reference 0x{want:08x}"
    if flagged:
        return Verdict("nondeterministic", None, f"{detail} (pre-screen flagged the design)")
    return Verdict("mismatch", None, detail)
