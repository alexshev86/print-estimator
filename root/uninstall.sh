#!/bin/sh
# print-estimator: remove what install.sh put in place.
#
# Runs as root when the plugin is disabled or removed. Only the files
# this plugin owns are removed. The directory itself and anything
# Moonraker keeps there (default_estimator_cfg.json, release_info.json)
# are left alone. With the wrapper gone, Moonraker's [analysis] downloads
# the stock klipper_estimator again on its next start if it needs one.

set -eu

DEST="/data/ad5x/printer_data/tools/klipper_estimator"

log() { echo "print-estimator: $*"; }

for f in klipper_estimator_linux klipper_estimator_linux.real analyze_file.py ifs-swap-time.py ifs_calibration.py i18n.py i18n_lang; do
    if [ -f "$DEST/$f" ]; then
        rm -f "$DEST/$f"
        log "removed $DEST/$f"
    fi
done

exit 0
