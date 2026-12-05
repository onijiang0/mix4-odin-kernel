/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * fts-touch-backoff: generic FTS empty-FIFO backoff for FocalTech touch drivers.
 *
 * Problem
 * -------
 * On several Xiaomi devices the FTS threaded IRQ handler keeps polling an empty
 * FIFO while the screen is on and no finger is on the panel.  The status read
 * itself succeeds but reports zero pending events, so the driver thinks there is
 * work to do and re-arms the low-level triggered IRQ immediately.  Measured on
 * MIX 4 (odin): ~4600 IRQ/s and a full core burned on irq/NNN-fts.
 *
 * Fix
 * ---
 * Wrap the driver's status-read function.  When the call succeeds, reports zero
 * pending events and a zero first byte, count an empty streak; from the
 * configured streak on, sleep a capped exponential backoff inside the IRQ
 * thread.  Any real event or read error resets the streak.
 *
 * Sleeping in the thread (instead of disable_irq + delayed_work) is safe here
 * because the FTS IRQ is low-level triggered with IRQF_ONESHOT, so the line
 * stays masked for the duration and no IRQ depth is leaked.
 *
 * Scope
 * -----
 * One inline hook on one function entry, restricted to the driver's IRQ thread.
 * No boot image patch, no vendor .ko replacement, no bind mount, and no changes
 * to scheduler, CPU frequency, power management or interrupt trigger type.
 *
 * Configuration
 * -------------
 * All device-specific values are arguments, nothing is hardcoded:
 *
 *   kpm load fts_touch_backoff.kpm "symbol=fts_writeReadU8UX cmd=0x87 len=8"
 *
 *   symbol=    status-read function to hook      (default fts_writeReadU8UX)
 *   cmd=       command byte that reads events    (default 0x87)
 *   len=       expected status buffer length     (default 8)
 *   streak=    empty reads before sleeping       (default 4)
 *   streakmax= streak ceiling                    (default 6)
 *   maxms=     backoff cap in ms                 (default 4)
 *   thread=    IRQ thread comm substring         (default fts)
 *   strict=    1 = require the known arm64 SCS   (default 1)
 *              prologue at the target entry
 *   autoprobe= 1 = try fallback symbol names     (default 0)
 *
 * The target must be a 6-argument function with the FTS status-read signature
 *   (u8 cmd, u8 addr, void *arg, u8 *buf, u32 len, u8 delay)
 * which is what hook_wrap6 below assumes.
 */

#include <compiler.h>
#include <kpmodule.h>
#include <hook.h>
#include <kallsyms.h>
#include <log.h>
#include <kputils.h>
#include <linux/kernel.h>
#include <linux/sched.h>
#include <asm/current.h>

KPM_NAME("fts-touch-backoff");
KPM_VERSION("1.1.0");
KPM_LICENSE("GPL v2");
KPM_AUTHOR("Cindy");
KPM_DESCRIPTION("Generic FTS empty-FIFO backoff for FocalTech touch drivers");

#define FTS_NAME_MAX 64
#define FTS_THREAD_MAX 16

/* arm64 with CONFIG_SHADOW_CALL_STACK: str x30, [x18], #8 */
#define PROLOGUE_SCS 0xf800865eu
/*
 * Second instruction of fts_writeReadU8UX on this driver family:
 * sub sp, sp, #0x70.  The SCS prologue alone is shared by many FTS functions
 * (fts_input_report_key has the same first instruction), so a single-word check
 * is not enough to prove we are looking at the status-read helper.
 */
#define FTS_SECOND_INSN 0xd101c3ffu

struct fts_cfg {
    char symbol[FTS_NAME_MAX];
    char thread[FTS_THREAD_MAX];
    unsigned int cmd;
    unsigned int len;
    unsigned int streak;
    unsigned int streak_max;
    unsigned int max_ms;
    int strict;
    int autoprobe;
};

static struct fts_cfg cfg = {
    .symbol = "fts_writeReadU8UX",
    .thread = "fts",
    .cmd = 0x87,
    .len = 8,
    .streak = 4,
    .streak_max = 6,
    .max_ms = 4,
    .strict = 1,
    .autoprobe = 0,
};

static void (*msleep_fn)(unsigned int);
static unsigned long target_addr;
static int hooked;

static unsigned long stat_reads;
static unsigned long stat_empty;
static unsigned long stat_delays;
static unsigned long stat_ms;

static unsigned int empty_streak;

/* ---- tiny helpers (KPM builds with -nostdinc) ---------------------------- */

static int streq(const char *a, const char *b)
{
    for (int i = 0; i < 128; i++) {
        if (a[i] != b[i]) return 0;
        if (!a[i]) return 1;
    }
    return 0;
}

static int starts_with(const char *s, const char *prefix)
{
    for (int i = 0; prefix[i]; i++) {
        if (s[i] != prefix[i]) return 0;
    }
    return 1;
}

static int contains(const char *s, const char *needle, int max)
{
    if (!needle[0]) return 1;
    for (int i = 0; i < max && s[i]; i++) {
        int j = 0;
        while (needle[j] && s[i + j] == needle[j]) j++;
        if (!needle[j]) return 1;
    }
    return 0;
}

static int parse_uint(const char *s, unsigned int *out)
{
    unsigned int v = 0;
    int any = 0;

    if (!s || !s[0]) return -1;
    if (s[0] == '0' && (s[1] == 'x' || s[1] == 'X')) {
        s += 2;
        while (*s) {
            int d;
            if (*s >= '0' && *s <= '9') d = *s - '0';
            else if (*s >= 'a' && *s <= 'f') d = *s - 'a' + 10;
            else if (*s >= 'A' && *s <= 'F') d = *s - 'A' + 10;
            else break;
            v = (v << 4) + (unsigned int)d;
            any = 1;
            s++;
        }
    } else {
        while (*s >= '0' && *s <= '9') {
            v = v * 10u + (unsigned int)(*s - '0');
            any = 1;
            s++;
        }
    }
    if (!any) return -1;
    *out = v;
    return 0;
}

/* find "key=" in a space/comma separated argument string */
static int kv_str(const char *args, const char *key, char *out, int outlen)
{
    int klen = 0;

    if (!args || !key || !out || outlen <= 0) return -1;
    while (key[klen]) klen++;

    for (const char *p = args; *p;) {
        while (*p == ' ' || *p == ',' || *p == '\t') p++;
        if (!*p) break;

        int i = 0;
        while (i < klen && p[i] == key[i]) i++;
        if (i == klen && p[i] == '=') {
            p += klen + 1;
            int n = 0;
            while (*p && *p != ' ' && *p != ',' && *p != '\t' && n < outlen - 1)
                out[n++] = *p++;
            out[n] = 0;
            return 0;
        }
        while (*p && *p != ' ' && *p != ',' && *p != '\t') p++;
    }
    return -1;
}

static void kv_uint(const char *args, const char *key, unsigned int *slot)
{
    char tmp[24];
    unsigned int v;

    if (kv_str(args, key, tmp, sizeof(tmp))) return;
    if (parse_uint(tmp, &v)) return;
    *slot = v;
}

static void kv_flag(const char *args, const char *key, int *slot)
{
    char tmp[8];

    if (kv_str(args, key, tmp, sizeof(tmp))) return;
    *slot = (tmp[0] == '1') ? 1 : 0;
}

static void parse_args(const char *args)
{
    if (!args || !args[0]) return;

    kv_str(args, "symbol", cfg.symbol, sizeof(cfg.symbol));
    kv_str(args, "thread", cfg.thread, sizeof(cfg.thread));
    kv_uint(args, "cmd", &cfg.cmd);
    kv_uint(args, "len", &cfg.len);
    kv_uint(args, "streak", &cfg.streak);
    kv_uint(args, "streakmax", &cfg.streak_max);
    kv_uint(args, "maxms", &cfg.max_ms);
    kv_flag(args, "strict", &cfg.strict);
    kv_flag(args, "autoprobe", &cfg.autoprobe);

    /* sanity: keep the curve monotonic and bounded */
    if (cfg.streak < 1) cfg.streak = 1;
    if (cfg.streak_max < cfg.streak) cfg.streak_max = cfg.streak;
    if (cfg.streak_max > 20) cfg.streak_max = 20;
    if (cfg.max_ms < 1) cfg.max_ms = 1;
    if (cfg.max_ms > 50) cfg.max_ms = 50;
    if (cfg.len < 1) cfg.len = 1;
    if (!cfg.thread[0]) {
        cfg.thread[0] = 'f';
        cfg.thread[1] = 't';
        cfg.thread[2] = 's';
        cfg.thread[3] = 0;
    }
}

/* ---- backoff ------------------------------------------------------------ */

static void backoff_sleep(unsigned int ms)
{
    if (msleep_fn) msleep_fn(ms);
}

/* comm looks like "irq/339-fts" */
static int in_target_irq_thread(void)
{
    const char *comm = get_task_comm(current);

    if (!comm) return 0;
    if (!starts_with(comm, "irq/")) return 0;
    return contains(comm, cfg.thread, 15);
}

static void after_read(hook_fargs6_t *args, void *udata)
{
    int ret = (int)args->ret;
    unsigned int cmd = (unsigned int)args->arg0;
    unsigned char *buf = (unsigned char *)args->arg3;
    unsigned int len = (unsigned int)args->arg4;

    (void)udata;
    if (cmd != cfg.cmd || len != cfg.len || !buf) return;
    if (!in_target_irq_thread()) return;

    stat_reads++;

    /* buf[len-1] low 5 bits = pending event count, buf[0] = first event id */
    if (ret || (buf[len - 1] & 0x1f) || buf[0]) {
        empty_streak = 0;
        return;
    }

    stat_empty++;
    if (empty_streak < cfg.streak_max) empty_streak++;
    if (empty_streak < cfg.streak) return;

    unsigned int shift = empty_streak - cfg.streak;
    unsigned int ms = 1u << shift;
    if (ms > cfg.max_ms) ms = cfg.max_ms;

    stat_delays++;
    stat_ms += ms;
    backoff_sleep(ms);
}

/* ---- symbol resolution -------------------------------------------------- */

struct find_ctx {
    const char *name;
    unsigned long addr;
};

static int find_cb(void *data, const char *name, struct module *mod, unsigned long addr)
{
    struct find_ctx *ctx = data;
    (void)mod;
    if (ctx->addr || !addr || !name) return 0;
    if (!streq(name, ctx->name)) return 0;
    ctx->addr = addr;
    return 1;
}

static unsigned long resolve(const char *name)
{
    struct find_ctx ctx = { .name = name, .addr = 0 };
    unsigned long direct = kallsyms_lookup_name(name);

    if (direct) return direct;
    if (!kallsyms_on_each_symbol) return 0;
    kallsyms_on_each_symbol(find_cb, &ctx);
    return ctx.addr;
}

static const char *fallback_symbols[] = {
    "fts_writeReadU8UX",
    "fts_writeRead",
    "fts_read_events",
};

static unsigned long resolve_target(void)
{
    unsigned long addr = resolve(cfg.symbol);

    if (addr || !cfg.autoprobe) return addr;

    for (int i = 0; i < (int)(sizeof(fallback_symbols) / sizeof(fallback_symbols[0])); i++) {
        if (streq(fallback_symbols[i], cfg.symbol)) continue;
        addr = resolve(fallback_symbols[i]);
        if (addr) {
            logki("fts-touch-backoff: '%s' missing, autoprobe using '%s'\n",
                  cfg.symbol, fallback_symbols[i]);
            return addr;
        }
    }
    return 0;
}

static int check_entry(unsigned long addr)
{
    unsigned int insn = *(volatile unsigned int *)addr;
    unsigned int insn2 = *(volatile unsigned int *)(addr + 4);

    if (cfg.strict) {
        if (insn != PROLOGUE_SCS) {
            logke("fts-touch-backoff: prologue %x at %lx is not the expected arm64 "
                  "SCS entry, refusing (use strict=0 to override)\n", insn, addr);
            return -3;
        }
        if (insn2 != FTS_SECOND_INSN) {
            logke("fts-touch-backoff: second insn %x at %lx does not match the FTS "
                  "status-read body, refusing (use strict=0 to override)\n", insn2, addr);
            return -3;
        }
        return 0;
    }
    /* loose mode: still require a plausible kernel text address */
    if ((addr >> 48) != 0xffff) {
        logke("fts-touch-backoff: %lx is not kernel text, refusing\n", addr);
        return -3;
    }
    return 0;
}

/* ---- module lifecycle --------------------------------------------------- */

static long backoff_init(const char *args, const char *event, void *reserved)
{
    (void)event;
    (void)reserved;

    parse_args(args);

    msleep_fn = (void *)resolve("msleep");
    if (!msleep_fn) {
        logke("fts-touch-backoff: msleep not found\n");
        return -5;
    }

    target_addr = resolve_target();
    if (!target_addr) {
        logke("fts-touch-backoff: '%s' not found\n", cfg.symbol);
        return -2;
    }

    int rc = check_entry(target_addr);
    if (rc) return rc;

    hook_err_t err = hook_wrap6((void *)target_addr, NULL, after_read, NULL);
    if (err) {
        logke("fts-touch-backoff: hook_wrap6 failed: %d\n", err);
        return -4;
    }

    hooked = 1;
    logki("fts-touch-backoff: armed %s at %lx (cmd=%x len=%u streak=%u max=%u ms)\n",
          cfg.symbol, target_addr, cfg.cmd, cfg.len, cfg.streak, cfg.max_ms);
    return 0;
}

static long backoff_ctl0(const char *ctl_args, char *__user out_msg, int outlen)
{
    char buf[224];
    int n = 0;
    (void)ctl_args;

    if (!out_msg || outlen <= 0) return -22;

    n += snprintf(buf + n, sizeof(buf) - n, "symbol=%s target=%lx hooked=%d ",
                  cfg.symbol, target_addr, hooked);
    n += snprintf(buf + n, sizeof(buf) - n, "cmd=%x len=%u streak=%u/%u maxms=%u ",
                  cfg.cmd, cfg.len, empty_streak, cfg.streak_max, cfg.max_ms);
    n += snprintf(buf + n, sizeof(buf) - n, "reads=%lu empty=%lu delays=%lu slept_ms=%lu",
                  stat_reads, stat_empty, stat_delays, stat_ms);

    if (n > outlen - 1) n = outlen - 1;
    if (n < 0) n = 0;
    compat_copy_to_user(out_msg, buf, n);
    return 0;
}

static long backoff_exit(void *reserved)
{
    (void)reserved;

    if (hooked) {
        hook_unwrap((void *)target_addr, NULL, after_read);
        hooked = 0;
    }
    logki("fts-touch-backoff: unloaded (reads=%lu empty=%lu delays=%lu)\n",
          stat_reads, stat_empty, stat_delays);
    return 0;
}

KPM_INIT(backoff_init);
KPM_CTL0(backoff_ctl0);
KPM_EXIT(backoff_exit);
