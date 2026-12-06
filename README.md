# print-estimator

Moonraker's `[analysis]` with the IFS filament-change time counted in.

`klipper_estimator` estimates a G-code file from the moves it can see. It
does not expand Klipper macros, so an IFS filament change costs it 0
seconds and the estimate is short by the time every swap really takes.
This plugin ships a wrapper that puts that time back before the estimate
is taken, so the print time Moonraker reports matches the print.

With the plugin installed, `enable_auto_analysis` is on: every uploaded
file is re-estimated by itself, so the print time Fluidd/Mainsail shows
already includes the IFS changes. This is opt-in by design: the plugin is
what the owner installs, so Kiln OS itself never touches anyone's G-code.
If you would rather estimate on demand only, set `enable_auto_analysis` to
`False`; the *Estimate* action in Fluidd/Mainsail and
`POST /server/analysis/process` keep working.

## How it works

`klipper_estimator` understands one way to add time it did not count:

    ; ESTIMATOR_ADD_TIME <seconds> <description>

`ifs-swap-time.py` computes the swap time from the live `ifs.py` and
Moonraker state, and writes one such marker after every `T<N>` line. The
wrapper runs that before `post-process`, then calls the real estimator,
which rewrites `M73 P<percent> R<minutes>` by the running time. Markers
after each tool change (not one total at the top) keep the progress bar
from jumping, and `post-process` is the only path that needs them, so
`estimate` and `dump-config` pass straight through.

## Layout

    plugin.json            plugin metadata
    plugin.cfg             no Klipper config (comments only)
    moonraker.conf         the [analysis] section, auto analysis on
    root/install.sh        copies the files into place (ROOT=1)
    root/update.sh         same, after a git update changed root/
    root/uninstall.sh      removes the files again
    root/klipper_estimator_linux       the wrapper Moonraker calls
    root/klipper_estimator_linux.real  the real klipper_estimator binary
    root/ifs-swap-time.py              the swap-time calculator
    lib/                   the same two sources, kept for reading

Moonraker's `[analysis]` uses a fixed path with no option to move it:
`<data_path>/tools/klipper_estimator/klipper_estimator_<platform>`. The
`moonraker.conf` here sets `platform: linux`, and `root/install.sh` puts
the wrapper under that name, the real binary next to it as `.real`, and
`ifs-swap-time.py` beside them.

## Install

From the catalog, the plugin manager installs it and runs `root/` for
you. To enable it with the files copied into place:

    ENABLE_PLUGIN NAME=print-estimator ROOT=1

Then restart Moonraker (or the printer). Disabling or removing the plugin
runs `root/uninstall.sh` and takes the three files back out; Moonraker
downloads the stock estimator again on its next start if it needs one.

By hand (a git clone under `/data/ad5x/plugins/print-estimator`):

    cd /data/ad5x/plugins/print-estimator/root
    sh ./install.sh

## Notes

- The files are copied from `root/` as they are; nothing under the
  plugin directory is executed as root.
- `default_estimator_cfg.json` is not shipped: Moonraker writes it itself
  from the live printer config the first time it needs it.
- Tested on the AD5X. `estimate` on a 17.8 MB, 583386-move file takes
  about 6 s; the full wrapper `post-process` path, swap time included,
  about 3 minutes.

## License

MIT.
