# SPDX-License-Identifier: Apache-2.0
"""The firmware build (`tt_harness.soc.firmware.FirmwareBuilder`), without a simulation.

- `test_firmware_builder_needs_the_pinned_gcc`: with the pinned RISC-V GCC missing the build
  is a `FileNotFoundError` naming its path, before anything is compiled (no GCC on PATH is
  ever used).
- `test_firmware_is_in_the_rom_and_the_bios_is_not_built` (`toolchain`): the overrides of
  LiteX's `Builder` took effect: no `bios.bin` is built, and the ROM's contents are
  `firmware.bin`, word for word, then zeros.
- `test_the_rom_holds_the_firmware_and_the_largest_shipped_demo` (`toolchain`): the image
  with the largest shipped `demo.json` (`tests/data/demo/valid/shipped-*.json`) embedded fits
  `core.ROM_SIZE` with at least an eighth free, and would not fit half of it (the ROM is the
  next power of two, not larger).
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest
from test_soc import _counter, demo

from tt_harness.soc import core, firmware, sim

SHIPPED = sorted((Path(__file__).parent / "data" / "demo" / "valid").glob("shipped-*.json"))


def _builder(tmp_path: Path, **kw) -> firmware.FirmwareBuilder:
    soc = sim.build_soc(_counter(), demo(), 1000)
    return firmware.FirmwareBuilder(
        soc, output_dir=str(tmp_path / "litex"), compile_gateware=False, build_bundle=False, **kw
    )


def test_firmware_builder_needs_the_pinned_gcc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "no-such-toolchain" / "bin"
    monkeypatch.setattr(firmware, "RISCV_GCC", missing)
    builder = _builder(tmp_path)
    with pytest.raises(FileNotFoundError, match=str(missing / "riscv64-unknown-elf-gcc")):
        builder.build(build=False, run=False)
    assert not (tmp_path / "litex" / "software").exists(), "nothing was generated"


@pytest.mark.toolchain
@pytest.mark.skipif(
    not (firmware.RISCV_GCC / f"{firmware.GCC_TRIPLE}-gcc").is_file(), reason="no RISC-V GCC"
)
def test_firmware_is_in_the_rom_and_the_bios_is_not_built(tmp_path: Path) -> None:
    builder = _builder(tmp_path)
    builder.build(build=False, run=False)
    software = tmp_path / "litex" / "software"
    assert not (software / "bios" / "bios.bin").exists(), "the BIOS was built"
    image = (software / "firmware" / "firmware.bin").read_bytes()
    image += b"\0" * (-len(image) % 4)
    words = list(struct.unpack(f"<{len(image) // 4}I", image))
    rom = list(builder.soc.rom.mem.init)  # what the gateware's ROM is initialised with
    assert len(rom) == core.ROM_SIZE // 4
    assert rom[: len(words)] == words
    assert not any(rom[len(words) :])


@pytest.mark.toolchain
@pytest.mark.skipif(
    not (firmware.RISCV_GCC / f"{firmware.GCC_TRIPLE}-gcc").is_file(), reason="no RISC-V GCC"
)
def test_the_rom_holds_the_firmware_and_the_largest_shipped_demo(tmp_path: Path) -> None:
    assert SHIPPED
    largest = max((p.read_bytes() for p in SHIPPED), key=len)
    builder = _builder(tmp_path, demo_json=largest)  # embedded as is: only its size matters
    builder.build(build=False, run=False)
    size = builder.image.stat().st_size
    print(f"ROM image with a {len(largest)}-byte demo.json: {size} of {core.ROM_SIZE} bytes")
    assert size <= core.ROM_SIZE - core.ROM_SIZE // 8
    assert size > core.ROM_SIZE // 2, (
        f"the image ({size} bytes) would fit a ROM of half the size: core.ROM_SIZE is meant to"
        " be the next power of two above it, not larger (block RAM is scarce on the A7-35T)"
    )
