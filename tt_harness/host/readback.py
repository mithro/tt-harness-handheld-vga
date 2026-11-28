# SPDX-License-Identifier: Apache-2.0
"""The demo build's framebuffer read-back: the framed block, a PNG of it, and its match
against the reference.

The block is what the firmware sends for the console command `fb` (`firmware/main.c`,
`docs/registers.md`, "Console commands"), little-endian:

    offset  size  field
    0       4     magic `TTFB`
    4       1     version, 1
    5       2     width
    7       2     height
    9       4     length: bytes of pixels, width * height
    13      N     the pixels, row-major (`y * width + x`), one byte each:
                  `{r[1:0], g[1:0], b[1:0]}`, red in bits 5:4 (`tt_harness.core.vga.pack`)
    13 + N  4     zlib CRC-32 of bytes 4 to 13 + N - 1 (the header after the magic, and the
                  pixels)

A block that is cut short, has another magic, version or length, a pixel over 6 bits, or a
CRC that does not match is a `BlockError`: the verdict is then `inconclusive`, never a guess.

The match. The reference is the per-clock `uo_out` dump (`tt_harness.verdict.Reference`).
Its VGA timing is measured from the sync pins (`measure`) and classified with
`tt_harness.core.vga.classify`, and the capture steps are chosen for the framebuffer's size
as the firmware chooses them (`firmware/vga_mode.c`, `step_for`): this is `Capture`, made from
the reference alone. `reference_frames` cuts every whole frame of the dump at the mode's full
size with the capture's own rules (`tt_harness.core.vga.VgaCapture`: pixel x of a row sampled
`h_offset + x * divider + divider // 2` clocks after the line's hsync leading edge, row y from
the `v_offset + y`-th hsync leading edge at or after the vsync leading edge). `decimate` then
makes the framebuffer-size picture: NEAREST, the first pixel of each `h_step` x `v_step`
group, `small[y][x] = full[y * v_step][x * h_step]`, cropped to the top left; that is what
the capture stores at those steps: `tests/test_vga.py`,
`test_capture_with_steps_stores_the_host_decimation`, replays the pool reference through the
Verilated `VgaCapture` at steps 2 and 3 and compares its stored buffers with `decimate`. No
box filter: the hardware does not average.

`framebuffer_match` compares the read-back with the decimation of every reference frame, over
the pixels the capture writes (`covered`), and keeps the best: the fewest differing pixels,
the earliest frame on a tie. For a still picture every frame is the same; for a moving one it
finds the frame the board was showing, if the reference has it. 0 differing pixels is
`exact`, more is `mismatch` (`nondeterministic` for a design the pre-screen flagged, as in
`tt_harness.verdict.compare`); no known mode or no whole frame in the reference is
`inconclusive`.
"""

from __future__ import annotations

import bisect
import struct
import zlib
from collections import Counter
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

from tt_harness.core import vga
from tt_harness.soc import limits
from tt_harness.verdict import Verdict

MAGIC = b"TTFB"
VERSION = 1
HEADER = struct.Struct("<4sBHHI")  # magic, version, width, height, length
TRAILER = struct.Struct("<I")  # CRC-32
CHANNEL = (0, 85, 170, 255)  # a 2-bit channel in 8 bits, for the PNG


class BlockError(ValueError):
    """A framebuffer block that is cut short or malformed, or whose CRC does not match."""


@dataclass(frozen=True)
class Picture:
    """A picture of 6-bit pixels `{r[1:0], g[1:0], b[1:0]}`, row-major."""

    width: int
    height: int
    pixels: bytes

    def __post_init__(self) -> None:
        if self.width < 1 or self.height < 1:
            raise ValueError(f"picture size {self.width}x{self.height}")
        if len(self.pixels) != self.width * self.height:
            raise ValueError(f"{len(self.pixels)} pixels for a {self.width}x{self.height} picture")

    def row(self, y: int) -> bytes:
        return self.pixels[y * self.width : (y + 1) * self.width]


# the block -----------------------------------------------------------------------------------


def encode_block(picture: Picture) -> bytes:
    """The block for `picture`, as the firmware sends it."""
    body = HEADER.pack(MAGIC, VERSION, picture.width, picture.height, len(picture.pixels))[4:]
    body += picture.pixels
    return MAGIC + body + TRAILER.pack(zlib.crc32(body))


def block_length(header: bytes) -> int:
    """The length of the whole block whose first `HEADER.size` bytes are `header`."""
    if len(header) < HEADER.size:
        raise BlockError(f"truncated: {len(header)} of the {HEADER.size} header bytes")
    magic, version, width, height, length = HEADER.unpack_from(header)
    if magic != MAGIC:
        raise BlockError(f"bad magic {magic!r}, expected {MAGIC!r}")
    if version != VERSION:
        raise BlockError(f"version {version}, expected {VERSION}")
    if width < 1 or height < 1:
        raise BlockError(f"picture size {width}x{height}")
    if length != width * height:
        raise BlockError(f"length {length} is not width * height = {width * height}")
    return HEADER.size + length + TRAILER.size


def decode_block(data: bytes) -> Picture:
    """The picture of a whole block, `data` holding exactly the block."""
    total = block_length(data[: HEADER.size])
    if len(data) < total:
        raise BlockError(f"truncated: {len(data)} of {total} bytes")
    if len(data) > total:
        raise BlockError(f"{len(data) - total} bytes after the block")
    _, _, width, height, _ = HEADER.unpack_from(data)
    (crc,) = TRAILER.unpack_from(data, total - TRAILER.size)
    actual = zlib.crc32(data[4 : total - TRAILER.size])
    if crc != actual:
        raise BlockError(f"bad CRC: the block says 0x{crc:08x}, its bytes give 0x{actual:08x}")
    pixels = data[HEADER.size : total - TRAILER.size]
    if max(pixels) > 0x3F:
        raise BlockError(f"a pixel over 6 bits: 0x{max(pixels):02x}")
    return Picture(width, height, bytes(pixels))


def write_png(picture: Picture, path: Path) -> Path:
    """`picture` as an 8-bit RGB PNG, each 2-bit channel times 85."""
    rgb = [bytes(CHANNEL[c] for c in vga.unpack(p)) for p in range(64)]
    raw = b"".join(
        b"\x00" + b"".join(rgb[p] for p in picture.row(y)) for y in range(picture.height)
    )

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    ihdr = struct.pack(">IIBBBBB", picture.width, picture.height, 8, 2, 0, 0, 0)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    return path


# the reference frames ------------------------------------------------------------------------


@dataclass(frozen=True)
class Timing:
    """The VGA timing of a dump, as `VgaTiming` measures it (the most common value of each)."""

    clocks_per_line: int
    lines_per_frame: int
    hsync_width: int
    vsync_lines: int
    hsync_positive: bool
    vsync_positive: bool


@dataclass(frozen=True)
class Capture:
    """The capture settings for a reference: the mode, its full size, and the steps that fit it
    in the framebuffer."""

    name: str
    divider: int
    h_offset: int
    v_offset: int
    h_step: int
    v_step: int
    width: int
    height: int
    hsync_positive: bool
    vsync_positive: bool


def _bit_table(bit: int) -> bytes:
    return bytes((v >> bit) & 1 for v in range(256))


_HSYNC = _bit_table(vga.BIT_HSYNC)
_VSYNC = _bit_table(vga.BIT_VSYNC)
_PIXEL = bytes(vga.pack(*vga.decode(v)[:3]) for v in range(256))


def _leading_edges(levels: bytes, active: int) -> list[int]:
    """The indices i >= 1 where `levels[i]` is `active` and `levels[i - 1]` is not."""
    pattern = bytes([1 - active, active])
    out = []
    i = levels.find(pattern)
    while i >= 0:
        out.append(i + 1)
        i = levels.find(pattern, i + 1)
    return out


def _most_common(values: list[int]) -> int | None:
    return Counter(values).most_common(1)[0][0] if values else None


def _edges(samples: bytes) -> tuple[bytes, bytes, int, int, list[int], list[int]]:
    hs, vs = samples.translate(_HSYNC), samples.translate(_VSYNC)
    # The sync pulse is the shorter phase; a tie is negative (as VgaTiming).
    h_act = 1 if hs.count(1) < len(hs) - hs.count(1) else 0
    v_act = 1 if vs.count(1) < len(vs) - vs.count(1) else 0
    return hs, vs, h_act, v_act, _leading_edges(hs, h_act), _leading_edges(vs, v_act)


def measure(samples: bytes) -> Timing | None:
    """The timing of a dump, or None without at least two of each sync's leading edges."""
    hs, vs, h_act, v_act, h_edges, v_edges = _edges(samples)
    if len(h_edges) < 2 or len(v_edges) < 2:
        return None
    clocks = _most_common([b - a for a, b in pairwise(h_edges)])
    widths = []
    for e in h_edges:
        end = hs.find(bytes([1 - h_act]), e)
        if end > 0:
            widths.append(end - e)
    lines, vlines = [], []
    for a, b in pairwise(v_edges):
        lines.append(bisect.bisect_left(h_edges, b) - bisect.bisect_left(h_edges, a))
        end = vs.find(bytes([1 - v_act]), a)
        if end > 0:
            vlines.append(bisect.bisect_left(h_edges, end) - bisect.bisect_left(h_edges, a))
    width, lpf, vl = _most_common(widths), _most_common(lines), _most_common(vlines)
    if width is None or vl is None:
        return None
    return Timing(clocks, lpf, width, vl, bool(h_act), bool(v_act))


def _step(size: int, fb: int) -> int:
    """`step_for` of firmware/vga_mode.c: the smallest step that fits `size` in `fb`, 1 to
    `VGA_MAX_STEP`."""
    return min(max(-(-size // fb), 1), limits.VGA_MAX_STEP)


def reference_capture(
    samples: bytes, clock_hz: int, fb_width: int, fb_height: int
) -> Capture | None:
    """The capture for a reference dump and a framebuffer size; None if it is no known mode."""
    t = measure(samples)
    if t is None:
        return None
    mode = vga.classify(
        t.clocks_per_line, t.lines_per_frame, t.hsync_width, t.vsync_lines, clock_hz
    )
    if mode is None:
        return None
    name = next(
        s.name
        for s in vga.MODES
        if s.width == mode.width
        and s.height == mode.height
        and s.v_total == t.lines_per_frame
        and t.clocks_per_line in tuple(s.h_total * d for d in s.dividers)
    )
    return Capture(
        name=name,
        divider=mode.divider,
        h_offset=mode.h_offset,
        v_offset=mode.v_offset,
        h_step=_step(mode.width, fb_width),
        v_step=_step(mode.height, fb_height),
        width=mode.width,
        height=mode.height,
        hsync_positive=t.hsync_positive,
        vsync_positive=t.vsync_positive,
    )


def reference_frames(samples: bytes, capture: Capture) -> list[Picture]:
    """Every whole frame of the dump at the mode's full size, one per vsync leading edge.

    A frame is whole when all its rows' lines are in the dump, before the next vsync leading
    edge, and every pixel's clock is in the dump.
    """
    hs, vs = samples.translate(_HSYNC), samples.translate(_VSYNC)
    h_edges = _leading_edges(hs, int(capture.hsync_positive))
    v_edges = _leading_edges(vs, int(capture.vsync_positive))
    d = capture.divider
    span = capture.width * d
    frames = []
    for k, v in enumerate(v_edges):
        first = bisect.bisect_left(h_edges, v) + capture.v_offset
        last = first + capture.height - 1
        if last >= len(h_edges):
            break
        if k + 1 < len(v_edges) and h_edges[last] >= v_edges[k + 1]:
            continue  # the next frame begins before this one's last row
        rows = []
        for line in range(first, last + 1):
            start = h_edges[line] + capture.h_offset + d // 2
            row = samples[start : start + span : d]
            if len(row) != capture.width:
                break
            rows.append(row.translate(_PIXEL))
        else:
            frames.append(Picture(capture.width, capture.height, b"".join(rows)))
    return frames


def covered(frame: Picture, h_step: int, v_step: int, width: int, height: int) -> tuple[int, int]:
    """The columns and rows of a `width` x `height` framebuffer the capture writes from
    `frame` at these steps (the rest is never written)."""
    return min(width, -(-frame.width // h_step)), min(height, -(-frame.height // v_step))


def decimate(frame: Picture, h_step: int, v_step: int, width: int, height: int) -> Picture:
    """`frame` in a `width` x `height` framebuffer: nearest, the first pixel of each step
    group, cropped to the top left; pixels the capture never writes are 0."""
    cols, rows = covered(frame, h_step, v_step, width, height)
    out = bytearray(width * height)
    for y in range(rows):
        src = frame.row(y * v_step)[: cols * h_step : h_step]
        out[y * width : y * width + cols] = src
    return Picture(width, height, bytes(out))


# the match ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class FramebufferMatch:
    verdict: Verdict  # first_diff_clock is always None: a picture has no clock
    frame: int | None  # the best reference frame, from 0
    differing_pixels: int | None  # in it, over `compared_pixels`
    compared_pixels: int
    reference_frames: int  # whole frames the reference has
    capture: Capture | None  # the reference's capture, as compared


def unusable(detail: str) -> FramebufferMatch:
    """No match could be made: `inconclusive`."""
    return FramebufferMatch(Verdict("inconclusive", None, detail), None, None, 0, 0, None)


def framebuffer_match(
    readback: Picture, ref_samples: bytes, clock_hz: int, flagged: bool
) -> FramebufferMatch:
    """Compare a read-back with the reference frames; see the module docstring."""
    capture = reference_capture(ref_samples, clock_hz, readback.width, readback.height)
    if capture is None:
        return unusable("the reference has no known VGA mode to cut frames from")
    frames = reference_frames(ref_samples, capture)
    if not frames:
        return replace(
            unusable(f"the reference has no whole {capture.name} frame"), capture=capture
        )
    cols, rows = covered(frames[0], capture.h_step, capture.v_step, readback.width, readback.height)
    best = None
    for i, frame in enumerate(frames):
        small = decimate(frame, capture.h_step, capture.v_step, readback.width, readback.height)
        diff = 0
        for y in range(rows):
            got, want = readback.row(y)[:cols], small.row(y)[:cols]
            if got != want:
                diff += sum(a != b for a, b in zip(got, want, strict=True))
        if best is None or diff < best[1]:
            best = (i, diff)
        if diff == 0:
            break
    index, diff = best
    compared = cols * rows
    detail = (
        f"best match: reference frame {index} of {len(frames)} ({capture.name}, decimated "
        f"by {capture.h_step}x{capture.v_step}): {diff} of {compared} pixels differ"
    )
    if diff == 0:
        kind = "exact"
    elif flagged:
        kind, detail = "nondeterministic", f"{detail} (pre-screen flagged the design)"
    else:
        kind = "mismatch"
    return FramebufferMatch(
        Verdict(kind, None, detail), index, diff, compared, len(frames), capture
    )


def best_frame(match: FramebufferMatch, ref_samples: bytes, width: int, height: int) -> Picture:
    """The decimated reference frame a match found."""
    if match.capture is None or match.frame is None:
        raise ValueError("the match has no reference frame")
    frame = reference_frames(ref_samples, match.capture)[match.frame]
    return decimate(frame, match.capture.h_step, match.capture.v_step, width, height)
