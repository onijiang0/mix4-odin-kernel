#!/system/bin/sh
# Runs once from init, before vendor_modprobe. A failed check leaves stock FTS.
set -u
if [ "${FTS_TESTING:-0}" = 1 ]; then
  D=${FTS_ROOT:?}; TARGET=$D/original.ko; PAYLOAD=$D/patch.ko; ARM=$D/arm
  EXPECT_ORIGINAL=${FTS_ORIGINAL_SHA:?}; EXPECT_PATCH=${FTS_PATCH_SHA:?}
  KERNEL=$(cat "$D/kernel") || exit 10
else
  PATH=/system/bin:/system/xbin; export PATH
  D=/metadata/watchdog/ksu/cindy_fts_guard
  TARGET=/vendor/lib/modules/fts_touch_spi_k8.ko
  PAYLOAD=$D/patch.ko; ARM=$D/arm
  EXPECT_ORIGINAL=1fbfa925380fdd310a3bd169fd4ab7a2c06652980a3ca5b232788f8c4dfa8c8b
  EXPECT_PATCH=7ee7fad9b34ea8d007987ebdd5e8f94594264e4296e3a6295f1647fe9d05ae2d
  KERNEL=$(uname -r) || exit 10
fi
[ -f "$ARM" ] && [ ! -L "$ARM" ] && [ "$(cat "$ARM")" = ARMED ] || exit 12
# Important: fsync before bind; failures must never reach the mount command.
[ "${FTS_TEST_FAIL:-}" != disarm ] || exit 17
printf 'DISARMED\n' > "$ARM" || exit 18
sync || exit 19
[ "$(cat "$ARM")" = DISARMED ] || exit 20
[ "$KERNEL" = 5.10.302-qgki-odin-QiuChenly ] || exit 11
[ -f "$TARGET" ] && [ ! -L "$TARGET" ] && [ -f "$PAYLOAD" ] && [ ! -L "$PAYLOAD" ] || exit 13
A=$(sha256sum "$TARGET") || exit 14
B=$(sha256sum "$PAYLOAD") || exit 15
[ "${A%% *}" = "$EXPECT_ORIGINAL" ] && [ "${B%% *}" = "$EXPECT_PATCH" ] || exit 16
if [ "${FTS_TESTING:-0}" = 1 ]; then
  [ "${FTS_TEST_FAIL:-}" != mount ] || exit 21
  cat "$ARM" > "$D/mounted" || exit 22
else
  mount -o bind "$PAYLOAD" "$TARGET" || exit 21
  setprop sys.cindy_fts_guard active 2>/dev/null || true
fi
