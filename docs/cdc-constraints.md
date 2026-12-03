# Constraints the FPGA build must apply

The demo build has two clock domains, `sys` and `project`, which meet only in
[`tt_harness/core/slot.py`](../tt_harness/core/slot.py),
[`tt_harness/core/atspeed.py`](../tt_harness/core/atspeed.py) and the SoC's `HarnessCore`
([`tt_harness/soc/core.py`](../tt_harness/soc/core.py): `vga_settings_x`, `vga_timing_x`,
`sevenseg_x` and the framebuffer), through the blocks of
[`tt_harness/core/cdc.py`](../tt_harness/core/cdc.py). `hold`, `dst`, `req` and `ack_o` are the
registers of each `MultiBitCrossing`; `rst_req` and the two reset flops are in the slot; the gate
is [`tt_harness/input_gate.py`](../tt_harness/input_gate.py). The same list is in the module
docstring of [`cdc.py`](../tt_harness/core/cdc.py). The two flows are
[Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html) and
[openXC7](https://github.com/openXC7) (synthesis by [Yosys](https://github.com/YosysHQ/yosys));
installing them is in [`docs/toolchains.md`](toolchains.md).

The registers are marked in the netlist where they are made (`tt_cdc` = `source` or
`sync`, [`cdc.py`](../tt_harness/core/cdc.py) "The named registers, marked in the netlist"),
and the demo build ([`tt_harness/demo_build.py`](../tt_harness/demo_build.py)) reads the
marks; neither keeps a second list of names.

- `set_max_delay -datapath_only` of one period of the faster of `sys` and `project`
  (`demo_build.budget_ns`: 20 ns for a project clock up to 50 MHz), in both directions:
  - from each `hold` register to its `dst` register;
  - from each `req`, `ack_o` and single-bit synchroniser source to its first synchroniser
    flop;
  - from `rst_req` to the `FDCE` `CLR` pins.
- `LOCKED` is an output of the MMCM with no clock: no tool times it, and it reaches only
  synchronisers ([`slot.py`](../tt_harness/core/slot.py),
  [`clocking.py`](../tt_harness/core/clocking.py)).
- In [openXC7](https://github.com/openXC7), which has no `set_max_delay`: nextpnr-xilinx's
  worst data-path delay of each clock pair is checked against the same budget.
- Every other path between `sys` and `project` fails the build, in both flows.
- `osc` (the 100 MHz oscillator) clocks only the divider that makes `sys`: `osc` and `sys`
  are related, their paths are timed at the real edge spacing, and they are not a crossing.
- A clock the project derives from one of its own flip-flops on `project` (a root, such as
  `ttsky26a/tt_um_algofoogle_dottee`'s `vsync` clocking its frame counter) is in the
  **project family** with `project`. The rule for crossings is exactly this:
  - a path between two clocks of the project family is not a crossing. It is timed as the
    compare build times pclk and its project clocks
    ([`tt_harness/project_clocks.py`](../tt_harness/project_clocks.py)):
    - in Vivado, by the root's generated clock (`-edges {1 3 5}` for a `register` root,
      `-divide_by 1` for a `derived` one) and `project_clocks.vivado_constraints`' bounds;
    - in openXC7, against one project period, or half of it when either clock has a
      falling-edge user or the root is not of the `register` class. This budget is a
      limitation, recorded in every openXC7 build record with a derived clock
      (`demo_build.LIMIT_DERIVED_CLOCK`): "openXC7: derived clock on general routing: root
      insertion delay and skew not included in the family-path budget; hold not checked".
      Vivado times the root's generated clock with its insertion delay and is not affected;
  - every path between a clock of the project family and `sys` or `osc` is a crossing,
    unchanged. It must start at a `tt_cdc` `source` register and end at a `sync` one, at
    the budget, in both flows. A derived-to-sys path with no mark fails the build
    (`test_a_path_from_a_derived_clock_to_sys_is_still_a_crossing` and
    `test_vivado_still_refuses_an_unmarked_path_from_a_derived_clock_to_sys` in
    [`tests/test_demo_build.py`](../tests/test_demo_build.py)).
- A root must come from the project clock and be signed off by
  `project_clocks.classify`. A root on a flip-flop clocked by `sys`, a top-level input, a
  flip-flop with an asynchronous set or clear, or any other logic fails the build, in both
  flows.
- The framebuffer (`Framebuffer` in `vga.py`, written in `project`, read in `sys`) must be
  block RAM, whose two ports are clocked separately: in distributed RAM the read would be
  an unsynchronised path from `project`, which the crossing check refuses.
- Never `set_clock_groups` or a blanket false path: they override max-delay.
- `ASYNC_REG` on every synchroniser pair and on both reset flops.
- No `SRL16` / `SRLC32` on any crossing, in either flow
  ([Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html),
  [openXC7](https://github.com/openXC7)).
- The checks to run:
  - the gate ([`tt_harness/input_gate.py`](../tt_harness/input_gate.py)) on the
    [Yosys](https://github.com/YosysHQ/yosys) netlist of the [openXC7](https://github.com/openXC7)
    flow, with the `BUFGCE` output net as `expected`, `("BUFGCE",)` as `allowed_trace` and
    `("MMCME2_ADV", "CLKOUT0")` as `clock_sources` and `allowed_source`;
  - [`vivado_tcl`](../tt_harness/input_gate.py) on the design routed by
    [Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html), read
    by [`parse_vivado`](../tt_harness/input_gate.py);
  - two cases per flow that must be rejected: `pin_ena` from a `sys` register, and a LUT on
    `rst_req` -> `CLR` (saved-report tests in
    [`tests/test_demo_build.py`](../tests/test_demo_build.py) and
    [`tests/test_input_gate.py`](../tests/test_input_gate.py));
  - the cross-domain path report lists only the held buses and the synchroniser inputs
    (`demo_netlist.netlist_crossings` on the Yosys netlist, and every endpoint of each clock
    pair in Vivado).
