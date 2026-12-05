#!/system/bin/sh
# Run by SukiSU installer. Stages only next-boot inputs; never mounts or reboots.
set -u
if [ "${FTS_TESTING:-0}" = 1 ]; then
  T=${FTS_ROOT:?}; D=$T/state; TARGET=$T/vendor.ko; PAYLOAD=$T/payload.ko
  GUARD=$T/guard.sh; EXPECT_ORIGINAL=${FTS_ORIGINAL_SHA:?}; EXPECT_PATCH=${FTS_PATCH_SHA:?}
  KERNEL=$(cat "$T/kernel") || exit 10
else
  PATH=/system/bin:/system/xbin; export PATH
  D=/metadata/watchdog/ksu/cindy_fts_guard
  TARGET=/vendor/lib/modules/fts_touch_spi_k8.ko
  PAYLOAD=${MODPATH:?}/patch.ko; GUARD=$MODPATH/early_guard.sh
  EXPECT_ORIGINAL=1fbfa925380fdd310a3bd169fd4ab7a2c06652980a3ca5b232788f8c4dfa8c8b
  EXPECT_PATCH=7ee7fad9b34ea8d007987ebdd5e8f94594264e4296e3a6295f1647fe9d05ae2d
  KERNEL=$(uname -r) || exit 10
  [ "$(getprop ro.product.device)" = odin ] || exit 11
fi
[ "$KERNEL" = 5.10.302-qgki-odin-QiuChenly ] || exit 12
[ -f "$TARGET" ] && [ -f "$PAYLOAD" ] && [ -f "$GUARD" ] || exit 13
V=$(sha256sum "$TARGET") || exit 14
P=$(sha256sum "$PAYLOAD") || exit 15
V=${V%% *}; P=${P%% *}
[ "$V" = "$EXPECT_ORIGINAL" ] || [ "$V" = "$EXPECT_PATCH" ] || exit 16
[ "$P" = "$EXPECT_PATCH" ] || exit 17
# Refuse to overwrite prior state; in particular, never accidentally re-arm it.
mkdir "$D" || exit 18
cleanup() { rm -f "$D/guard.sh" "$D/patch.ko" "$D/arm"; rmdir "$D" 2>/dev/null || true; }
trap cleanup EXIT HUP INT TERM
chmod 0700 "$D" || exit 18
cp "$PAYLOAD" "$D/patch.ko" || exit 19
cp "$GUARD" "$D/guard.sh" || exit 20
chmod 0644 "$D/patch.ko" "$D/guard.sh" || exit 21
if [ "${FTS_TESTING:-0}" != 1 ]; then
  chcon u:object_r:vendor_file:s0 "$D/patch.ko" || exit 22
  chcon u:object_r:metadata_file:s0 "$D/guard.sh" || exit 23
fi
printf 'ARMED\n' > "$D/arm" || exit 24
chmod 0600 "$D/arm" || exit 25
sync || exit 26
[ "$(cat "$D/arm")" = ARMED ] || exit 27
trap - EXIT HUP INT TERM
echo STAGED_FOR_NEXT_BOOT
