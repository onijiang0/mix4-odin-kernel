#!/system/bin/sh
# Invoked by service only after boot completion plus a stability window.
set -u
if [ "${FTS_TESTING:-0}" = 1 ]; then
 D=${FTS_ROOT:?}; ARM=$D/arm; TARGET=$D/vendor.ko; MOUNTS=$D/mountinfo
 EXPECT_PATCH=${FTS_PATCH_SHA:?}; KERNEL=$(cat "$D/kernel") || exit 10
 BOOT=$(cat "$D/boot") || exit 11; MOD=$D
else
 PATH=/system/bin:/system/xbin; export PATH
 D=/metadata/watchdog/ksu/cindy_fts_guard; ARM=$D/arm
 TARGET=/vendor/lib/modules/fts_touch_spi_k8.ko; MOUNTS=/proc/self/mountinfo
 MOD=/data/adb/modules/cindy_fts_guard
 EXPECT_PATCH=7ee7fad9b34ea8d007987ebdd5e8f94594264e4296e3a6295f1647fe9d05ae2d
 KERNEL=$(uname -r) || exit 10; BOOT=$(getprop sys.boot_completed) || exit 11
 [ -f "$MOD/module.prop" ] || exit 12
fi
[ "$KERNEL" = 5.10.302-qgki-odin-QiuChenly ] && [ "$BOOT" = 1 ] || exit 13
[ ! -e "$MOD/disable" ] && [ ! -e "$MOD/remove" ] || exit 14
if [ "${FTS_TESTING:-0}" = 1 ]; then
  [ "$(cat "$D/module_loaded")" = 1 ] && [ "$(cat "$D/input_fts")" = 1 ] || exit 28
else
  [ -d /sys/module/fts_touch_spi ] || exit 28
  INPUT_FOUND=0
  for N in /sys/class/input/event*/device/name; do
    if [ -r "$N" ] && [ "$(cat "$N")" = fts ]; then INPUT_FOUND=1; break; fi
  done
  [ "$INPUT_FOUND" = 1 ] || exit 29
fi
[ -f "$ARM" ] && [ ! -L "$ARM" ] && [ "$(cat "$ARM")" = DISARMED ] || exit 15
H=$(sha256sum "$TARGET") || exit 16
[ "${H%% *}" = "$EXPECT_PATCH" ] || exit 17
awk '$4 == "/watchdog/ksu/cindy_fts_guard/patch.ko" && $5 == "/vendor/lib/modules/fts_touch_spi_k8.ko" {found=1} END {exit !found}' "$MOUNTS" || exit 18
mkdir "$D/.rearm_lock" || exit 19
cleanup() { rm -f "$D/.arm.new"; rmdir "$D/.rearm_lock" 2>/dev/null || true; }
trap cleanup EXIT HUP INT TERM
umask 077
[ ! -e "$D/.arm.new" ] && [ ! -L "$D/.arm.new" ] || exit 20
printf 'ARMED\n' > "$D/.arm.new" || exit 21
sync || exit 22
[ "${FTS_TEST_FAIL:-}" != precommit ] || exit 23
[ ! -e "$MOD/disable" ] && [ ! -e "$MOD/remove" ] || exit 24
if [ "${FTS_TESTING:-0}" != 1 ]; then [ -f "$MOD/module.prop" ] || exit 24; fi
mv -f "$D/.arm.new" "$ARM" || exit 25
sync || exit 26
[ "$(cat "$ARM")" = ARMED ] || exit 27
