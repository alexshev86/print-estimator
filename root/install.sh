#!/bin/sh
# print-estimator: put the estimator files where Moonraker's [analysis]
# looks for them.
#
# This runs as root, when the plugin is enabled with ROOT=1
# (ENABLE_PLUGIN NAME=print-estimator ROOT=1). The files are copied from
# this directory -- the root's own copy of the plugin's root/, which the
# plugin manager packed and verified. PLUGIN_DIR is deliberately NOT the
# source: it is owned by the klipper user and can change under us. Here
# nothing from PLUGIN_DIR is read at all.
#
# Moonraker's [analysis] uses a fixed path, with no option to move it:
#   <data_path>/tools/klipper_estimator/klipper_estimator_<platform>
# and moonraker.conf of this plugin sets platform: linux, so the path is
# the one below. The wrapper is installed under the name [analysis]
# calls; the real binary sits next to it as .real (the wrapper finds it
# by suffix), and the stage scripts (analyze_file.py = stage 1,
# ifs-swap-time.py = stage 2) sit next to that (found by name).

set -eu

DEST="/data/ad5x/printer_data/tools/klipper_estimator"
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

WRAPPER="klipper_estimator_linux"        # our wrapper, the name Moonraker calls
REAL="klipper_estimator_linux.real"      # the real klipper_estimator binary
ANALYZE="analyze_file.py"                # stage 1: tail (types/colors/marker)
SWAP="ifs-swap-time.py"                  # stage 2: scan/classify + markers
CALIB="ifs_calibration.py"               # calibration store + measurement

log() { echo "print-estimator: $*"; }

for f in "$WRAPPER" "$REAL" "$SWAP" "$CALIB" "$ANALYZE"; do
    if [ ! -f "$HERE/$f" ]; then
        log "missing $f next to $0"
        exit 1
    fi
done

mkdir -p "$DEST"

# The real binary first, then the wrapper over the name Moonraker calls.
cp -f "$HERE/$REAL"    "$DEST/$REAL"
cp -f "$HERE/$SWAP"    "$DEST/$SWAP"
cp -f "$HERE/$CALIB"   "$DEST/$CALIB"
cp -f "$HERE/$ANALYZE" "$DEST/$ANALYZE"
cp -f "$HERE/$WRAPPER" "$DEST/$WRAPPER"
chmod 0755 "$DEST/$WRAPPER" "$DEST/$REAL"
chmod 0644 "$DEST/$SWAP" "$DEST/$CALIB" "$DEST/$ANALYZE"

# This script runs as root, so the copies above (and a freshly made $DEST)
# would be root's. Moonraker's [analysis] runs as klipper: it runs the
# wrapper and writes its own default_estimator_cfg.json and release_info.json
# into this directory. Hand the directory and the files to klipper, as the
# rest of printer_data is (S05ad5x-data chowns the tree), or [analysis]
# fails with "Permission denied" on those files.
chown -R klipper:klipper "$DEST"

log "installed $WRAPPER, $REAL, $ANALYZE, $SWAP and $CALIB in $DEST (owner klipper:klipper)"
exit 0
