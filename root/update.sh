#!/bin/sh
# print-estimator: re-copy the estimator files after the plugin updated.
#
# The plugin manager runs this as root when a git update changed root/,
# so a new wrapper or binary lands where Moonraker's [analysis] looks.
# It is the same work as install.sh: run it from this directory (root's
# own copy of root/), never from PLUGIN_DIR.

set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

exec /bin/sh "$HERE/install.sh"
