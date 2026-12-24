# Demo builds of the first pool on the Arty, 2026-12-03

The demo bitstream of each of the eight designs of the first test pool
([`tt_harness/pool.py`](../../tt_harness/pool.py)) was loaded on an Arty A7-35T and checked
over its console by [`scripts/demo_pool_run.py`](../../scripts/demo_pool_run.py) `run`.
There were 20 loads: every design built with
[Vivado](https://www.amd.com/en/products/software/adaptive-socs-and-fpgas/vivado.html) and with
[openXC7](https://github.com/openXC7), and the two designs with asynchronous resets loaded
twice on each.

- **At-speed check:** `exact` on all 20 loads.
- **Mode:** `640x480@60` on all 20.
- **Read-back:** 3 of 20 were `exact` against the shared reference: the gamepad design's two
  loads, and dottee's load 16, whose read-back is all black. The other 17 were read after the
  13 whole frames that reference spans (6,000,000 clocks, about 14 frame times), and every
  one is `exact` against a 12 s simulation (`longmatch`): 0 of 76,800 pixels differ.
- **Gamepad check:** both builds of the gamepad design saw the scripted `a` step and the
  console's `start` press change the picture, each inside its window.
- **First attempt:** it stopped at load 1 on a host parsing bug, the UART's configuration
  noise before the boot line. The bug was fixed in
  [`a19491e`](https://github.com/mithro/tt-harness-handheld-vga/commit/a19491e) and the run
  was repeated.

## Board

- Digilent Arty A7-35T, fpgas.online board `ps1:pi3`
  ([`docs/arty-boards.md`](../arty-boards.md)), host `ps1.fpgas.online`, port 10322.
- UART: `/dev/serial/by-id/usb-Digilent_Digilent_USB_Device_210319A43AD3-if01-port0`.
- The board was claimed through the fpgas.online broker's CLI,
  [`fpgas-online-mcp`](https://pypi.org/project/fpgas-online-mcp/) `fpgas-online`.
  - Right before each run, `fpgas-online status ps1:pi3` read `idle` with no signals.
  - The run's claim (`c-wfGDT0KKEbFu`) was for 92 min, until 04:22 UTC. The 20 loads took
    02:50 to 03:03 UTC.
  - It was released at the end; `fpgas-online claims` then showed no live claims.
- Earlier the same day, the status showed another SSH connection, then an upload in progress,
  for an hour. No claim was made until both were gone.

## Command

```
uv run python scripts/demo_pool_run.py run --board-id ps1:pi3 --known-hosts <file>
```

- The runner is [`scripts/demo_pool_run.py`](../../scripts/demo_pool_run.py) at
  [`a19491e`](https://github.com/mithro/tt-harness-handheld-vga/commit/a19491e).
- All 16 bitstreams were reused from their builds. Every build record has the same
  `flow_sha256`: `d1e945ee31db2eaa0e869480ec6451c781f9f21200f9afade27ea952f81ead65`.
- Each load goes through
  [`tt_harness/host/run.py`](../../tt_harness/host/run.py) `demo_session`:
  1. the activity check;
  2. upload;
  3. the console relay;
  4. [openFPGALoader](https://github.com/trabucayre/openFPGALoader);
  5. [`tt_harness/host/demo_console.py`](../../tt_harness/host/demo_console.py)
     `run_checks`.
- The non-exact read-backs were then matched by `demo_pool_run.py longmatch`. It runs a
  [Verilator](https://www.veripool.org/verilator/) simulation of 12 s of each design's time,
  whose first 6,000,000 clocks must equal the shared reference:
  - 302,100,000 clocks for the designs at 25.175 MHz;
  - 300,000,000 clocks for the two at 25 MHz, `ttihp0p3/tt_um_algofoogle_fun_vga_clock` and
    `ttihp25a/tt_um_algofoogle_vga`.

## Results

At-speed: 6,000,000 project clocks; the board's CRC is compared with the reference's. The
read-back is a 320x240 framebuffer, compared with the reference's frames decimated 2x2.

| # | Design | Toolchain | Load | Started (UTC) | Run time | Bitstream sha256 | At-speed | Mode | Read-back | Differing pixels | Frame | Longmatch | Longmatch frame | Longmatch differing pixels |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `tt07/tt_um_tinytapeout_dvd_screensaver` | Vivado | 1 | 02:50:04 | 38.4 s | `59175f9faec2…` | exact | 640x480@60 | mismatch | 3,322 | 12 | exact | 72 | 0 |
| 2 | `tt07/tt_um_tinytapeout_dvd_screensaver` | openXC7 | 1 | 02:50:43 | 38.2 s | `340740cef457…` | exact | 640x480@60 | mismatch | 3,322 | 12 | exact | 72 | 0 |
| 3 | `tt08/tt_um_tinytapeout_logo_screensaver` | Vivado | 1 | 02:51:21 | 38.2 s | `00636828abbe…` | exact | 640x480@60 | mismatch | 3,490 | 11 | exact | 74 | 0 |
| 4 | `tt08/tt_um_tinytapeout_logo_screensaver` | openXC7 | 1 | 02:51:59 | 38.3 s | `d92a76aa2c65…` | exact | 640x480@60 | mismatch | 3,444 | 12 | exact | 71 | 0 |
| 5 | `ttihp26a/tt_um_urish_rings` | Vivado | 1 | 02:52:38 | 38.5 s | `d9cf6123592c…` | exact | 640x480@60 | mismatch | 76,800 | 0 | exact | 72 | 0 |
| 6 | `ttihp26a/tt_um_urish_rings` | Vivado | 2 | 02:53:16 | 38.3 s | `d9cf6123592c…` | exact | 640x480@60 | mismatch | 76,800 | 0 | exact | 72 | 0 |
| 7 | `ttihp26a/tt_um_urish_rings` | openXC7 | 1 | 02:53:54 | 38.3 s | `ed322f87857d…` | exact | 640x480@60 | mismatch | 76,800 | 0 | exact | 69 | 0 |
| 8 | `ttihp26a/tt_um_urish_rings` | openXC7 | 2 | 02:54:33 | 38.6 s | `ed322f87857d…` | exact | 640x480@60 | mismatch | 76,800 | 0 | exact | 69 | 0 |
| 9 | `ttihp0p3/tt_um_algofoogle_fun_vga_clock` | Vivado | 1 | 02:55:11 | 38.3 s | `959d81f3ba09…` | exact | 640x480@60 | mismatch | 376 | 7 | exact | 71 | 0 |
| 10 | `ttihp0p3/tt_um_algofoogle_fun_vga_clock` | openXC7 | 1 | 02:55:49 | 38.2 s | `7cfef06f1e82…` | exact | 640x480@60 | mismatch | 376 | 8 | exact | 72 | 0 |
| 11 | `ttihp25a/tt_um_algofoogle_vga` | Vivado | 1 | 02:56:28 | 38.2 s | `f0d11965ce37…` | exact | 640x480@60 | mismatch | 373 | 4 | exact | 71 | 0 |
| 12 | `ttihp25a/tt_um_algofoogle_vga` | openXC7 | 1 | 02:57:06 | 38.1 s | `1ab1a1b15169…` | exact | 640x480@60 | mismatch | 373 | 4 | exact | 71 | 0 |
| 13 | `ttsky26a/tt_um_algofoogle_dottee` | Vivado | 1 | 02:57:44 | 38.4 s | `e6f4ff192cf3…` | exact | 640x480@60 | nondeterministic | 34,059 | 9 | exact | 70 | 0 |
| 14 | `ttsky26a/tt_um_algofoogle_dottee` | Vivado | 2 | 02:58:22 | 38.4 s | `e6f4ff192cf3…` | exact | 640x480@60 | nondeterministic | 34,059 | 9 | exact | 70 | 0 |
| 15 | `ttsky26a/tt_um_algofoogle_dottee` | openXC7 | 1 | 02:59:01 | 38.3 s | `faf334332ee5…` | exact | 640x480@60 | nondeterministic | 34,059 | 9 | exact | 70 | 0 |
| 16 | `ttsky26a/tt_um_algofoogle_dottee` | openXC7 | 2 | 02:59:39 | 38.4 s | `faf334332ee5…` | exact | 640x480@60 | exact | 0 | 8 | exact | 8 | 0 |
| 17 | `ttsky25a/tt_um_gamepad_pmod_demo` | Vivado | 1 | 03:00:17 | 60.6 s | `e4cabad4791c…` | exact | 640x480@60 | exact | 0 | 0 | not run | not run | not run |
| 18 | `ttsky25a/tt_um_gamepad_pmod_demo` | openXC7 | 1 | 03:01:18 | 60.6 s | `7834f20684de…` | exact | 640x480@60 | exact | 0 | 0 | not run | not run | not run |
| 19 | `ttihp25a/tt_um_2048_vga_game` | Vivado | 1 | 03:02:19 | 38.0 s | `2bd69057e91c…` | exact | 640x480@60 | mismatch | 226 | 0 | exact | 60 | 0 |
| 20 | `ttihp25a/tt_um_2048_vga_game` | openXC7 | 1 | 03:02:57 | 38.1 s | `89c6dbeaac18…` | exact | 640x480@60 | mismatch | 226 | 0 | exact | 60 | 0 |

- "Frame" is the best-matching frame of the shared reference's 13 whole frames (6,000,000
  clocks, about 14 frame times). "Longmatch frame" is the best-matching frame of the 12 s
  simulation's 713 to 718. Both are the first frame with 0 differing pixels, if there is one
  ([`tt_harness/host/readback.py`](../../tt_harness/host/readback.py)
  `framebuffer_match`).
- `nondeterministic` is the read-back's name for a mismatch on a design the pre-screen
  flagged ([`tt_harness/host/readback.py`](../../tt_harness/host/readback.py)). Dottee is
  flagged for its derived clock. The label comes from the flag alone: longmatch matched
  loads 13 to 15 exactly.
- The longmatch frames of loads 1 to 15 and 19 to 20, 60 to 74, are 1.00 s to 1.24 s into
  the simulation at 59.9 Hz. These designs' pictures move, so those read-backs could not
  match the shared reference.
- The gamepad design's picture does not change without input, so its read-back matched the
  shared reference's frame 0.
- **Dottee load 16 is weak evidence.**
  - Its read-back is all black: 0 of 76,800 pixels lit. Loads 13 to 15 have 42,612 lit.
  - It matched frame 8 of the shared reference, its first all-black frame. Longmatch, run
    afterwards (simulation only), also matched frame 8.
  - Dottee's 12 s simulation has 112 all-black frames of 718. They come in runs of every
    second frame: 8 to 20, 40 to 52, 72 to 84, 104 to 116, and so on. Frames 72 and 74, the
    nearest to loads 13 to 15's frame 70, are black.
  - So an all-black read-back is a frame the simulation has, near where the other loads
    were read. A black picture matches every black frame, though, so this load does not
    show which frame was read.
  - Evidence: `tmp/dottee-frames.log` from `tmp/dottee_frames.py`, not committed. It
    counts lit pixels per decimated frame and calls `long_match` directly, because
    `demo_pool_run.py longmatch` skips loads already `exact`.
- Every boot reports `sys_hz=50000000`, and every `clock` line `locked=1`. The project clock
  is per design:

  | Design | Loads | `clock_hz` | Achieved (Hz) |
  |---|---|---|---|
  | `tt07/tt_um_tinytapeout_dvd_screensaver` | 1 to 2 | 25,175,000 | 3,600,000,000/143 |
  | `tt08/tt_um_tinytapeout_logo_screensaver` | 3 to 4 | 25,175,000 | 3,600,000,000/143 |
  | `ttihp26a/tt_um_urish_rings` | 5 to 8 | 25,175,000 | 3,600,000,000/143 |
  | `ttihp0p3/tt_um_algofoogle_fun_vga_clock` | 9 to 10 | 25,000,000 | 25,000,000/1 |
  | `ttihp25a/tt_um_algofoogle_vga` | 11 to 12 | 25,000,000 | 25,000,000/1 |
  | `ttsky26a/tt_um_algofoogle_dottee` | 13 to 16 | 25,175,000 | 3,600,000,000/143 |
  | `ttsky25a/tt_um_gamepad_pmod_demo` | 17 to 18 | 25,175,000 | 3,600,000,000/143 |
  | `ttihp25a/tt_um_2048_vga_game` | 19 to 20 | 25,175,000 | 3,600,000,000/143 |

  3,600,000,000/143 Hz is 25,174,825 Hz. Each value is the same in the boot line, the
  `clock` line and the run record (`run.achieved_clock_hz`).
- All four loads of each async-reset design give one at-speed CRC: `0x5bec0e5f` for rings
  and `0x17000d98` for dottee.

### The gamepad check

Design `ttsky25a/tt_um_gamepad_pmod_demo`. Its
[`demo.json`](../../tests/data/demo/pool/ttsky25a-tt_um_gamepad_pmod_demo.json) holds `a`
from 15 s to 45 s after the release of reset. The console then presses `start` for
20,000 ms. Times are the firmware's `t_ms`.

| Toolchain | Release | First read by | Step window | Step read by | Step pixels changed | Step box x | Step box y | Press read by | Press held until | Press pixels changed | Press box x | Press box y |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Vivado | 242 | 8,756 | 15,242 to 45,242 | 23,485 | 1,204 | 16 to 309 | 46 to 161 | 30,903 | 43,744 | 224 | 164 to 293 | 120 to 135 |
| openXC7 | 242 | 8,757 | 15,242 to 45,242 | 23,496 | 1,204 | 16 to 309 | 46 to 161 | 30,923 | 43,756 | 224 | 164 to 293 | 120 to 135 |

## Finding: configuration noise before the boot line

The first attempt, at 02:44 UTC, stopped at load 1 (dvd_screensaver, Vivado) with
`ConsoleError: no answer: no boot report within 30 s`. The claim was released and no other
load ran.

- **The board worked.** Its console log showed the whole boot, all by `t_ms=241`:
  - `boot project=…`;
  - `demo ok`;
  - `atspeed … status=ok`;
  - `clock … locked=1`;
  - `mode … status=ok name=640x480@60`.
- **The cause.** While the FPGA was being configured, the UART received 91 bytes of noise
  with no newline after them. So the boot line arrived as `<noise>boot project=…`, and
  `wait_boot` matched only at the start of a line.
- **The fix,** [`a19491e`](https://github.com/mithro/tt-harness-handheld-vga/commit/a19491e).
  - `wait_boot` finds `boot project=` wherever it starts in a line.
  - [`tests/test_demo_console.py`](../../tests/test_demo_console.py)
    `test_the_boot_line_is_found_after_configuration_noise` feeds the 91 bytes seen, and the
    same bytes split by a newline. Both cases fail against the old behaviour.
- **The rerun did not exercise the fix.** 20 of 20 loads found their boot line, but none of
  the 20 console logs has any byte before `boot project=`. The noise did not come back, so
  the fix is covered only by the unit test, which uses the exact 91 bytes seen. The firmware
  and bitstreams did not change.
- **What is left of the first attempt.** The runner writes each load's console to
  `work/demo-pool/<shuttle>/<macro>/run-<toolchain>-<k>/console.log`, so the rerun's load 1
  overwrote the first attempt's log. "The board worked" above was read from that log before
  it was overwritten, and cannot be checked again. What remains:
  - the run log's section for the attempt: the claim, the `ConsoleError` and the release;
  - the 91-byte prefix, as hex in a local log and as `CONFIG_NOISE` in
    [`tests/test_demo_console.py`](../../tests/test_demo_console.py).

  The run log and the prefix log are in the worktree's `tmp/`, which is not committed.
- **A rerun overwrites the evidence of a failed run.** This is a gap in the runner
  ([`scripts/demo_pool_run.py`](../../scripts/demo_pool_run.py)), not fixed here: a failed
  load's run directory should be kept under its own name before the load is run again.

Every place the host waits for a line the board sends on its own, and whether noise can come
before it:

- **The boot line** (`wait_boot`): the first line after configuration. Noise can come before
  it, as seen; this is the case now fixed.
- **`demo ok` or `demo error`, the boot `atspeed` line, the `state … rst_n=1 source=enable`
  release** (`wait_boot`, `_boot_check`): no noise. They come after the boot line in the
  same stream, each after a newline, and nothing configures the FPGA in between.
- **The runner's release line, found again by the gamepad check**
  ([`scripts/demo_pool_run.py`](../../scripts/demo_pool_run.py) `_RELEASE`): no noise. It
  is the same `state` line, matched at a line start in the bytes received, after the boot
  line.
- **Resets that demo.json steps cause** ([`docs/demo-runner.md`](../demo-runner.md), "Steps"):
  no noise. They pulse the project's `rst_n` inside the FPGA; the SoC and its UART keep
  running and the FPGA is not configured again. The host also waits for no line after
  them.
- **The gamepad check's step and press**: no noise. These are console commands and the
  project's gamepad word, with no reset of the SoC. Every line read is the answer to a
  command sent after the boot.
- **The relay's `listening` line**
  ([`tt_harness/host/run.py`](../../tt_harness/host/run.py) `_Listening`): no noise. It
  comes from the board host before the load, not from the UART.

## Limitations

- **openXC7 derived clocks.** Every openXC7 build record with a derived project clock
  records `demo_build.LIMIT_DERIVED_CLOCK`
  ([`docs/cdc-constraints.md`](../cdc-constraints.md), line 45): "openXC7: derived clock on
  general routing: root insertion delay and skew not included in the family-path budget;
  hold not checked".
  - In this pool only `ttsky26a/tt_um_algofoogle_dottee` openXC7 has a derived clock, its
    root `project_clk0`.
  - Its loads 15 and 16 gave at-speed `exact`. Load 15's read-back is `exact` by
    longmatch.
  - Load 16's read-back is all black, so it is not counted here (see Results).
  - Vivado times the root's generated clock with its insertion delay and is not affected.
- **A signal that lands in the run's last steps.** The runner
  ([`scripts/demo_pool_run.py`](../../scripts/demo_pool_run.py)) releases the claim on
  SIGTERM, SIGHUP and Ctrl-C. From the first signal on, later ones are only recorded.
  - A residual window is parked: a *first* signal that arrives in `_claimed_run`'s
    `finally`, before `_hold_signals` completes, can skip the release.
  - The claim then expires by itself, within its length: 92 min for the full pool.
  - After SIGTERM, a supervisor's grace period must exceed 616 s: up to 316 s of session
    cleanup and up to 300 s for the release.

## Established and not established

Established, on this board, for the eight designs of the first pool:

- Both toolchains' demo bitstreams configure, boot the SoC and run `demo.json`.
- The project clock locks at the build's frequency, and the mode is `640x480@60`.
- The project's `uo_out` over the at-speed span equals the simulation's, by CRC.
- The read-back equals a frame of the simulation, 0 of 76,800 pixels differing, in all 20
  loads: loads 16 to 18 against the shared reference, the other 17 against the 12 s
  simulation (`longmatch`). Load 16's picture is all black and matches a black frame, which
  says little (see Results). How many pixels were lit was recorded only for loads 13 to 16.
- The gamepad path: a `demo.json` step and a console press both reach the project.
- Async-reset designs give the same at-speed CRC on every load.

Not established:

- **Other boards and conditions.** One board, `ps1:pi3`, one run of each load. Room
  temperature: not measured (remote board on `ps1.fpgas.online`).
- **At speed with changing inputs.** The at-speed check covers 6,000,000 project clocks
  under fixed inputs: about 0.24 s, with `ui_in` and `uio_in` held at their values before
  the first clock ([`tt_harness/reference.py`](../../tt_harness/reference.py)). Inputs
  changed only in the gamepad check, which compares pictures, not a CRC.
- **The whole picture.** The framebuffer is quarter size, 320x240: every second pixel of
  every second line. One frame is read per load, plus two more on the gamepad design.
- **Audio.** Simulated only
  ([`tests/test_audio.py`](../../tests/test_audio.py)). The Arty demo build has no audio
  output ([`tt_harness/boards/arty_demo.py`](../../tt_harness/boards/arty_demo.py),
  `with_audio=False`).
- **Seven-segment.** Simulated only
  ([`tests/test_sevenseg.py`](../../tests/test_sevenseg.py)). Every load read the duty
  values over the console (`seg`) into its run record, with `sevenseg_error` 0, but nothing
  compares them with a reference.

## What remains for Game Bub

Plan 3 ([plan 2, "Not in this plan"](../superpowers/plans/2026-11-25-plan-2-core-soc-arty-demo.md);
[spec, "Game Bub board layer"](../superpowers/specs/2026-11-23-tt-harness-handheld-vga-design.md)):

- the display: scan-out to the 480x800 portrait LCD ([`docs/gamebub-hardware.md`](../gamebub-hardware.md));
- sound: the audio filter's output as I2S to the DAC;
- the MCU link in the Game Bub build, with its CPU-side mailboxes;
- the `0xF2` overlay, which the firmware's menus need;
- the core package, `/cores/<Author.Name>/` with `core.json` and the `.bit`;
- builds for the Game Bub's FPGA, the XC7A100T, not the Arty's XC7A35T;
- a reachable Game Bub, which plan 2 leaves to the owner: without one, all of this is
  simulation only.
