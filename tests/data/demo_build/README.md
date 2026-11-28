# Demo build test data

Inputs and saved tool output for [`tests/test_demo_build.py`](../../test_demo_build.py) and
[`tests/test_cli_build_demo.py`](../../test_cli_build_demo.py), which test
[`tt_harness/demo_build.py`](../../../tt_harness/demo_build.py).

## demo.json fixtures

Single-project files, valid by [`tt_harness/demo/validate.py`](../../../tt_harness/demo/validate.py)
(`test_the_fixtures_are_valid_single_project_demo_json`).

| File | Project | Address | `clock_hz` |
|---|---|---|---|
| [`tt07-dvd-screensaver-25175000.json`](tt07-dvd-screensaver-25175000.json) | `tt07/tt_um_tinytapeout_dvd_screensaver` | 130 | 25175000 |
| [`tt08-logo-screensaver-31500000.json`](tt08-logo-screensaver-31500000.json) | `tt08/tt_um_tinytapeout_logo_screensaver` | 716 | 31500000 |

Both are pool designs. No pool design runs at 31.5 MHz natively; the logo screensaver is
run at that clock to build the second required frequency.

## Yosys crossing netlists

Made by [`scripts/demo_build_fixtures.py`](../../../scripts/demo_build_fixtures.py) with
[Yosys](https://github.com/YosysHQ/yosys) `synth_xilinx`, as the openXC7 flow runs it.

| File | Marked crossing | Read through an alias | Unmarked source | Unmarked reader |
|---|---|---|---|---|
| [`yosys-crossing-good.json`](yosys-crossing-good.json) | one `MultiBitCrossing` | its `dst` | none | none |
| [`yosys-crossing-bad.json`](yosys-crossing-bad.json) | one `MultiBitCrossing` | its `dst` | `project` counter | `sys` register |

## Fragments of a real build

Cut by [`scripts/demo_build_fragments.py`](../../../scripts/demo_build_fragments.py) from the
dvd_screensaver build at 25.175 MHz (after block RAM cut (a)), one directory per toolchain.

| File | Toolchain | Source | Kept |
|---|---|---|---|
| [`vivado-facts.log`](vivado-facts.log) | [Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html) 2025.2 | the build log | the `tt-harness` fact lines |
| [`vivado-check-timing.rpt`](vivado-check-timing.rpt) | Vivado 2025.2 | [`check_timing -verbose`](../../../tt_harness/demo_build.py) | all but four header lines |
| [`vivado-project-inputs.rpt`](vivado-project-inputs.rpt) | Vivado 2025.2 | the input gate's report | all |
| [`vivado-utilization.rpt`](vivado-utilization.rpt) | Vivado 2025.2 | [`report_utilization`](../../../tt_harness/demo_build.py) | all but four header lines |
| [`nextpnr.log`](nextpnr.log) | [openXC7](https://github.com/openXC7) 0.8.2 | the pre-pack script | `tt-harness clock:` lines |
| [`nextpnr.log`](nextpnr.log) | openXC7 0.8.2 | [nextpnr-xilinx](https://github.com/openXC7/nextpnr-xilinx) | `Max frequency` lines |
| [`nextpnr.log`](nextpnr.log) | openXC7 0.8.2 | nextpnr-xilinx | `Max delay` lines |
| [`nextpnr.log`](nextpnr.log) | openXC7 0.8.2 | nextpnr-xilinx | `Routing complete.` line |
| [`nextpnr.log`](nextpnr.log) | openXC7 0.8.2 | nextpnr-xilinx | `Device utilisation` block |
| [`yosys-utilization.txt`](yosys-utilization.txt) | [Yosys](https://github.com/YosysHQ/yosys) 0.71+77 | [`stat`](https://yosyshq.readthedocs.io/projects/yosys/en/latest/cmd/index_passes_status.html#stat-print-some-statistics) | all |
| [`yosys-project-inputs.json`](yosys-project-inputs.json) | Yosys 0.71+77 | the netlist | project input drivers |
| [`yosys-project-inputs.json`](yosys-project-inputs.json) | Yosys 0.71+77 | the netlist | project input clock chains |
| [`yosys-project-inputs.json`](yosys-project-inputs.json) | Yosys 0.71+77 | the netlist | project input clear drivers |
| [`dvd-top-instance.v`](dvd-top-instance.v) | [LiteX](https://github.com/enjoy-digital/litex) | the generated top | the project instance |
| [`dvd-top-instance.v`](dvd-top-instance.v) | LiteX | the generated top | the input nets' `assign`s |

## A build over the XC7A35T

| File | Toolchain | Kept | Build |
|---|---|---|---|
| [`nextpnr-over-35t.log`](nextpnr-over-35t.log) | [openXC7](https://github.com/openXC7) 0.8.2 | as `nextpnr.log` | dvd_screensaver at 25.175 MHz before block RAM cut (a) |

Cut with `scripts/demo_build_fragments.py --nextpnr-only nextpnr-over-35t.log --openxc7 DIR`.
[nextpnr-xilinx](https://github.com/openXC7/nextpnr-xilinx) placed and routed it with 34
RAMB36 and 37 RAMB18 (52.5 block RAM tiles, over the part's 50), so the part gate refuses it.

## MMCM dividers

Cut by [`scripts/demo_build_mmcm_fixtures.py`](../../../scripts/demo_build_mmcm_fixtures.py)
from bitstreams written by openXC7 0.8.2 and decoded with `bit2fasm`
([Project X-Ray](https://github.com/f4pga/prjxray)).

| File | Content | From |
|---|---|---|
| [`nextpnr-mmcm-dividers.json`](nextpnr-mmcm-dividers.json) | the decoded MMCM's non-zero divider fields | each setting's bitstream |
| [`openxc7-dvd-mmcm.fasm`](openxc7-dvd-mmcm.fasm) | the MMCM tile's lines | the dvd_screensaver build at 25.175 MHz |

The settings are the ten of [`scripts/mmcm_encoding_probe.py`](../../../scripts/mmcm_encoding_probe.py)
(spike B, for the `xc7a100tcsg324-1`,
[`docs/results/2026-11-spike-b-project-clock.md`](../../../docs/results/2026-11-spike-b-project-clock.md))
and the two demo builds (DIVCLK 1, MULT 9, DIV 35.75; DIVCLK 8, MULT 63, DIV 25).

## The stopped clock

[`tt07-dvd-screensaver-0.json`](tt07-dvd-screensaver-0.json) is the dvd_screensaver fixture
with `clock_hz` 0. The `stopped-` files are cut by `scripts/demo_build_fragments.py --prefix
stopped-` from its builds on 2026-11-29 (both passed), with the same content as the files
above of the same name; `stopped-dvd-top-instance.v` also has the project clock net's
`assign`.

| File | Toolchain |
|---|---|
| [`stopped-vivado-facts.log`](stopped-vivado-facts.log) | Vivado 2025.2 |
| [`stopped-vivado-check-timing.rpt`](stopped-vivado-check-timing.rpt) | Vivado 2025.2 |
| [`stopped-vivado-project-inputs.rpt`](stopped-vivado-project-inputs.rpt) | Vivado 2025.2 |
| [`stopped-vivado-utilization.rpt`](stopped-vivado-utilization.rpt) | Vivado 2025.2 |
| [`stopped-nextpnr.log`](stopped-nextpnr.log) | openXC7 0.8.2 |
| [`stopped-yosys-utilization.txt`](stopped-yosys-utilization.txt) | Yosys 0.71+77 |
| [`stopped-yosys-project-inputs.json`](stopped-yosys-project-inputs.json) | Yosys 0.71+77 |
| [`stopped-dvd-top-instance.v`](stopped-dvd-top-instance.v) | LiteX |
| [`stopped-cmt.fasm`](stopped-cmt.fasm) | openXC7 0.8.2 |

`stopped-cmt.fasm` is written by hand: neither build's decoded bitstream has a `CMT_` line,
so it holds a comment saying so and the first 20 lines of the openXC7 one.
