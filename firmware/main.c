// SPDX-License-Identifier: Apache-2.0
//
// The demo build's firmware: boot, check the embedded demo.json, run it with the demo
// board's runner, classify the VGA mode the design produces and program the capture, and
// report every event on the UART console, one `key=value` line each (docs/registers.md,
// "Console"). It runs from the ROM, in place of LiteX's BIOS.
//
// An invalid demo.json (or one this build cannot run) is a loud failure: every message is
// printed, the project is never enabled, and sevenseg_error holds the error pattern.

#include <generated/csr.h>
#include <generated/soc.h>

#include "console_fmt.h"
#include "demo_json.h"        // generated: the build's demo.json, byte for byte
#include "demo_parse.h"
#include "firmware_config.h"  // generated: project name, shuttle, framebuffer probes
#include "firmware_limits.h"  // generated: CONSOLE_COMMAND_MAX, ATSPEED_MARGIN_MS, ...
#include "hal_litex.h"
#include "runner.h"
#include "text.h"
#include "vga_mode.h"

// The error pattern the demo board shows: an "E" (segments a, d, e, f, g), written to the
// harness's error display (the sevenseg_error register) when demo.json is refused.
#define SEVENSEG_ERROR_PATTERN 0x79
#define STATUS_SETTLE_MS 50  // a slot_status change must hold this long to be reported
#define FB_PROBE_MS 20       // the period of `fb` lines, when probes are configured
#define FB_FRAME_WAIT_MS 200   // how long `fb` waits at most for two frame ends

void isr(void);
void isr(void) {}  // no interrupts are enabled
void litex_startup_init(void);
void litex_startup_init(void) {}

static struct demo demo;
static struct errors errs;
static struct runner runner;
static int held;  // demo.json was refused: the project is held off for good
static void console_commands(uint32_t now);
static char line_buf[512];

static struct text *line(void) {
    static struct text t;
    text_init(&t, line_buf, sizeof line_buf);
    return &t;
}

// The build's own refusals of a valid demo.json (tt_harness/soc/core.py, same messages).
static void check_build(uint32_t clock_hz) {
    if (demo.project_count != 1) {
        char buf[96];
        struct text m;
        text_init(&m, buf, sizeof buf);
        text_str(&m, "this build runs exactly one project; demo.json has ");
        text_u32(&m, demo.project_count);
        errors_add(&errs, buf);
        return;
    }
    if (demo.projects[0].clock_hz != clock_hz) {
        char buf[128];
        struct text m;
        text_init(&m, buf, sizeof buf);
        text_str(&m, "demo.json sets clock_hz ");
        text_u32(&m, demo.projects[0].clock_hz);
        text_str(&m, " but the slot's clock is ");
        text_u32(&m, clock_hz);
        text_str(&m, " Hz");
        errors_add(&errs, buf);
    }
}

static void error_display(void) {
    // The project is never enabled: disabled, in reset, clock stopped, its inputs as at
    // reset. The pattern goes to the harness's own display (sevenseg_error), not the project.
    gamepad_enable_write(0);
    slot_ena_write(0);
    slot_clock_enable_write(0);
    slot_rst_n_write(0);
    sevenseg_error_write(SEVENSEG_ERROR_PATTERN);
    struct text *t = line();
    text_str(t, "error display sevenseg_error=");
    text_u32(t, sevenseg_error_read());
    text_str(t, " ena=");
    text_u32(t, slot_ena_read());
    text_str(t, " rst_n=");
    text_u32(t, slot_rst_n_read());
    text_str(t, " clock_enable=");
    text_u32(t, slot_clock_enable_read());
    text_str(t, " ui_in=");
    text_u32(t, slot_ui_in_read());
    console_text(t);
    held = 1;
    for (;;) {
        console_commands(clock_ms());  // seg, state, mode and fb still answer
        console_poll();
    }
}

// ---- clock and VGA reports --------------------------------------------------------------

static uint32_t clock_hz_requested;
static uint32_t status_shown = 0xffffffffu, status_seen = 0xffffffffu, status_since;

static void report_clock(uint32_t now) {
    uint32_t s = slot_status_read() & 3;
    if (s != status_seen) {
        status_seen = s;
        status_since = now;
    }
    if (s == status_shown) return;
    // the first status at once; a later change once it has held (clock_running flickers
    // for a slow clock)
    if (status_shown != 0xffffffffu && (now - status_since) < STATUS_SETTLE_MS) return;
    status_shown = s;
    uint64_t num = info_clock_hz_num_read();
    struct text *t = line();
    text_str(t, "clock t_ms=");
    text_u32(t, now);
    text_str(t, " hz=");
    text_u32(t, clock_hz_requested);
    text_str(t, " achieved_num=");
    text_u64(t, num);  // over 2**32 for some clocks: 50,350,000 Hz is 7200000000/143
    text_str(t, " achieved_den=");
    text_u32(t, info_clock_hz_den_read());
    text_str(t, " locked=");
    text_u32(t, s & 1);
    text_str(t, " running=");
    text_u32(t, s >> 1 & 1);
    console_text(t);
}

#define VGA_HSYNC_POSITIVE 1u
#define VGA_VSYNC_POSITIVE 2u
#define VGA_LOCKED 4u
#define VGA_NO_SIGNAL 8u

struct vga_state {
    uint32_t status;  // hsync_positive, vsync_positive, locked, no_signal
    struct vga_timing timing;
};

static struct vga_state vga_shown;
static int vga_shown_valid;

// One publication of the measurement (vga_frames unchanged around the reads); 0 if none held
// still for VGA_READ_TRIES reads: a design whose "sync" toggles far faster than video
// publishes all the time, and the main loop must go on (the console, the runner).
#define VGA_READ_TRIES 4

static int vga_read(struct vga_state *v) {
    for (int k = 0; k < VGA_READ_TRIES; k++) {
        uint32_t f = vga_frames_read();
        v->timing.clocks_per_line = vga_clocks_per_line_read();
        v->timing.lines_per_frame = vga_lines_per_frame_read();
        v->timing.hsync_width = vga_hsync_width_read();
        v->timing.vsync_lines = vga_vsync_lines_read();
        v->status = vga_status_read();
        if (vga_frames_read() == f) return 1;
    }
    return 0;
}

static int vga_same(const struct vga_state *a, const struct vga_state *b) {
    if ((a->status & VGA_NO_SIGNAL) && (b->status & VGA_NO_SIGNAL)) return 1;
    return a->status == b->status &&
           a->timing.clocks_per_line == b->timing.clocks_per_line &&
           a->timing.lines_per_frame == b->timing.lines_per_frame &&
           a->timing.hsync_width == b->timing.hsync_width &&
           a->timing.vsync_lines == b->timing.vsync_lines;
}

static uint32_t vga_shown_ms;

// The `mode` line of a measurement at time t_ms; 1 and the capture `c` for a known mode,
// 0 for unknown, -1 for no signal.
static int mode_text(struct text *t, const struct vga_state *vs, uint32_t t_ms,
                     struct vga_capture *c) {
    const struct vga_state v = *vs;
    text_str(t, "mode t_ms=");
    text_u32(t, t_ms);
    if (v.status & VGA_NO_SIGNAL) {
        text_str(t, " status=no_signal");
        return -1;
    }
    int known = vga_classify(&v.timing, info_fb_width_read(), info_fb_height_read(), c);
    text_str(t, known ? " status=ok name=" : " status=unknown");
    if (known) {
        text_str(t, c->name);
        text_str(t, " refresh_hz=");
        vga_refresh_text(t, clock_hz_requested, &v.timing, c);
        text_str(t, " divider=");
        text_u32(t, c->divider);
        text_str(t, " h_offset=");
        text_u32(t, c->h_offset);
        text_str(t, " v_offset=");
        text_u32(t, c->v_offset);
        text_str(t, " h_step=");
        text_u32(t, c->h_step);
        text_str(t, " v_step=");
        text_u32(t, c->v_step);
    }
    text_str(t, " clocks_per_line=");
    text_u32(t, v.timing.clocks_per_line);
    text_str(t, " lines_per_frame=");
    text_u32(t, v.timing.lines_per_frame);
    text_str(t, " hsync_width=");
    text_u32(t, v.timing.hsync_width);
    text_str(t, " vsync_lines=");
    text_u32(t, v.timing.vsync_lines);
    text_str(t, " hsync_positive=");
    text_u32(t, v.status & VGA_HSYNC_POSITIVE);
    text_str(t, " vsync_positive=");
    text_u32(t, (v.status & VGA_VSYNC_POSITIVE) >> 1);
    return known;
}

static void report_mode(uint32_t now) {
    struct vga_state v;
    if (!vga_read(&v)) return;  // not steady: no report this time
    if (!(slot_status_read() & 2)) v.status |= VGA_NO_SIGNAL;  // stopped clock: stale timing
    if (!(v.status & (VGA_LOCKED | VGA_NO_SIGNAL))) return;  // wait for a steady timing
    if (vga_shown_valid && vga_same(&v, &vga_shown)) return;
    vga_shown = v;
    vga_shown_valid = 1;
    vga_shown_ms = now;
    struct text *t = line();
    struct vga_capture c;
    int known = mode_text(t, &v, now, &c);
    console_text(t);
    if (known < 0) return;  // the capture blanks itself while no_signal
    if (known) {
        vga_divider_write(c.divider);
        vga_h_offset_write(c.h_offset);
        vga_v_offset_write(c.v_offset);
        vga_h_step_write(c.h_step);
        vga_v_step_write(c.v_step);
        vga_blank_write(0);
    } else {
        vga_blank_write(1);  // nothing to capture: a black picture, not a garbled one
    }
}

static uint32_t probe_next;

static void report_probes(uint32_t now) {
#if FB_PROBE_COUNT == 0
    (void)now;  // a build without probes prints no fb lines
#else
    if ((int32_t)(now - probe_next) < 0) return;
    probe_next = now + FB_PROBE_MS;
    struct text *t = line();
    text_str(t, "fb t_ms=");
    text_u32(t, now);
    text_str(t, " frames=");
    text_u32(t, vga_frames_read());
    text_str(t, " pixels=");
    for (uint32_t i = 0; i < FB_PROBE_COUNT; i++) {
        if (i) text_char(t, ',');
        vga_readback_addr_write(fb_probes[i]);
        text_u32(t, fb_probes[i]);
        text_char(t, ':');
        text_hex(t, vga_readback_data_read(), 2);
    }
    console_text(t);
#endif
}

// ---- console commands (docs/registers.md, "Console commands") ---------------------------
//
// A command is one line from the host. It is echoed as `> <line>`, answered, and ended by
// `ok` or `error msg=...`; nothing else is printed in between, because the main loop (the
// runner, the reports) waits while a command runs.

static char cmd_buf[CONSOLE_COMMAND_MAX + 1];
static uint32_t cmd_len;
static uint8_t cmd_over;  // the line was longer than CONSOLE_COMMAND_MAX bytes
static uint8_t cmd_bad;   // the line had a byte that is not printable ASCII

// A press in progress: the buttons and emulator state before it, and the release time.
static uint8_t press_active, press_saved_enable;
static uint32_t press_until, press_saved_buttons;

// zlib's CRC-32 (reflected 0xedb88320), bit by bit: no table in the ROM. Start with
// 0xffffffff and invert the result.
static uint32_t crc32_update(uint32_t crc, const unsigned char *p, uint32_t n) {
    for (uint32_t i = 0; i < n; i++) {
        crc ^= p[i];
        for (int k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return crc;
}

static void reply_ok(void) { console_line("ok", 2); }

static void reply_error(const char *msg) {
    uint32_t n = 0;
    while (msg[n]) n++;
    console_error_msg(console_write, msg, n);
}

static const char held_off[] = "the project is held off: demo.json was refused";

// A decimal number 1..max, digits only, ending at `end`; *s is left at `end`.
static int parse_dec(const char **s, char end, uint32_t max, uint32_t *out) {
    uint64_t v = 0;
    const char *p = *s;
    if (*p == end) return 0;
    for (; *p != end; p++) {
        if (*p < '0' || *p > '9') return 0;
        v = v * 10 + (uint32_t)(*p - '0');
        if (v > max) return 0;
    }
    if (v == 0) return 0;
    *out = (uint32_t)v;
    *s = p;
    return 1;
}

// `0x` and 1 to 6 hexadecimal digits (either case), ending at `end`; *s is left at `end`.
static int parse_hex24(const char **s, char end, uint32_t *out) {
    const char *p = *s;
    uint32_t v = 0;
    int n = 0;
    if (p[0] != '0' || p[1] != 'x') return 0;
    for (p += 2; *p != end; p++, n++) {
        char c = *p;
        uint32_t d;
        if (c >= '0' && c <= '9') {
            d = (uint32_t)(c - '0');
        } else if (c >= 'a' && c <= 'f') {
            d = (uint32_t)(c - 'a' + 10);
        } else if (c >= 'A' && c <= 'F') {
            d = (uint32_t)(c - 'A' + 10);
        } else {
            return 0;
        }
        if (n == 6) return 0;
        v = v << 4 | d;
    }
    if (n == 0) return 0;
    *out = v;
    *s = p;
    return 1;
}

static void state_line(uint32_t t_ms, const char *field, uint32_t value, int hex,
                       const char *source) {
    struct text *t = line();
    text_str(t, "state t_ms=");
    text_u32(t, t_ms);
    text_char(t, ' ');
    text_str(t, field);
    text_char(t, '=');
    if (hex) {
        text_str(t, "0x");
        text_hex(t, value, 6);
    } else {
        text_u32(t, value);
    }
    text_str(t, " source=");
    text_str(t, source);
    console_text(t);
}

// ---- the boot at-speed check (docs/registers.md, "The boot at-speed check") ------------
//
// Run once, before the runner selects the project, on a design held in reset since
// configuration. The check is started with `hold` while `slot_rst_n` is still 0. It takes
// the reset over (`atspeed_status.armed`), and only then is `slot_rst_n` written 1. The
// check's own release at window clock 10 is the first clock the design sees with `rst_n` 1
// since configuration (tt_harness/core/atspeed.py, "A held start"). Before the window the
// design is clocked in reset with `ena` 0. The CRC is stored, and the slot goes back to
// reset with the clock stopped for the runner. `atspeed N` reports the stored result;
// another check needs a new configuration (a soft reboot finds `slot_status.released` set
// and does not run one).

static uint32_t boot_n;    // info_atspeed_clocks
static uint32_t boot_crc;  // valid when boot_why is 0
static const char *boot_why = "no at-speed check: demo.json was refused";

#define CLOCK_START_MS 100  // the project clock must run this soon after it is enabled
#define ARM_MS 10           // a held start must take the reset over this soon

static void boot_report(uint32_t now) {
    struct text *t = line();
    text_str(t, "atspeed t_ms=");
    text_u32(t, now);
    text_str(t, " clocks=");
    text_u32(t, boot_n);
    if (boot_why) {
        text_str(t, " status=not_run");
    } else {
        text_str(t, " status=ok crc=0x");
        text_hex(t, boot_crc, 8);
    }
    console_text(t);
    if (boot_why) {
        uint32_t n = 0;
        while (boot_why[n]) n++;
        console_error_msg(console_write, boot_why, n);
    }
}

// Wait for `bit` of `read()` at most `ms` milliseconds; 1 if it came.
static int wait_bit(uint32_t (*read)(void), uint32_t bit, uint32_t ms) {
    uint32_t t0 = clock_ms();
    while (!(read() & bit)) {
        console_poll();
        if (clock_ms() - t0 > ms) return 0;
    }
    return 1;
}

static void boot_atspeed(void) {
    boot_n = info_atspeed_clocks_read();
    if (clock_hz_requested == 0) {
        boot_why = "no at-speed check: the project clock is stopped (clock_hz 0)";
        boot_report(clock_ms());
        return;
    }
    if (slot_status_read() & (1u << CSR_SLOT_STATUS_RELEASED_OFFSET)) {
        boot_why = "no at-speed check: project has run since configuration";
        boot_report(clock_ms());
        return;
    }
    uint64_t limit64 = (uint64_t)boot_n * 1000u / clock_hz_requested + ATSPEED_MARGIN_MS;
    if (boot_n == 0 || limit64 > DEMO_MAX_MS) {
        boot_why = "no at-speed check: its time limit does not fit the firmware's clock";
        boot_report(clock_ms());
        return;
    }
    uint32_t limit = (uint32_t)limit64;
    slot_clock_enable_write(1);  // the design is clocked in reset, `ena` 0
    if (!wait_bit(slot_status_read, 1u << CSR_SLOT_STATUS_CLOCK_RUNNING_OFFSET, CLOCK_START_MS)) {
        slot_clock_enable_write(0);
        boot_why = "no at-speed check: the project clock did not start within 100 ms";
        boot_report(clock_ms());
        return;
    }
    atspeed_clocks_write(boot_n);
    atspeed_control_write((1u << CSR_ATSPEED_CONTROL_START_OFFSET) |
                          (1u << CSR_ATSPEED_CONTROL_HOLD_OFFSET));
    boot_why = 0;
    if (!wait_bit(atspeed_status_read, 1u << CSR_ATSPEED_STATUS_ARMED_OFFSET, ARM_MS)) {
        boot_why = "no at-speed check: it did not take the design's reset over within 10 ms";
    } else {
        slot_rst_n_write(1);  // delivered to the check, which releases it inside the window
        if (!wait_bit(atspeed_status_read, 1u << CSR_ATSPEED_STATUS_DONE_OFFSET, limit)) {
            boot_why = "no at-speed check: it did not finish in its time limit";
        }
    }
    if (boot_why) {
        atspeed_control_write(1u << CSR_ATSPEED_CONTROL_ABORT_OFFSET);
    } else {
        boot_crc = atspeed_crc_read();
    }
    atspeed_control_write(0);  // `hold` back to 0
    // in reset with the clock stopped again, for the runner
    slot_rst_n_write(0);
    slot_clock_enable_write(0);
    boot_report(clock_ms());
}

static void cmd_atspeed(const char *arg) {
    uint32_t n;
    if (!parse_dec(&arg, '\0', DEMO_MAX_U32, &n)) {
        reply_error("usage: atspeed N, N project clocks, 1 to 4294967295");
        return;
    }
    if (boot_why) {
        reply_error(boot_why);
        return;
    }
    if (n != boot_n) {
        struct text *t = line();
        text_str(t, "the boot at-speed check ran ");
        text_u32(t, boot_n);
        text_str(t, " clocks, not ");
        text_u32(t, n);
        text_str(t, "; another N needs another build");
        reply_error(t->buf);
        return;
    }
    struct text *t = line();
    text_str(t, "atspeed clocks=");
    text_u32(t, boot_n);
    text_str(t, " crc=0x");
    text_hex(t, boot_crc, 8);
    console_text(t);
    reply_ok();
}

static void cmd_mode(uint32_t now) {
    struct text *t = line();
    if (vga_shown_valid) {
        struct vga_capture c;
        mode_text(t, &vga_shown, vga_shown_ms, &c);
    } else {
        text_str(t, "mode t_ms=");
        text_u32(t, now);
        text_str(t, " status=pending");
    }
    console_text(t);
    reply_ok();
}

static void cmd_seg(void) {
    static const char names[] = "abcdefg";
    uint64_t duty = sevenseg_duty_read();
    struct text *t = line();
    text_str(t, "seg");
    for (int i = 0; i < 8; i++) {
        text_char(t, ' ');
        if (i < 7) {
            text_char(t, names[i]);
        } else {
            text_str(t, "dp");
        }
        text_char(t, '=');
        text_u32(t, (uint32_t)(duty >> (8 * i)) & 0xffu);
    }
    text_str(t, " sevenseg_error=");
    text_u32(t, sevenseg_error_read());
    console_text(t);
    reply_ok();
}

static void cmd_state(uint32_t now) {
    uint32_t s = slot_status_read();
    struct text *t = line();
    text_str(t, "state t_ms=");
    text_u32(t, now);
    text_str(t, " ena=");
    text_u32(t, slot_ena_read());
    text_str(t, " rst_n=");
    text_u32(t, slot_rst_n_read());
    text_str(t, " clock_enable=");
    text_u32(t, slot_clock_enable_read());
    text_str(t, " ui_in=");
    text_u32(t, slot_ui_in_read());
    text_str(t, " gamepad_enable=");
    text_u32(t, gamepad_enable_read());
    text_str(t, " gamepad=0x");
    text_hex(t, gamepad_buttons_read(), 6);
    text_str(t, " locked=");
    text_u32(t, s & 1);
    text_str(t, " running=");
    text_u32(t, s >> 1 & 1);
    console_text(t);
    reply_ok();
}

static void cmd_press(const char *args, uint32_t now) {
    uint32_t word, ms;
    if (!parse_hex24(&args, ' ', &word) || *args++ != ' ' ||
        !parse_dec(&args, '\0', DEMO_MAX_MS, &ms)) {
        reply_error("usage: press 0xWWWWWW MS, the 24-bit gamepad word and 1 to 2147483647 ms");
        return;
    }
    if (held) {
        reply_error(held_off);
        return;
    }
    if (!(info_pmods_read() & (1u << CSR_INFO_PMODS_GAMEPAD_OFFSET))) {
        reply_error("the project declares no gamepad Pmod");
        return;
    }
    if (!press_active) {
        press_saved_buttons = gamepad_buttons_read();
        press_saved_enable = (uint8_t)gamepad_enable_read();
    }
    gamepad_buttons_write(word);
    gamepad_enable_write(1);
    press_active = 1;
    press_until = now + ms;
    struct text *t = line();
    text_str(t, "press gamepad=0x");
    text_hex(t, word, 6);
    text_str(t, " ms=");
    text_u32(t, ms);
    text_str(t, " until_ms=");
    text_u32(t, press_until);
    console_text(t);
    reply_ok();
}

// The end of a press: the runner's last report if it has sent one, else what was there.
static void press_release(uint32_t now) {
    if (!press_active || (int32_t)(now - press_until) < 0) return;
    press_active = 0;
    uint32_t word = runner.have_report ? runner.report : press_saved_buttons;
    gamepad_buttons_write(word);
    gamepad_enable_write(runner.have_report ? 1u : press_saved_enable);
    state_line(press_until, "gamepad", word, 1, "press");
}

// The framebuffer as one block (tt_harness/host/readback.py): TTFB, version 1, width,
// height, length (little-endian), the pixels, then the CRC-32 of everything after the
// magic. With the picture running it first waits for two frame ends, so the buffer holds
// the whole frame between them, and stops the project clock while it sends (about 7 s at
// 115200 baud for 320 x 240), so the picture cannot change under the transfer.
static void cmd_fb(void) {
    uint32_t enable = slot_clock_enable_read();
    int freeze = enable && (slot_status_read() & 2) && !(vga_status_read() & VGA_NO_SIGNAL);
    if (freeze) {
        uint32_t f = vga_frames_read(), t0 = clock_ms();
        for (int seen = 0; seen < 2;) {
            uint32_t g = vga_frames_read();
            if (g != f) {
                f = g;
                seen++;
            } else if (clock_ms() - t0 > FB_FRAME_WAIT_MS) {
                reply_error("no frame ended within 200 ms");
                return;
            }
            console_poll();
        }
        slot_clock_enable_write(0);
    }
    uint32_t w = info_fb_width_read(), h = info_fb_height_read(), n = w * h;
    unsigned char chunk[32];
    chunk[0] = 'T';
    chunk[1] = 'T';
    chunk[2] = 'F';
    chunk[3] = 'B';
    chunk[4] = 1;
    chunk[5] = (unsigned char)w;
    chunk[6] = (unsigned char)(w >> 8);
    chunk[7] = (unsigned char)h;
    chunk[8] = (unsigned char)(h >> 8);
    for (int k = 0; k < 4; k++) chunk[9 + k] = (unsigned char)(n >> (8 * k));
    uint32_t crc = crc32_update(0xffffffffu, chunk + 4, 9);
    console_write((const char *)chunk, 13);
    uint32_t fill = 0;
    for (uint32_t i = 0; i < n; i++) {
        vga_readback_addr_write(i);
        chunk[fill++] = (unsigned char)(vga_readback_data_read() & 0x3fu);
        if (fill == sizeof chunk || i == n - 1) {
            crc = crc32_update(crc, chunk, fill);
            console_write((const char *)chunk, fill);
            fill = 0;
        }
    }
    crc = ~crc;
    for (int k = 0; k < 4; k++) chunk[k] = (unsigned char)(crc >> (8 * k));
    console_write((const char *)chunk, 4);
    console_flush();
    if (freeze) slot_clock_enable_write(enable);
    reply_ok();
}

// `s` is `word`, or `word` and a space and more (then *rest is past the space).
static int word_is(const char *s, const char *word, const char **rest) {
    while (*word && *s == *word) s++, word++;
    if (*word) return 0;
    if (*s == '\0') {
        *rest = 0;
        return 1;
    }
    if (*s != ' ') return 0;
    *rest = s + 1;
    return 1;
}

static void run_command(uint32_t now) {
    console_write("> ", 2);
    console_write(cmd_buf, cmd_len);
    console_write("\n", 1);
    const char *c = cmd_buf, *arg;
    if (cmd_over) {
        struct text *t = line();
        text_str(t, "a command is at most ");
        text_u32(t, CONSOLE_COMMAND_MAX);
        text_str(t, " bytes");
        reply_error(t->buf);
    } else if (cmd_bad) {
        reply_error("a command is printable ASCII");
    } else if (word_is(c, "atspeed", &arg) && arg) {
        cmd_atspeed(arg);
    } else if (word_is(c, "press", &arg) && arg) {
        cmd_press(arg, now);
    } else if (word_is(c, "mode", &arg) && !arg) {
        cmd_mode(now);
    } else if (word_is(c, "fb", &arg) && !arg) {
        cmd_fb();
    } else if (word_is(c, "seg", &arg) && !arg) {
        cmd_seg();
    } else if (word_is(c, "state", &arg) && !arg) {
        cmd_state(now);
    } else {
        reply_error("unknown command; the commands: atspeed N, mode, fb, seg, state, "
                    "press 0xWWWWWW MS");
    }
}

static void console_commands(uint32_t now) {
    press_release(now);
    while (!uart_rxempty_read()) {
        char ch = (char)uart_rxtx_read();
        uart_ev_pending_write(1u << CSR_UART_EV_PENDING_RX_OFFSET);
        if (ch == '\r') continue;
        if (ch == '\n') {
            cmd_buf[cmd_len] = '\0';
            run_command(clock_ms());
            cmd_len = 0;
            cmd_over = cmd_bad = 0;
            continue;
        }
        if (ch < 0x20 || ch > 0x7e) {
            cmd_bad = 1;
            ch = '?';  // the echo stays printable
        }
        if (cmd_len < CONSOLE_COMMAND_MAX) {
            cmd_buf[cmd_len++] = ch;
        } else {
            cmd_over = 1;
        }
    }
}

// ---- boot -------------------------------------------------------------------------------

int main(void) {
    // power-up state of the slot: disabled, in reset, clock stopped, no gamepad
    slot_ena_write(0);
    slot_rst_n_write(0);
    slot_clock_enable_write(0);
    gamepad_enable_write(0);
    vga_blank_write(1);
    clock_init();
    clock_hz_requested = info_clock_hz_read();

    struct text *t = line();
    text_str(t, "boot project=");
    text_str(t, TT_PROJECT_NAME);
    text_str(t, " sys_hz=");
    text_u32(t, CONFIG_CLOCK_FREQUENCY);
    text_str(t, " clock_hz=");
    text_u32(t, clock_hz_requested);
    text_str(t, " fb_width=");
    text_u32(t, info_fb_width_read());
    text_str(t, " fb_height=");
    text_u32(t, info_fb_height_read());
    text_str(t, " demo_json_bytes=");
    text_u32(t, DEMO_JSON_LEN);
    console_text(t);

    if (demo_parse((const char *)demo_json, DEMO_JSON_LEN, TT_SHUTTLE, &demo, &errs) == 0) {
        check_build(clock_hz_requested);
    }
    if (errs.count) {
        t = line();
        text_str(t, "demo error count=");
        text_u32(t, errs.count);
        console_text(t);
        uint32_t len;
        for (uint32_t i = 0; i < errs.count; i++) {
            const char *m = errors_get(&errs, i, &len);
            console_error_msg(console_write, m, len);  // streamed: any length, never cut
        }
        error_display();
    }
    t = line();
    text_str(t, "demo ok projects=");
    text_u32(t, demo.project_count);
    text_str(t, " steps=");
    text_u32(t, demo.step_count);
    console_text(t);
    boot_atspeed();  // before the runner, on the design in reset since configuration

    runner_init(&runner, &demo, &hal_litex);
    uint32_t now = clock_ms();
    runner_tick(&runner, now);  // the selection: ena, clock, ui_in, the first steps
    // What enabling a project does to its reset is the SDK's, not the runner's
    // (docs/demo-runner.md, open question 1): the slot is in reset (from power-up, and
    // again after the boot at-speed check), and the runner's release is here, with
    // everything the selection wrote in place at the release.
    slot_rst_n_write(1);
    t = line();
    text_str(t, "state t_ms=");
    text_u32(t, now);
    text_str(t, " rst_n=1 source=enable");
    console_text(t);

    probe_next = now;
    for (;;) {
        now = clock_ms();
        runner_tick(&runner, now);
        report_clock(now);
        report_mode(now);
        report_probes(now);
        console_commands(now);
        console_poll();
    }
}
