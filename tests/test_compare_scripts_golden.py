# SPDX-License-Identifier: Apache-2.0
"""The compare build's clock scripts are byte for byte the stored ones.

The derived-clock code is shared with the demo build (`tt_harness.project_clocks`); the
plan-1 compare build must not change. A difference here is never fixed by rewriting the
golden files: find what changed the compare build's scripts.
"""

from __future__ import annotations

import pytest
from compare_scripts_golden import GOLDEN, render

RENDERED = render()


def test_every_golden_file_is_rendered_and_every_rendering_is_stored() -> None:
    stored = sorted(p.name for p in GOLDEN.iterdir() if not p.name.startswith("roots-"))
    assert stored == sorted(RENDERED)
    # Vivado and nextpnr scripts for every plan, and the derived-clock fixtures.
    assert sum(n.startswith("vivado-clocks-") for n in RENDERED) == 5
    assert sum(n.startswith("prepack-") for n in RENDERED) == 5
    assert sum(n.startswith("classify-") for n in RENDERED) >= 3


@pytest.mark.parametrize("name", sorted(RENDERED))
def test_the_rendering_is_the_golden_file(name: str) -> None:
    assert RENDERED[name] == (GOLDEN / name).read_text()
