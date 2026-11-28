# SPDX-License-Identifier: Apache-2.0
"""The demo build's SoC with a real project, in Verilator, its UART captured.

`run(sources, demo_json, until, max_cycles)` builds `HarnessSoC` on the LiteX simulation
platform (`platform()`) with a simulation slot (`ProjectSlot(sim_clock=True)`: no MMCM, the
bench drives the project clock), compiles the firmware (`firmware/`, in the ROM:
`tt_harness.soc.firmware`, with its pinned RISC-V GCC), generates the Verilog
(with VexRiscv's), verilates it with the project's sources and the harness
`tt_harness/sim/soc_main.cpp`, and runs it. The harness drives the 50 MHz system clock and the
project clock at `clock_hz` of `demo.json` (not at all for 0), decodes the UART at 115200 baud
and streams the bytes; `until` is called with the text so far (decoded as UTF-8, bad bytes
replaced) after every chunk and the simulation stops as soon as it returns True, or after
`max_cycles` system cycles. `start` builds the same and returns a running `Session` instead:
bytes written to it go to the SoC's UART input (serial_rx, 8N1 at the same baud), so a test
can talk to the firmware's console (`tt_harness.host.demo_console.Console`).

LiteX's own simulation build (`SimPlatform.build`) is not used: its C++ modules need
libevent and json-c, and its UART is a stream model, not the serial line.

Files under `out_dir`:

    litex/            the Builder's output: software/ (the firmware, the
                      generated headers, with the firmware's `demo_json.h` and
                      `firmware_config.h`), csr.csv, gateware/ (the Verilog and the ROM and
                      RAM init files the simulation reads)
    obj/              Verilator build directory
    sim.log           Verilator, make, compiler and simulation output
    uart.bin          every byte received on the UART
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from litex.build.generic_platform import Pins, Subsignal
from litex.build.io import CRG
from litex.build.sim import SimPlatform
from migen import ClockSignal, Signal

from tt_harness import tools, verilate
from tt_harness.core.slot import ProjectSlot
from tt_harness.fetch import Sources
from tt_harness.soc import core, firmware

SYS_CLK_HZ = 50_000_000
FB_SIZE = (320, 240)
TOP = "harness_sim"
HARNESS = Path(__file__).resolve().parent.parent / "sim" / "soc_main.cpp"
RUN_TIMEOUT_S = 1800
EXIT_CYCLE_LIMIT = 3
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_IO = (
    ("sys_clk", 0, Pins(1)),
    ("sys_rst", 0, Pins(1)),
    ("serial", 0, Subsignal("tx", Pins(1)), Subsignal("rx", Pins(1))),
    ("project_clk", 0, Pins(1)),
    ("project_clk_enable", 0, Pins(1)),
)


class SimError(RuntimeError):
    """Building or running the SoC simulation failed; `log` holds the full output."""

    def __init__(self, message: str, log: Path) -> None:
        super().__init__(f"{message} (log: {log})")
        self.log = log


@dataclass(frozen=True)
class SimResult:
    uart: bytes  # every byte received
    reached_until: bool  # `until` returned True (else the cycle limit ended the run)
    log: Path

    @property
    def text(self) -> str:
        return self.uart.decode("utf-8", errors="replace")

    @property
    def plain(self) -> str:
        """`text` without ANSI escape sequences and carriage returns."""
        return plain(self.text)


def plain(text: str) -> str:
    """`text` without ANSI escape sequences (LiteX software may colour its output) and carriage returns."""
    return _ANSI.sub("", text).replace("\r", "")


def platform() -> SimPlatform:
    """The LiteX simulation platform: `sys_clk`, `sys_rst`, `serial`, `project_clk` and
    `project_clk_enable` (an output: the slot's clock enable, which gates the bench's clock)."""
    return SimPlatform("SIM", list(_IO))


def build_soc(sources: Sources, demo_json: bytes, atspeed_clocks: int):
    """`HarnessSoC` for `sources`' project on the simulation platform, with its CRG;
    `atspeed_clocks` is N of the firmware's boot at-speed check."""
    project = sources.project
    entry = core.demo_entry(demo_json, project.shuttle)
    if project.address is not None and entry.address != project.address:
        raise ValueError(
            f"demo.json is for address {entry.address}; {project.id} is at {project.address}"
        )
    plat = platform()
    slot = ProjectSlot(project.top_module, Signal(), 0, entry.clock_hz, sim_clock=True)
    soc = core.HarnessSoC(
        plat,
        SYS_CLK_HZ,
        slot,
        FB_SIZE,
        demo_json,
        project.id,
        with_audio=False,
        with_readback=True,
        pmods=project.pmods,
        reference_ui_in=project.ui_in,
        atspeed_clocks=atspeed_clocks,
    )
    soc.crg = CRG(plat.request("sys_clk"), rst=plat.request("sys_rst"))
    soc.comb += [
        ClockSignal("project").eq(plat.request("project_clk")),
        # The bench gates its project clock with the slot's registered clock enable, through
        # a model of ProjectClock's CE synchroniser and BUFGCE (soc_main.cpp).
        plat.request("project_clk_enable").eq(slot.clock_enable_x),
    ]
    return soc


def _generate(
    soc,
    litex_dir: Path,
    *,
    fb_probes: Sequence[int],
    boot_demo_json: bytes | None,
) -> Path:
    """Compile the firmware into the ROM and write the Verilog; return the gateware
    directory."""
    builder = firmware.FirmwareBuilder(
        soc,
        fb_probes=fb_probes,
        demo_json=boot_demo_json,
        output_dir=str(litex_dir),
        compile_gateware=False,
        build_bundle=False,
    )
    builder.build(build=False, run=False)
    gateware = Path(builder.gateware_dir)
    fragment = soc.get_fragment()
    soc.platform.finalize(fragment)
    output = soc.platform.get_verilog(fragment, name=TOP)
    with contextlib.chdir(gateware):  # the memory init files are written to the cwd
        output.write(f"{TOP}.v")
    return gateware


class Session:
    """A running simulation: `write` sends bytes to the SoC's UART (serial_rx), `read`
    returns what it sent (serial_tx). `Transport` of `tt_harness.host.demo_console`."""

    def __init__(self, proc: subprocess.Popen, uart, host_w: int, project: str, log: Path):
        self.proc = proc
        self._uart = uart
        self._host_w = host_w
        self.project = project
        self.log = log
        self.received = bytearray()

    def write(self, data: bytes) -> None:
        if self._host_w < 0:
            raise EOFError("the UART input is closed")
        view = memoryview(data)
        while view:
            try:
                n = os.write(self._host_w, view)
            except BrokenPipeError as e:
                raise EOFError(f"the simulation has ended (log: {self.log})") from e
            view = view[n:]

    def close_input(self) -> None:
        """The UART input's end of file: serial_rx stays idle from now on."""
        if self._host_w >= 0:
            os.close(self._host_w)
            self._host_w = -1

    def read(self, timeout_s: float) -> bytes:
        ready, _, _ = select.select([self._uart], [], [], max(timeout_s, 0))
        if not ready:
            return b""
        chunk = os.read(self._uart.fileno(), 4096)
        if not chunk:
            self.proc.wait()
            raise EOFError(
                f"the simulation ended with status {self.proc.returncode} (log: {self.log})"
            )
        self.received += chunk
        return chunk

    def close(self, uart_file: Path | None = None) -> None:
        """Stop the simulation (if it still runs) and release its pipes."""
        self.close_input()
        try:
            if self.proc.poll() is None:
                verilate.kill_group(self.proc)
            self.proc.wait()
        finally:
            self._uart.close()
            if uart_file is not None:
                uart_file.write_bytes(bytes(self.received))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def start(
    sources: Sources,
    demo_json: bytes,
    atspeed_clocks: int,
    max_cycles: int,
    *,
    out_dir: Path | None = None,
    fb_probes: Sequence[int] = (),
    boot_demo_json: bytes | None = None,
    reboot_at_cycle: int | None = None,
) -> Session:
    """Build the simulation as `run` does and start it; the caller talks to it over the
    returned `Session` and must `close` it (a `with` block does)."""
    if out_dir is None:
        out_dir = tools.REPO / "build" / "soc-sim" / sources.project.macro
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log = out_dir / "sim.log"
    for stale in (log, out_dir / "uart.bin"):
        stale.unlink(missing_ok=True)

    soc = build_soc(sources, demo_json, atspeed_clocks)
    gateware = _generate(
        soc,
        out_dir / "litex",
        fb_probes=fb_probes,
        boot_demo_json=boot_demo_json,
    )
    extra = [Path(f) for f, *_ in soc.platform.sources if str(f).endswith(".v")]
    extra.append(gateware / f"{TOP}.v")
    try:
        binary = verilate.build(sources, TOP, HARNESS, extra, out_dir / "obj", log)
    except verilate.ToolError as e:
        raise SimError(e.message, log) from e

    clock_hz = soc.demo_entry.clock_hz
    cmd = [
        str(binary),
        "--sys-hz",
        str(SYS_CLK_HZ),
        "--project-hz",
        str(clock_hz),
        "--baud",
        str(core.UART_BAUD),
        "--max-cycles",
        str(max_cycles),
    ]
    # The UART bytes come on pipes of their own: Verilator prints its messages on stdout.
    uart_r, uart_w = os.pipe()
    host_r, host_w = os.pipe()
    cmd += ["--uart-fd", str(uart_w), "--uart-in-fd", str(host_r)]
    if reboot_at_cycle is not None:
        cmd += ["--reboot-cycle", str(reboot_at_cycle)]
    uart = os.fdopen(uart_r, "rb", buffering=0)
    try:
        with log.open("a") as err:
            err.write("$ " + " ".join(cmd) + "\n")
            err.flush()
            proc = subprocess.Popen(
                cmd,
                cwd=gateware,
                stdout=err,
                stderr=err,
                pass_fds=(uart_w, host_r),
                env=dict(os.environ, TMPDIR=str(verilate.scratch_dir())),
                start_new_session=True,
            )
    except BaseException:
        uart.close()
        os.close(host_w)
        raise
    finally:
        os.close(uart_w)
        os.close(host_r)
    return Session(proc, uart, host_w, sources.project.id, log)


def run(
    sources: Sources,
    demo_json: bytes,
    atspeed_clocks: int,
    until: Callable[[str], bool],
    max_cycles: int,
    *,
    out_dir: Path | None = None,
    timeout_s: float = RUN_TIMEOUT_S,
    fb_probes: Sequence[int] = (),
    boot_demo_json: bytes | None = None,
    reboot_at_cycle: int | None = None,
) -> SimResult:
    """Simulate the SoC with `sources`' project; see the module docstring.

    `fb_probes`: the
    framebuffer pixels (`y * width + x`) the firmware reports in its `fb` console lines.
    `boot_demo_json`, for tests of the firmware's check at boot: the bytes embedded in the
    firmware instead of `demo_json` (which the build still validates). Nothing is sent to
    the SoC's UART: serial_rx stays idle. `reboot_at_cycle`: a soft reboot, the SoC's reset
    asserted again for 16 system cycles from that system cycle (registers without a reset
    and the memories keep their contents, as with LiteX's `ctrl` reset on a board).

    Raises `SimError` if the build fails, the harness reports an error, or the run takes
    longer than `timeout_s` of wall time without `until` or the cycle limit ending it.
    """
    session = start(
        sources,
        demo_json,
        atspeed_clocks,
        max_cycles,
        out_dir=out_dir,
        fb_probes=fb_probes,
        boot_demo_json=boot_demo_json,
        reboot_at_cycle=reboot_at_cycle,
    )
    session.close_input()
    reached = False
    deadline = time.monotonic() + timeout_s
    timed_out = False
    ended = False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            try:
                chunk = session.read(left)
            except EOFError:
                ended = True
                break
            if not chunk:
                timed_out = True
                break
            if until(session.received.decode("utf-8", errors="replace")):
                reached = True
                break
    finally:
        session.close(session.log.parent / "uart.bin")
    received = bytes(session.received)
    if timed_out:
        raise SimError(
            f"{sources.project.id}: no end after {timeout_s} s of wall time", session.log
        )
    if not reached and (not ended or session.proc.returncode != EXIT_CYCLE_LIMIT):
        raise SimError(
            f"{sources.project.id}: the simulation ended with status {session.proc.returncode} "
            f"after {len(received)} UART bytes",
            session.log,
        )
    return SimResult(received, reached, session.log)
