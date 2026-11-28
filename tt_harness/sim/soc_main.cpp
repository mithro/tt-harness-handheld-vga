// SPDX-License-Identifier: Apache-2.0
//
// Verilator harness for the demo build's SoC (tt_harness/soc/sim.py).
//
//     Vtop --sys-hz S --project-hz P --baud B --max-cycles M --uart-fd F --uart-in-fd G
//          [--reboot-cycle R]
//
// Drives two unrelated clocks: sys_clk at S Hz and project_clk at P Hz (P = 0: the
// project clock never toggles, as with clock_hz 0). project_clk is gated as the hardware's
// clock gate (tt_harness/core/clocking.py, ProjectClock) gates it. The free-running clock
// at P Hz clocks a two-flop synchroniser of `project_clk_enable & locked`, and its second
// flop is the gate's CE. `project_clk_enable` is the SoC's output, the slot's registered
// clock_enable. `locked` is the MMCM's; the simulation has no MMCM, so it is 1. A rising
// edge passes only if CE was 1 before it, and a falling edge always passes, so the clock
// stops and starts on whole cycles two free-running edges after the enable changes, as on
// the board. Edges are scheduled on an exact
// picosecond grid, edge k of a clock at floor(k * 1e12 / (2 f)), so the long-run rate is
// exact. sys_rst is held high for the first 16 system cycles, and again for 16 cycles
// from system cycle R when --reboot-cycle is given (a soft reboot: every register with a
// reset is reset, reset-less ones and the memories keep their contents). The UART line serial_tx
// is decoded as 8N1 at B baud, sampled in the middle of each bit in system cycles, and
// every received byte is written at once (unbuffered) to file descriptor F, a pipe of its
// own (Verilator prints its messages on standard output), so a reader can stop the
// simulation when it has seen enough. File descriptor G is read without blocking, one
// byte whenever the line is idle (checked once a bit time), and each byte read is sent
// to serial_rx as 8N1 at B baud, back to back; at its end of file serial_rx stays idle
// (1) for good.
//
// Exit status: 2 bad arguments; 3 the cycle limit was reached; 4 framing error (a stop
// bit that is 0); 5 the UART output cannot be written; 6 the UART input cannot be read.
// The simulation otherwise runs
// until it is killed.

#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <string>
#include <fcntl.h>
#include <unistd.h>

#include "Vtop.h"
#include "verilated.h"

namespace {

constexpr uint64_t kResetCycles = 16;
constexpr uint64_t kPsPerSecond = 1000000000000ULL;

[[noreturn]] void usage(const char* why) {
    std::fprintf(stderr,
                 "soc_main: %s\n"
                 "usage: Vtop --sys-hz S --project-hz P --baud B --max-cycles M --uart-fd F "
                 "--uart-in-fd G [--reboot-cycle R]\n",
                 why);
    std::exit(2);
}

uint64_t parse_u64(const char* name, const char* text) {
    char* end = nullptr;
    errno = 0;
    const unsigned long long v = std::strtoull(text, &end, 0);
    if (errno != 0 || end == text || *end != '\0' || text[0] == '-') {
        std::fprintf(stderr, "soc_main: bad value for %s: %s\n", name, text);
        std::exit(2);
    }
    return v;
}

// Time of the k-th edge (rising and falling counted) of a clock of f Hz, in ps.
uint64_t edge_ps(uint64_t k, uint64_t f) {
    return static_cast<uint64_t>((static_cast<unsigned __int128>(k) * kPsPerSecond) / (2 * f));
}

struct Uart {
    double bit_cycles;
    bool busy = false;
    uint64_t start = 0;  // cycle of the falling edge of the start bit
    int bit = 0;         // next bit to sample: 0 start, 1..8 data, 9 stop
    unsigned value = 0;
    int prev = 1;

    // Called once per system cycle with the line level. Returns the byte received, -1 for
    // none, -2 for a framing error.
    int step(uint64_t cycle, int tx) {
        int out = -1;
        if (!busy) {
            if (prev == 1 && tx == 0) {
                busy = true;
                start = cycle;
                bit = 0;
                value = 0;
            }
        } else {
            const uint64_t at = start + static_cast<uint64_t>((bit + 0.5) * bit_cycles);
            if (cycle >= at) {
                if (bit == 0) {
                    if (tx != 0) busy = false;  // a glitch, not a start bit
                } else if (bit <= 8) {
                    value |= static_cast<unsigned>(tx) << (bit - 1);
                } else {
                    busy = false;
                    out = tx ? static_cast<int>(value) : -2;
                }
                bit++;
            }
        }
        prev = tx;
        return out;
    }
};

// The host's side of serial_rx: 8N1, each bit held bit_cycles system cycles.
struct UartTx {
    double bit_cycles;
    int fd;
    bool open = true;
    bool busy = false;
    uint64_t start = 0;     // cycle the start bit began
    uint64_t next_poll = 0;
    unsigned frame = 0;     // start bit 0, data LSB first, stop bit 1

    // Called once per system cycle; the line level, or -1 when the input cannot be read.
    int step(uint64_t cycle) {
        if (busy) {
            const uint64_t bit = static_cast<uint64_t>((cycle - start) / bit_cycles);
            if (bit < 10) return (frame >> bit) & 1;
            busy = false;
        }
        if (!open || cycle < next_poll) return 1;
        next_poll = cycle + static_cast<uint64_t>(bit_cycles);
        unsigned char byte;
        const ssize_t n = read(fd, &byte, 1);
        if (n == 1) {
            busy = true;
            start = cycle;
            frame = (static_cast<unsigned>(byte) << 1) | (1u << 9);
            return 0;
        }
        if (n == 0) {
            open = false;
            return 1;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return 1;
        std::fprintf(stderr, "soc_main: cannot read the UART input: %s\n", std::strerror(errno));
        return -1;
    }
};

}  // namespace

int main(int argc, char** argv) {
    uint64_t sys_hz = 0, project_hz = 0, baud = 0, max_cycles = 0;
    uint64_t uart_fd = 0, uart_in_fd = 0, reboot_cycle = 0;
    bool reboot = false;
    bool have[6] = {false, false, false, false, false, false};
    for (int i = 1; i < argc; i++) {
        const std::string a = argv[i];
        if (a.rfind("+verilator", 0) == 0) continue;
        if (i + 1 >= argc) usage(("missing value for " + a).c_str());
        const char* v = argv[++i];
        if (a == "--sys-hz") {
            sys_hz = parse_u64("--sys-hz", v);
            have[0] = true;
        } else if (a == "--project-hz") {
            project_hz = parse_u64("--project-hz", v);
            have[1] = true;
        } else if (a == "--baud") {
            baud = parse_u64("--baud", v);
            have[2] = true;
        } else if (a == "--max-cycles") {
            max_cycles = parse_u64("--max-cycles", v);
            have[3] = true;
        } else if (a == "--uart-fd") {
            uart_fd = parse_u64("--uart-fd", v);
            have[4] = true;
        } else if (a == "--uart-in-fd") {
            uart_in_fd = parse_u64("--uart-in-fd", v);
            have[5] = true;
        } else if (a == "--reboot-cycle") {
            reboot_cycle = parse_u64("--reboot-cycle", v);
            reboot = true;
        } else {
            usage(("unknown argument " + a).c_str());
        }
    }
    if (!(have[0] && have[1] && have[2] && have[3] && have[4] && have[5]))
        usage("the six options other than --reboot-cycle are required");
    if (reboot && reboot_cycle <= kResetCycles) usage("--reboot-cycle must be after the first reset");
    if (sys_hz == 0 || baud == 0 || baud * 4 > sys_hz) usage("need 0 < 4 * baud <= sys-hz");

    auto context = std::make_unique<VerilatedContext>();
    context->commandArgs(argc, argv);
    auto top = std::make_unique<Vtop>(context.get());

    Uart uart{static_cast<double>(sys_hz) / static_cast<double>(baud)};
    UartTx host{static_cast<double>(sys_hz) / static_cast<double>(baud),
                static_cast<int>(uart_in_fd)};
    const int flags = fcntl(host.fd, F_GETFL);
    if (flags < 0 || fcntl(host.fd, F_SETFL, flags | O_NONBLOCK) < 0) {
        std::fprintf(stderr, "soc_main: bad --uart-in-fd: %s\n", std::strerror(errno));
        return 6;
    }
    uint64_t sys_k = 1, proj_k = 1;  // index of each clock's next edge
    constexpr bool kMmcmLocked = true;  // no MMCM in the simulation
    bool free_clk = false;              // the free-running project clock
    bool ce1 = false, ce2 = false;      // the CE synchroniser; ce2 is the gate's CE
    uint64_t cycle = 0;
    top->sys_clk = 0;
    top->project_clk = 0;
    top->sys_rst = 1;
    top->serial_rx = 1;
    top->eval();

    while (!context->gotFinish()) {
        const uint64_t t_sys = edge_ps(sys_k, sys_hz);
        const uint64_t t_proj = project_hz ? edge_ps(proj_k, project_hz) : UINT64_MAX;
        const uint64_t now = t_sys < t_proj ? t_sys : t_proj;
        bool sys_rose = false;
        if (t_sys == now) {
            top->sys_clk = !top->sys_clk;
            sys_rose = top->sys_clk;
            sys_k++;
        }
        if (t_proj == now) {
            free_clk = !free_clk;
            if (free_clk) {
                if (ce2) top->project_clk = 1;  // CE as it was before this edge
                ce2 = ce1;
                ce1 = top->project_clk_enable && kMmcmLocked;
            } else {
                top->project_clk = 0;
            }
            proj_k++;
        }
        context->time(now);
        top->eval();
        if (!sys_rose) continue;

        cycle++;
        if (cycle == kResetCycles) top->sys_rst = 0;
        if (reboot && cycle == reboot_cycle) top->sys_rst = 1;
        if (reboot && cycle == reboot_cycle + kResetCycles) top->sys_rst = 0;
        const int rx = host.step(cycle);
        if (rx < 0) return 6;
        top->serial_rx = rx;  // applied with the next edge's eval
        const int got = uart.step(cycle, top->serial_tx);
        if (got == -2) {
            std::fprintf(stderr, "soc_main: framing error at cycle %llu\n",
                         static_cast<unsigned long long>(cycle));
            return 4;
        }
        if (got >= 0) {
            const unsigned char byte = static_cast<unsigned char>(got);
            if (write(static_cast<int>(uart_fd), &byte, 1) != 1) {
                std::fprintf(stderr, "soc_main: cannot write: %s\n", std::strerror(errno));
                return 5;
            }
        }
        if (cycle >= max_cycles) {
            std::fprintf(stderr, "soc_main: cycle limit %llu reached\n",
                         static_cast<unsigned long long>(max_cycles));
            return 3;
        }
    }
    top->final();
    return 0;
}
