#!/system/bin/sh
# fts-touch-backoff: load the odin FTS empty-FIFO backoff KPM at boot.
#
# Hot-load only: no boot image patch, no vendor .ko replacement, no bind mount.
# The KPM verifies the fts_writeReadU8UX prologue before hooking, so a ROM or
# kernel change makes it refuse to load instead of corrupting touch input.
#
# Undo:  touch /data/adb/kpm/disable   (then reboot, or unload manually)
# Check: /data/adb/kpm/kpatch su kpm ctl0 fts-touch-backoff s

DIR=/data/adb/kpm
KP=$DIR/kpatch
KPM=$DIR/fts_touch_backoff.kpm
LOG=$DIR/load.log
TAG=fts-backoff

kp_log() {
    echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"
    log -t "$TAG" "$*" 2>/dev/null
}

[ -e "$DIR/disable" ] && { kp_log "disabled by flag, skip"; exit 0; }
[ -x "$KP" ] || { kp_log "missing $KP"; exit 0; }
[ -f "$KPM" ] || { kp_log "missing $KPM"; exit 0; }

# Keep the log from growing without bound.
[ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 65536 ] && mv -f "$LOG" "$LOG.old"

n=0
while [ "$(getprop sys.boot_completed)" != 1 ] && [ "$n" -lt 240 ]; do
    sleep 1
    n=$((n + 1))
done
[ "$(getprop sys.boot_completed)" = 1 ] || { kp_log "boot not completed, give up"; exit 0; }

# The vendor FTS module must be loaded and its symbols visible before hooking.
n=0
while [ "$n" -lt 120 ]; do
    if awk '$3=="fts_writeReadU8UX"{f=1;exit} END{exit !f}' /proc/kallsyms 2>/dev/null; then
        break
    fi
    sleep 1
    n=$((n + 1))
done
awk '$3=="fts_writeReadU8UX"{f=1;exit} END{exit !f}' /proc/kallsyms 2>/dev/null || {
    kp_log "fts_writeReadU8UX never appeared (driver not loaded?), skip"
    exit 0
}

# Already loaded (e.g. manual load or emulated soft reboot): stay idempotent.
if "$KP" su kpm list 2>/dev/null | grep -qx "fts-touch-backoff"; then
    kp_log "already loaded, nothing to do"
    exit 0
fi

out=$("$KP" su kpm load "$KPM" 2>&1)
rc=$?
if [ "$rc" = 0 ] && "$KP" su kpm list 2>/dev/null | grep -qx "fts-touch-backoff"; then
    kp_log "loaded ok: $(date +%s)"
else
    kp_log "load failed rc=$rc out=$out"
fi
