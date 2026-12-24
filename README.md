# tt-harness-handheld-vga

An FPGA harness for running [Tiny Tapeout](https://tinytapeout.com/) demo designs on
handheld-console-shaped FPGA boards.

**Status: plans 1 and 2 are done.** Plan 1 (the spikes): the compare build runs a Tiny
Tapeout VGA design on a Digilent Arty A7-35T, records its `uo_out` every clock and checks it
byte for byte against a reference simulation; all eight designs of the first test pool are
`exact` on hardware with both toolchains. Plan 2: the demo build runs one design at its real
clock under a RISC-V management SoC that plays the design's `demo.json`, with gamepad
emulation, VGA capture into a framebuffer, a virtual 7-segment display and the audio filter;
on the Arty, with both toolchains, all eight designs pass the at-speed check and their
framebuffer read-backs each equal a frame of the simulation. The results:

- [Spike A: the compare build over the whole test pool](docs/results/2026-11-spike-a-compare-build.md)
- [Spike B: the project clock under both toolchains](docs/results/2026-11-spike-b-project-clock.md)
- [Spike C: synthesis of the Game Bub MCU link](docs/results/2026-11-spike-c-gamebub-link-synthesis.md)
- [Plan 2: the demo builds of the first pool on the Arty](docs/results/2026-12-demo-build-arty.md)

The screen, buttons and sound of the consoles below are plan 3; the all-shuttle sweep is
plan 4.

The harness wraps an unmodified Tiny Tapeout project (`tt_um_*`, the standard
`ui_in` / `uo_out` / `uio_*` / `clk` / `rst_n` interface) and connects it to the board the
way the [VGA Playground](https://github.com/TinyTapeout/vga-playground) connects it to a
browser:

| Tiny Tapeout side | Board side |
|---|---|
| Tiny VGA Pmod on `uo_out` | the console's screen |
| Gamepad Pmod on `ui_in[6:4]` (latch, clock, data) | the console's buttons |
| Audio Pmod on `uio[7]` | the console's speaker / headphones |
| 7-segment display on `uo_out` | a virtual 7-segment display drawn on screen |

A small RISC-V SoC in the harness (LiteX) handles management. In the first stage each
bitstream contains the harness and one design built together; a later stage puts the design
in a reconfigurable region so harness and demos can be built and loaded separately.

## Targets

- **Game Bub** (XC7A100T) is the v0 target.
- **Digilent Arty A7** is the development and test target (boards on fpgas.online).
- Other handheld-console FPGA boards are intended later.

## Toolchains

Both [Xilinx Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html)
and the open-source [openXC7](https://github.com/openXC7) flow
([Yosys](https://github.com/YosysHQ/yosys),
[nextpnr-xilinx](https://github.com/openXC7/nextpnr-xilinx),
[Project X-Ray](https://github.com/f4pga/prjxray)).

[`uv run scripts/setup_toolchains.py`](scripts/setup_toolchains.py) installs the
open-source tools into `.toolchains/`; see [`docs/toolchains.md`](docs/toolchains.md).

## Quick start

Everything runs through [uv](https://docs.astral.sh/uv/). The fast tests need nothing but
`uv sync`:

```sh
uv sync
uv run pytest -m "not toolchain and not vivado" -q -W error -rs
```

Tests marked `toolchain` need `.toolchains/`, tests marked `vivado` need Vivado, and tests
marked `board` use a real board and run only with `--board`.

The `tt-harness` command (`uv run tt-harness --help`) has these sub-commands:

| Sub-command | Design | `demo.json` | Board | Other input | Prints |
|---|---|---|---|---|---|
| `fetch` | one | no | no | none | source root path |
| `reference` | one | no | no | none | Verilator `uo_out` dump path |
| `build-compare` | one | no | no | none | timing-gated compare bitstream path |
| `build-demo` | one | yes | no | shared reference | gated demo bitstream path |
| `verdict` | one | no | no | UART recording | verdict JSON |
| `run-compare` | one | no | yes | shared reference | board run verdict JSON |
| `run-demo` | one | yes | yes | shared reference | at-speed and framebuffer verdicts JSON |
| `pool-sim` | first test pool | no | no | none | simulation verdict per design |

`run-demo` names its board by the [fpgas.online](https://fpgas.online) broker's id
(`--board-id ps1:pi3`; host, port and UART follow from
[`tt_harness/host/broker.py`](tt_harness/host/broker.py)) and claims it through the broker
before it loads anything. Its framebuffer verdicts, `outside_reference` and
`--extend-reference` included, are in [`docs/registers.md`](docs/registers.md), "The
framebuffer verdict".

One build, with the open flow, after installing the tools:

```sh
uv run scripts/setup_toolchains.py
uv run tt-harness build-compare tt08/tt_um_tinytapeout_logo_screensaver --board arty --toolchain openxc7
```

The first test pool in simulation, eight designs at once:

```sh
uv run tt-harness pool-sim --clocks 1300000 --jobs 8
```

Two sibling checkouts are read as files (never imported), found through these
environment variables:

| Variable | Default | Holds | Repository |
|---|---|---|---|
| `TT_VIDEOS_REPO` | `~/github/TinyTapeout/tinytapeout-vga-videos` | design manifest | [tinytapeout-vga-videos](https://github.com/mithro/tinytapeout-vga-videos) |
| `TT_REFERENCE_DIR` | `~/github/TinyTapeout/tt-harness-fpga-vga/work/reference` | shared reference simulations | [tt-harness-fpga-vga](https://github.com/mithro/tt-harness-fpga-vga) |

The sub-commands that also take them as options:

| Option | Overrides | Sub-commands |
|---|---|---|
| `--videos-repo` | `TT_VIDEOS_REPO` | `fetch` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `reference` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `build-compare` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `build-demo` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `verdict` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `run-compare` |
| `--videos-repo` | `TT_VIDEOS_REPO` | `run-demo` |
| `--reference-dir` | `TT_REFERENCE_DIR` | `build-demo` |
| `--reference-dir` | `TT_REFERENCE_DIR` | `verdict` |
| `--reference-dir` | `TT_REFERENCE_DIR` | `run-compare` |
| `--reference-dir` | `TT_REFERENCE_DIR` | `run-demo` |

`pool-sim` reads the two variables only.

## Documentation

| Document | Subject |
|---|---|
| [`docs/arty-boards.md`](docs/arty-boards.md) | the Arty A7 boards on fpgas.online |
| [`docs/demo-runner.md`](docs/demo-runner.md) | the Tiny Tapeout demo board's demo runner |
| [`docs/gamebub-hardware.md`](docs/gamebub-hardware.md) | verified Game Bub hardware facts |
| [`docs/gamebub-mcu-protocol.md`](docs/gamebub-mcu-protocol.md) | the Game Bub MCU-to-core protocol |
| [`docs/test-designs.md`](docs/test-designs.md) | the test designs and reference data |
| [`docs/toolchains.md`](docs/toolchains.md) | installing and using the FPGA toolchains |
| [`docs/cdc-constraints.md`](docs/cdc-constraints.md) | the clock-domain crossing constraints the FPGA build must apply |
| [`docs/registers.md`](docs/registers.md) | the demo build's CSR map and the rules for its firmware |
| [`docs/superpowers/specs/2026-11-23-tt-harness-handheld-vga-design.md`](docs/superpowers/specs/2026-11-23-tt-harness-handheld-vga-design.md) | the design specification |
| [`docs/superpowers/plans/2026-11-23-plan-1-spikes.md`](docs/superpowers/plans/2026-11-23-plan-1-spikes.md) | plan 1: the spikes |
| [`docs/superpowers/plans/2026-11-25-plan-2-core-soc-arty-demo.md`](docs/superpowers/plans/2026-11-25-plan-2-core-soc-arty-demo.md) | plan 2: the core SoC and Arty demo |
| [`docs/results/2026-11-first-hardware-run.md`](docs/results/2026-11-first-hardware-run.md) | the first hardware run |
| [`docs/results/2026-11-spike-a-compare-build.md`](docs/results/2026-11-spike-a-compare-build.md) | Spike A: the compare build |
| [`docs/results/2026-11-spike-a-compare-build-9b-timing.md`](docs/results/2026-11-spike-a-compare-build-9b-timing.md) | Spike A after Task 9b: timing per domain |
| [`docs/results/2026-11-spike-a-compare-build-9c-timing.md`](docs/results/2026-11-spike-a-compare-build-9c-timing.md) | Spike A after Task 9c: timing per domain |
| [`docs/results/2026-11-spike-b-project-clock.md`](docs/results/2026-11-spike-b-project-clock.md) | Spike B: the project clock |
| [`docs/results/2026-11-spike-c-gamebub-link-synthesis.md`](docs/results/2026-11-spike-c-gamebub-link-synthesis.md) | Spike C: the Game Bub MCU link |
| [`docs/results/2026-12-demo-build-arty.md`](docs/results/2026-12-demo-build-arty.md) | plan 2: the demo builds of the first pool on the Arty |

## Licence

Apache-2.0. See `LICENSE`.

## Development

```sh
uv sync
uv run tt-harness --version
uv run pytest -m "not toolchain and not vivado"
```

### Tests

The two suites, the ones every merge runs:

| Suite | Command |
|---|---|
| fast | `uv run pytest -m "not toolchain and not vivado" -n 16 -q -W error` |
| full | `uv run pytest -n 16 -q -W error` |

The fast suite builds no bitstream and takes about a minute. The full suite adds the tests
marked `toolchain` (they need `.toolchains/`) and `vivado` (they need Vivado), which build
bitstreams. [`tests/conftest.py`](tests/conftest.py) puts all of those in one xdist group,
`fpga`, and [`pyproject.toml`](pyproject.toml)'s `addopts` makes `--dist loadgroup` the
default, so one worker runs them one after the other: one FPGA build at a time, each with at
most 16 cores, whatever `-n` is. Every build of a test goes into its own directory under
pytest's `--basetemp` (`tmp/pytest/`), never a fixed one.

Tests marked `slow` (exhaustive simulation sweeps) are skipped unless `--run-slow` is given or
`-m` names `slow`; run them before merging changes to the code they cover, for example for
the slot and the at-speed check:

```sh
uv run pytest tests/test_slot.py tests/test_atspeed.py tests/test_atspeed_abort.py tests/test_atspeed_pins.py \
    tests/test_atspeed_random.py tests/test_crossing.py tests/test_slot_order.py tests/test_cdc_structure.py \
    --run-slow -m "not vivado" -n 16 -q -W error
```

Tests marked `board` use a real board and run only with `--board`.
