#!/system/bin/sh
# Only this module's private paths are touched; no shared initrc is edited.
D=/metadata/watchdog/ksu/cindy_fts_guard
if [ -d "$D" ]; then
  printf 'DISARMED\n' > "$D/arm" 2>/dev/null || true
  sync
  rm -f "$D/arm" "$D/guard.sh" "$D/patch.ko" "$D/.arm.new"
  rmdir "$D/.rearm_lock" 2>/dev/null || true
  rmdir "$D" 2>/dev/null || true
fi
