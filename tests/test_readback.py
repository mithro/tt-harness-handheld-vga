# SPDX-License-Identifier: Apache-2.0
"""The framebuffer read-back (`tt_harness.host.readback`): the framed block, the PNG, the
reference frames cut from a `uo_out` dump and their decimation, and the match.

The dumps here are made by `_dump`, a 640x480@60 design written out line by line (positive
syncs, vsync changing at the start of a line, as the tt-vga template and the DVD screensaver
do), whose picture moves by one colour step every frame.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from tt_harness.core import vga
from tt_harness.host import readback
from tt_harness.host.readback import BlockError, Picture

FB = (320, 240)
H_ACTIVE, H_FRONT, H_SYNC, H_BACK = 640, 16, 96, 48
V_ACTIVE, V_FRONT, V_SYNC, V_BACK = 480, 10, 2, 33
H_TOTAL = H_ACTIVE + H_FRONT + H_SYNC + H_BACK
V_TOTAL = V_ACTIVE + V_FRONT + V_SYNC + V_BACK
CLOCK_HZ = 25_175_000


def colour(x: int, y: int, frame: int) -> int:
    """Design frame `frame`'s colour at (x, y): never black, a new picture every frame."""
    return (x // 8 + 3 * (y // 4) + 5 * frame) % 63 + 1


def uo(colour6: int, hsync: int, vsync: int) -> int:
    """`uo_out` for a 6-bit colour {r1 r0 g1 g0 b1 b0} and the two sync pins."""
    r, g, b = vga.unpack(colour6)
    return (
        (r >> 1)
        | (g >> 1) << 1
        | (b >> 1) << 2
        | vsync << 3
        | (r & 1) << 4
        | (g & 1) << 5
        | (b & 1) << 6
        | hsync << 7
    )


def _dump(frames: int, skip_lines: int = 0) -> bytes:
    """`frames` whole design frames of `uo_out`, one byte per clock, starting `skip_lines`
    lines into frame 0."""
    out = bytearray()
    for k in range(frames):
        for y in range(V_TOTAL):
            vs = int(V_ACTIVE + V_FRONT <= y < V_ACTIVE + V_FRONT + V_SYNC)
            if y < V_ACTIVE:
                line = bytes(uo(colour(x, y, k), 0, vs) for x in range(H_ACTIVE))
            else:
                line = bytes([uo(0, 0, vs)]) * H_ACTIVE
            line += bytes([uo(0, 0, vs)]) * H_FRONT
            line += bytes([uo(0, 1, vs)]) * H_SYNC
            line += bytes([uo(0, 0, vs)]) * H_BACK
            out += line
    return bytes(out[skip_lines * H_TOTAL :])


# the block -----------------------------------------------------------------------------


def test_block_round_trip_and_layout() -> None:
    pic = Picture(3, 2, bytes([0, 1, 2, 61, 62, 63]))
    block = readback.encode_block(pic)
    magic, version, width, height, length = struct.unpack_from("<4sBHHI", block)
    assert (magic, version, width, height, length) == (b"TTFB", 1, 3, 2, 6)
    assert block[13:19] == pic.pixels
    (crc,) = struct.unpack_from("<I", block, 19)
    assert crc == zlib.crc32(block[4:19]), (
        "the CRC covers the header after the magic, and the pixels"
    )
    assert len(block) == readback.block_length(block[: readback.HEADER.size]) == 23
    assert readback.decode_block(block) == pic


def test_truncated_block_is_refused() -> None:
    block = readback.encode_block(Picture(4, 4, bytes(range(16))))
    for cut in (1, 5, 13, 20, len(block) - 1):
        with pytest.raises(BlockError, match="truncated"):
            readback.decode_block(block[:cut])


def test_block_with_a_bad_crc_is_refused() -> None:
    block = bytearray(readback.encode_block(Picture(4, 4, bytes(range(16)))))
    block[20] ^= 0x01
    with pytest.raises(BlockError, match="CRC"):
        readback.decode_block(bytes(block))


@pytest.mark.parametrize(
    "header, problem",
    [
        (struct.pack("<4sBHHI", b"TTFX", 1, 4, 4, 16), "magic"),
        (struct.pack("<4sBHHI", b"TTFB", 2, 4, 4, 16), "version"),
        (struct.pack("<4sBHHI", b"TTFB", 1, 4, 4, 15), "length"),
        (struct.pack("<4sBHHI", b"TTFB", 1, 0, 4, 0), "size"),
    ],
)
def test_malformed_header_is_refused(header: bytes, problem: str) -> None:
    with pytest.raises(BlockError, match=problem):
        readback.block_length(header)


def test_a_pixel_over_6_bits_is_refused() -> None:
    pixels = bytes([0, 64, 0, 0])
    body = struct.pack("<BHHI", 1, 2, 2, 4) + pixels
    block = b"TTFB" + body + struct.pack("<I", zlib.crc32(body))
    with pytest.raises(BlockError, match="6 bits"):
        readback.decode_block(block)


def test_png_holds_the_picture(tmp_path: Path) -> None:
    pic = Picture(2, 2, bytes([vga.pack(3, 0, 0), vga.pack(0, 3, 0), vga.pack(0, 0, 3), 63]))
    path = readback.write_png(pic, tmp_path / "fb.png")
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, kind = struct.unpack(">IIBB", data[16:26])
    assert (width, height, depth, kind) == (2, 2, 8, 2)  # 8-bit RGB
    idat = data[data.index(b"IDAT") + 4 : data.index(b"IEND") - 8]
    rows = zlib.decompress(idat)
    assert rows == b"\x00" + bytes([255, 0, 0, 0, 255, 0]) + b"\x00" + bytes(
        [0, 0, 255] * 1 + [255] * 3
    )


# the reference frames and their decimation ------------------------------------------------


def test_reference_capture_is_classified_from_the_dump() -> None:
    cap = readback.reference_capture(_dump(3), CLOCK_HZ, *FB)
    assert cap == readback.Capture(
        name="640x480@60",
        divider=1,
        h_offset=H_SYNC + H_BACK,
        v_offset=V_SYNC + V_BACK,
        h_step=2,
        v_step=2,
        width=640,
        height=480,
        hsync_positive=True,
        vsync_positive=True,
    )


def test_a_dump_without_video_has_no_capture() -> None:
    assert readback.reference_capture(bytes(500_000), CLOCK_HZ, *FB) is None


def test_reference_frames_follow_the_capture_convention() -> None:
    dump = _dump(4, skip_lines=100)
    cap = readback.reference_capture(dump, CLOCK_HZ, *FB)
    frames = readback.reference_frames(dump, cap)
    # The first vsync edge is in design frame 0 (the dump starts at its line 100); every
    # later one has a whole frame after it except the last, which the dump ends inside.
    assert len(frames) == 3
    for i, frame in enumerate(frames):
        assert (frame.width, frame.height) == (640, 480)
        # Rows count from the hsync edges after the vsync edge (VgaCapture's convention):
        # row Y is design line Y + 1 of the next design frame, and the last row is blank.
        k = i + 1
        for y in (0, 1, 200, 478):
            row = frame.pixels[y * 640 : (y + 1) * 640]
            assert row == bytes(colour(x, y + 1, k) for x in range(640)), (i, y)
        assert frame.pixels[479 * 640 :] == bytes(640)


def test_decimation_is_the_first_pixel_of_each_step_group() -> None:
    full = Picture(640, 480, bytes((x * 7 + y * 3) % 64 for y in range(480) for x in range(640)))
    small = readback.decimate(full, 2, 2, *FB)
    assert (small.width, small.height) == FB
    for y in (0, 1, 119, 239):
        for x in (0, 1, 160, 319):
            assert small.pixels[y * 320 + x] == full.pixels[(2 * y) * 640 + 2 * x]


def test_decimation_crops_to_the_top_left_and_leaves_the_rest_black() -> None:
    full = Picture(800, 600, bytes([7]) * (800 * 600))
    small = readback.decimate(full, 3, 3, *FB)  # 800/3 = 267 columns, 600/3 = 200 rows
    assert readback.covered(full, 3, 3, *FB) == (267, 200)
    assert small.pixels[199 * 320 + 266] == 7
    assert small.pixels[199 * 320 + 267] == 0
    assert small.pixels[200 * 320] == 0


def test_decimation_of_a_synthetic_dump_keeps_every_second_pixel_and_row() -> None:
    # Pixel (x, y) of the decimated frame is the design's (2x, 2y + 1) (its row 0 is line 1).
    # The hardware capture itself is compared with `decimate` in tests/test_vga.py,
    # `test_capture_with_steps_stores_the_host_decimation`.
    dump = _dump(3)
    cap = readback.reference_capture(dump, CLOCK_HZ, *FB)
    full = readback.reference_frames(dump, cap)[0]
    small = readback.decimate(full, cap.h_step, cap.v_step, *FB)
    for y in (0, 5, 239):
        for x in (0, 3, 319):
            assert small.pixels[y * 320 + x] == colour(2 * x, 2 * y + 1, 1)


# the match -------------------------------------------------------------------------------


def _readback_of(dump: bytes, index: int) -> Picture:
    cap = readback.reference_capture(dump, CLOCK_HZ, *FB)
    return readback.decimate(readback.reference_frames(dump, cap)[index], 2, 2, *FB)


def test_readback_matches_reference_frame() -> None:
    dump = _dump(5)
    got = _readback_of(dump, 2)
    match = readback.framebuffer_match(got, dump, CLOCK_HZ, flagged=False)
    assert match.verdict.kind == "exact"
    assert (match.frame, match.differing_pixels) == (2, 0)
    assert match.compared_pixels == 320 * 240
    assert match.reference_frames == 4
    # A moving picture: the best match is the right frame, and it is not every frame.
    pixels = bytearray(got.pixels)
    for i in range(0, 300, 3):
        pixels[i] ^= 0x15
    worse = readback.framebuffer_match(Picture(320, 240, bytes(pixels)), dump, CLOCK_HZ, False)
    assert worse.verdict.kind == "mismatch"
    assert (worse.frame, worse.differing_pixels) == (2, 100)
    assert "frame 2" in worse.verdict.detail and "100 of 76800" in worse.verdict.detail


def test_flagged_design_framebuffer_mismatch_is_nondeterministic() -> None:
    dump = _dump(3)
    got = Picture(320, 240, bytes(320 * 240))
    match = readback.framebuffer_match(got, dump, CLOCK_HZ, flagged=True)
    assert match.verdict.kind == "nondeterministic"
    exact = readback.framebuffer_match(_readback_of(dump, 0), dump, CLOCK_HZ, flagged=True)
    assert exact.verdict.kind == "exact"


def test_a_reference_without_a_known_mode_is_inconclusive() -> None:
    match = readback.framebuffer_match(Picture(320, 240, bytes(76800)), bytes(10**6), 1, False)
    assert match.verdict.kind == "inconclusive"
    assert match.frame is None and match.differing_pixels is None
