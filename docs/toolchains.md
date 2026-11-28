# Toolchains

How the FPGA toolchains for this repository are installed and used. Verified on
2026-11-23 on Debian 13 (x86_64) without root.

## Install

```sh
uv run scripts/setup_toolchains.py
```

Everything goes into `.toolchains/` inside the repository (gitignored, about 6.4 GB
including 1.2 GB of cached downloads in `.toolchains/.cache/`). Nothing is written to the
home directory, `/tmp` or system paths. The only host requirements are `uv` and
`unsquashfs` (Debian package `squashfs-tools`). Re-running the script is a no-op; delete a
component's `.installed` marker, or a chip database `.bin`, to redo that part.
`--only <component>...` installs a subset.

| Component | Version | Where | Download check |
|---|---|---|---|
| nextpnr-xilinx, Project X-Ray tools (`fasm2frames`, `xc7frames2bit`, `bit2fasm`, `bbasm`) and `prjxray-db` | openXC7 snap 0.8.2 | `.toolchains/openxc7/` | SHA-256 recorded here (none published upstream) |
| nextpnr-xilinx chip databases for `xc7a35tcsg324-1` and `xc7a100tcsg324-1` | built locally | `.toolchains/chipdb/<part>.bin` | n/a |
| Yosys 0.71+77, openFPGALoader 1.2.0 | OSS CAD Suite 2026-11-22 | `.toolchains/oss-cad-suite/` | SHA-256 published upstream |
| `riscv-none-elf-gcc` 14.2.0 (also aliased as `riscv64-unknown-elf-*`) | xPack 14.2.0-3 | `.toolchains/riscv-gcc/` | SHA-256 published upstream |

Notes on the openXC7 snap:

- It is unpacked with `unsquashfs`; snapd is not needed.
- It contains no Yosys, which is why the OSS CAD Suite is installed.
- Its binaries name a loader under `/snap/core20/` and its Python entry points have
  `/snap/openxc7/current` paths, so neither runs as unpacked. The setup script writes
  wrappers in `.toolchains/openxc7/bin/` that start the binaries through the host loader
  and rebuild the Python path. Use the wrappers, not the files under `squashfs-root/`.
- It ships no nextpnr chip databases. The setup script builds them with the snap's
  `bbaexport.py` and `bbasm` (about a minute per part, 88 MiB and 151 MiB). To add a part,
  append it to `CHIPDB_PARTS` in `scripts/setup_toolchains.py`. A chip database is specific
  to the speed grade in its name.

## Use

```sh
source scripts/env.sh
```

This sets `PATH`, `CHIPDB`, `PRJXRAY_DB_DIR` and `NEXTPNR_XILINX_PYTHON_DIR` (the names
LiteX's openXC7 backend reads) and points `TMPDIR` at `<repo>/tmp`.

The flow for one part, as run by the smoke test:

```sh
PART=xc7a100tcsg324-1
yosys -p "synth_xilinx -flatten -abc9 -arch xc7 -top blink; write_json blink.json" blink.v
nextpnr-xilinx --chipdb $CHIPDB/$PART.bin --xdc gamebub.xdc --freq 50 \
    --json blink.json --fasm blink.fasm
fasm2frames --part $PART --db-root $PRJXRAY_DB_DIR/artix7 blink.fasm > blink.frames
xc7frames2bit --part_file $PRJXRAY_DB_DIR/artix7/$PART/part.yaml --part_name $PART \
    --frm_file blink.frames --output_file blink.bit
```

### Clock constraints in nextpnr-xilinx

nextpnr-xilinx 0.8.2 accepts `create_clock` in the XDC without complaint but does not
apply it to the clock net behind the input buffer and BUFG: with `create_clock -period 10`
on the port (tried as `get_ports`, `get_nets` and with `-name`), the blink design was still
checked against the 12 MHz default. Pass `--freq <MHz>` as well, and check the
`PASS at <target> MHz` figure in the log rather than trusting the word PASS.

### Vivado

Vivado 2025.2 is installed system-wide and is not managed by this repository. Use it from
a subshell so its environment does not mix with the open-source tools:

```sh
(source /opt/xilinx/Vivado/2025.2/settings64.sh && vivado -mode batch -source build.tcl)
```

### The demo build

```sh
uv run tt-harness build-demo tt07/tt_um_tinytapeout_dvd_screensaver \
    --demo tests/data/demo_build/tt07-dvd-screensaver-25175000.json \
    --board arty --toolchain vivado    # or openxc7
```

It reads the design's shared reference (`TT_REFERENCE_DIR` or `--reference-dir`): the
reference's `clocks` is N of the firmware's boot at-speed check, built into
`info_atspeed_clocks` ([`docs/registers.md`](registers.md), "The boot at-speed check").

[`tt_harness/demo_build.py`](../tt_harness/demo_build.py) builds
[`HarnessSoC`](../tt_harness/soc/core.py) with one project for the Arty A7-35T
([`tt_harness/boards/arty_demo.py`](../tt_harness/boards/arty_demo.py)), with the firmware and
`demo.json` in its ROM, in either flow: [LiteX](https://github.com/enjoy-digital/litex)
writes the Verilog, then
[Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html) or
openXC7 ([Yosys](https://github.com/YosysHQ/yosys) and
[nextpnr-xilinx](https://github.com/openXC7/nextpnr-xilinx)) builds it. The output is under
`build/demo/<board>-<toolchain>/<shuttle>/<macro>/`; the bitstream `arty_demo.bit` is written
only when every gate below passes.

| Clock | Source | Buffer | Frequency |
|---|---|---|---|
| `osc` | `clk100` | BUFG | 100 MHz |
| `sys` | a flip-flop dividing `osc` | BUFG | 50 MHz |
| `project` | the slot's MMCME2_ADV | BUFGCE | `clock_hz`, within 0.1% |

| Gate | Vivado reads | Vivado requires | openXC7 reads | openXC7 requires |
|---|---|---|---|---|
| clocks constrained | `check_timing` | no item reported | the pre-pack script's clocks | a `ctx.addClock` per clock buffer |
| setup timing | setup slack per clock | slack of 0 or more | nextpnr-xilinx Fmax per clock | Fmax at or above the clock |
| hold timing | hold slack per clock | slack of 0 or more | nothing | nothing |
| crossings | every endpoint per clock pair | marked source to marked destination | the Yosys netlist | marked source to marked destination |
| crossing delay | `set_max_delay -datapath_only` | met | worst `Max delay` per clock pair | at most the budget |
| project inputs | the routed design | [`input_gate`](../tt_harness/input_gate.py) passes | the Yosys netlist | `input_gate` passes |
| part limits | routed utilisation | within `PART_LIMITS` | Yosys cells and placed bels | within `PART_LIMITS` |
| MMCM feedback | the decoded bitstream | CLKFBIN from CLKFBOUT | the decoded bitstream | CLKFBIN from CLKFBOUT |
| MMCM dividers | the routed MMCM's properties | the setting | the decoded bitstream | nextpnr-xilinx's encoding of the setting |

Vivado reads the routed MMCM's `COMPENSATION` back as `INTERNAL` for the direct feedback
loop, while the decoded bitstream of either flow has `COMP.Z_ZHOLD`; the decoded CLKFBIN
source is the gate, and a running Vivado build keeps the read-back in
`arty_demo.build.json` (`mmcm_readback`, absent from other builds).
Vivado's bitstream is not held to nextpnr-xilinx's divider encoding: the two encode an
odd-integer fractional divider differently
([`docs/results/2026-11-spike-b-project-clock.md`](results/2026-11-spike-b-project-clock.md)).

#### The stopped project clock

With `clock_hz` 0 the SoC has no MMCM and the slot ties the project clock net to 0
(`assign project_clk = 1'd0;` in the generated top, which the build requires). The gates
then run as follows.

| Gate | [Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html) requires | [openXC7](https://github.com/openXC7) requires |
|---|---|---|
| clocks constrained | exactly `osc` and `sys` | exactly `osc` and `sys` |
| clock constraint | [`VIVADO_CLOCKS`](../tt_harness/demo_scripts.py) | [`ctx.addClock`](https://github.com/openXC7/nextpnr-xilinx/blob/bc9b234634cf80756b04ad4ea5f8e7a83293c425/common/arch_pybindings_shared.h#L15-L16) |
| MMCM in the netlist | none | no clock buffer driven by an MMCM |
| untimed endpoints | [`check_timing`](../tt_harness/demo_build.py)'s "due to constant clock" | nextpnr-xilinx's [constant nets](https://github.com/openXC7/nextpnr-xilinx/blob/bc9b234634cf80756b04ad4ea5f8e7a83293c425/xilinx/pack.cc#L922-L942) |
| crossings | none | none |
| project input driver | a constant or a flip-flop | a constant or a flip-flop |
| project input flip-flop clock | `<const0>` on `C` | the constant bit `0` on `C` |
| project input flip-flop inversion | none | none |
| part limits | as running | as running |
| MMCM in the decoded bitstream | none | none |

`<const0>` is Vivado's ground net; `input_gate.yosys_constant_clocks` gives a Yosys
constant-0 clock bit the same name, so one check serves both flows. The record's
`limitations` say that the 0.1% check and the crossing budget do not apply, and that the
flip-flops on the constant clock are not timed. The dvd_screensaver build at `clock_hz` 0
(2026-11-29) passed in Vivado with 21 such endpoints.

[nextpnr-xilinx](https://github.com/openXC7/nextpnr-xilinx) packs the constant clock onto
one of its two [constant nets](https://github.com/openXC7/nextpnr-xilinx/blob/bc9b234634cf80756b04ad4ea5f8e7a83293c425/xilinx/pack.cc#L922-L942) (`$PACKER_VCC_NET` in the dvd_screensaver build) and
times that net at its 12 MHz default. The timing gate refuses a timed clock net it did not
constrain, so a running build fails on such a net. A stopped build has no project clock to
constrain: there the gate ignores the constant nets' `Max frequency` and `Max delay` lines
and notes them in `build.log` as not timed.

The crossing rules are in [`docs/cdc-constraints.md`](cdc-constraints.md). No false path and
no clock group is set in either flow; the constraints LiteX writes are deleted.

nextpnr-xilinx 0.8.2's chip database for `xc7a35tcsg324-1` offers 75 RAMB36 and 150
RAMB18, the die it shares with the XC7A50T; the part has 50 block RAM tiles. A design it
places and routes can be more than the part has, so the build checks the part's own limits
(`arty_demo.PART_LIMITS`).

## Smoke test

```sh
uv run pytest tests/toolchain -v -s
```

Builds `tests/toolchain/blink.v` for the Arty A7-35T (`xc7a35tcsg324-1`, 100 MHz) and the
Game Bub (`xc7a100tcsg324-1`, 50 MHz) through Yosys, nextpnr-xilinx, `fasm2frames` and
`xc7frames2bit`, then checks that timing passed at the intended frequency and that the
`.bit` has the standard header, the sync word and the full-device size. It skips when
`.toolchains/` is absent or incomplete. Outputs and one log per step are left in
`build/toolchain/<part>/`. The bitstreams have not been loaded onto hardware.

Result on 2026-11-23:

| Part | Bitstream | Achieved | Target |
|---|---|---|---|
| `xc7a35tcsg324-1` | 2 192 115 bytes | 249.00 MHz | 100 MHz |
| `xc7a100tcsg324-1` | 3 825 892 bytes | 259.74 MHz | 50 MHz |

## F4PGA: not installed

F4PGA for xc7 could not be installed. `uv run scripts/setup_toolchains.py --only f4pga`
reproduces the attempt; it is not part of the default install.

The script follows the upstream procedure (`chipsalliance/f4pga-examples` at `13f1119`,
`docs/getting.rst`): create the conda environment from `xc7/environment.yml`, then unpack
the arch-defs tarballs (`20220920-124259`, `007d1c1`: `install-xc7`, `xc7a50t_test` which
also covers the xc7a35t, and `xc7a100t_test`). It uses micromamba 2.10.0-0 with all conda
state under `.toolchains/f4pga/`. The environment cannot be solved:

1. With `environment.yml` as published (its only channel is `litex-hub`): `make`, `git`,
   `pip`, `lxml`, `simplejson`, `intervaltree` and `libgcc-ng >=11.2.0` do not exist.
   Upstream relies on the `defaults` channel that Miniconda adds implicitly.
2. With `conda-forge` added: `gcc-riscv64-elf-newlib 10.1.0` needs `cloog`, which needs
   `gmp ==5.1.2`, which does not exist; and `yosys 0.27_29` needs `zlib >=1.2.13,<1.3`,
   which conflicts with what `vtr-optimized` pulls in through `tbb`.
3. A dry run with the RISC-V GCC line removed still fails on the `yosys`/`zlib` conflict.

The arch-defs tarballs themselves are still downloadable (HTTP 200 on 2026-11-23). What
was not tried: Miniconda with Anaconda's `defaults` channel (its terms of service restrict
organisational use, and `gmp 5.1.2` may not be there either), hand-editing the pins, or
building VTR and the Yosys plugins from source. The solver output is kept in
`.toolchains/logs/f4pga-conda.log`.

## LiteX and Migen (Python)

`pyproject.toml` pins these from their Git repositories (recorded in `uv.lock`), as of
2026-11-23:

| Package | Pin |
|---|---|
| `litex`, `litex-boards` | tag `2026.08`, the newest LiteX release |
| `migen` | `m-labs/migen` master at `e19524c963a8342952840983047557707fbe0b6a` |

`pythondata-*` packages are only needed for SoC builds and are not installed yet.
