#!/system/bin/sh
# Never re-arm on a fallback boot. Only a healthy, mounted patch may re-arm.
MODDIR=${0%/*}
n=0
while [ "$(getprop sys.boot_completed)" != 1 ] && [ "$n" -lt 180 ]; do
  sleep 1
  n=$((n + 1))
done
[ "$(getprop sys.boot_completed)" = 1 ] || exit 0
sleep 120
[ -f "$MODDIR/module.prop" ] && [ ! -e "$MODDIR/disable" ] && [ ! -e "$MODDIR/remove" ] || exit 0
/system/bin/sh "$MODDIR/rearm.sh" || exit 0
