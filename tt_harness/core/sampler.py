# SPDX-License-Identifier: Apache-2.0
"""Sampler for a Tiny Tapeout project's `uo_out`.

`UoSampler` matches [`VgacapUoSampler`](https://github.com/mithro/vgacap/blob/a3777734b0b93db11e55122d1dd80d631e1b894e/rtl/vgacap_uo_sampler.py)
in [vgacap](https://github.com/mithro/vgacap), contributed in
[PR 104](https://github.com/mithro/vgacap/pull/104) and merged as
[a3777734b0b93db11e55122d1dd80d631e1b894e](https://github.com/mithro/vgacap/commit/a3777734b0b93db11e55122d1dd80d631e1b894e)
on 2026-12-24. The two have the same ports, reset values, timing, 32-bit wrapping
count and width check; only the Verilog signal names differ.
`VGACAP_COMMIT` is that commit.
"""

from __future__ import annotations

from migen import If, Module, Signal

VGACAP_COMMIT = "a3777734b0b93db11e55122d1dd80d631e1b894e"


class UoSampler(Module):
    """Registers `uo` when `strobe` is high.

    In the cycle after a strobe, `data` holds the sampled value and `valid` is high for that
    one cycle. `count` is the number of samples taken so far (wrapping at 2**32).
    """

    def __init__(self, width: int = 8) -> None:
        if width < 1:
            raise ValueError(f"width must be at least 1, got {width}")
        self.uo = Signal(width)
        self.strobe = Signal()
        self.data = Signal(width)
        self.valid = Signal()
        self.count = Signal(32)

        self.sync += [
            self.valid.eq(self.strobe),
            If(
                self.strobe,
                self.data.eq(self.uo),
                self.count.eq(self.count + 1),
            ),
        ]
