# print-estimator

Moonraker's `[analysis]` with the IFS filament-change time counted in.

`klipper_estimator` estimates a G-code file from the moves it can see. It
does not expand Klipper macros, so an IFS filament change costs it 0
seconds and the estimate is short by the time every swap really takes.
This plugin ships a wrapper that puts that time back before the estimate
is taken, so the print time Moonraker reports matches the print.

Nothing happens on upload: `enable_auto_analysis` is off. You run the
estimate on demand -- in Fluidd, right-click a file in the Jobs list and
choose *Perform Time Analysis* (the *Estimate* action; the same as
`POST /server/analysis/process`). While it runs, a dialog appears in
Fluidd with the current phase, so it is never a silent background job.

This is opt-in by design: the plugin is what the owner installs, so Kiln
OS itself never touches anyone's G-code. If you would rather have every
upload re-estimated by itself, set `enable_auto_analysis` to `True`.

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

While it runs, the wrapper posts `RESPOND TYPE=command MSG="action:prompt_..."`
to Moonraker, and Fluidd draws its `action:prompt` dialog from that. There
are three updates, one per phase: *counting the IFS swap time* ->
*re-estimating the print time* -> *done* (with the resulting minutes).
`TYPE=command` is what makes Klipper prefix the line with `// ` (not
`echo: `), which is the only form Fluidd reads as a window command. The
dialog is left open for the user to close. If Moonraker cannot be reached,
the indicator is skipped silently -- the estimate itself must not fail
because a window did not show.

### Buttons

The dialog has buttons, sent to the wrapper as G-code through
`RESPOND MSG=...` and read back from `/server/gcode_store`.

- *Cancel* is offered only while `ifs-swap-time.py` runs. That phase
  writes the file atomically (a temp file plus `os.replace`), so killing
  it leaves the G-code untouched. On the real `post-process` phase there
  is no Cancel button: the estimator rewrites the file in place, and
  interrupting it would leave the file broken.
- *Already estimated.* After a successful run the wrapper appends
  `; Processed by ifs_estimator <version>` to the file. Before it starts,
  it reads the last 64 KB: if that marker is there, it asks
  *Re-estimate?* with *Re-estimate* and *Cancel* buttons. No answer
  within `PE_ESTIMATOR_REDO_TIMEOUT` seconds (60 by default) -- or the
  dialog closed with the cross -- leaves the file as it is.
- *Not calibrated.* When the file's filament type has no calibration, the
  wrapper says so and offers *Continue* (analyse with the default times --
  the estimate may be off) and *Cancel*. No answer or the cross -- same as
  *Continue*. To calibrate, run `PRINT_ESTIMATOR_CALIBRATE` from Fluidd's
  macro panel (see below) and then the analysis again.

## Calibration button (Fluidd)

Fluidd's macro panel shows the plugin's `PRINT_ESTIMATOR_CALIBRATE` macro
(plugin.cfg). Call it with the filament type as a named parameter:

    PRINT_ESTIMATOR_CALIBRATE TYPE=PLA

The macro passes the type to the Moonraker remote method
`print_estimator_calibrate` (moonraker/components/print_estimator.py, loaded
because moonraker.conf has `[print_estimator]`), which starts
`ifs_calibration.py calibrate --type PLA` in the background and refuses while
a print is running. The progress lands in
`/data/ad5x/printer_data/logs/print_estimator_calibration.log`.

The run shows windows in Fluidd. If fewer than two slots hold a filament of
the requested type, a window says the calibration is impossible and stops.
Otherwise a window asks to confirm (the bed must be free) with
[Continue/Cancel]; on *Continue* a test filament change runs as a real print.
Before the print, if the extruder does not already hold the white slot, that
slot is loaded (one unmarked `IFS_SWAP FORCE=1`). The run then measures THREE
swaps: 1) white→black purged, 2) black→white purged, 3) white→black no-purge.
Swaps 1–2 go through `T0`/`T1` (the tool map is used); swap 3 is a direct
no-purge `IFS_SWAP`. `light_to_dark` comes from swap 1 (measured as-is: no
first-swap extra is added — on this printer the first swap equals the later
ones), `dark_to_light` from swap 2, `no_purge` from swap 3. The two chosen
slots are mapped to `T0`/`T1` and coloured white/black for the run; the tool
map and the colours are restored afterwards — also if the print is cancelled.
The measured times are stored in `calibration.json` next to the script.


### Recalibrate after changing a swap

The measured times are the IFS's own, so a setting that changes what a
swap does changes them: recalibrate the type after touching one. The ones
that count: under `[ifs]` in `local.cfg` -- `flush_length`, `flush_speed`,
`push_length`, `push_speed`, `purge_rounds`, `purge_volume_threshold`,
`sensor_purge` (with `purge_step`/`purge_confirm`/`purge_finish`),
`prime_length`, `pre_cut_retract_length`, `retract_length`/`retract_speed`,
`load_speed`/`unload_length`/`unload_speed` (and what `IFS_TUNE` saves),
`stock_color_quirk`, `purge_mode_variable`/`prime_at_print`; the wipe and
brush macros `_KILN_IFS_SWAP_WIPE` (`swap_wipes`/`swap_brush`, and the
`material_swap_*` overrides) and `_NOZZLE_BRUSH` (`passes`,
`material_passes`); and a `purge_gcode`/`purge_start_gcode`/`unload_gcode`
replaced in `local.cfg`. A nozzle change counts too: `flush_speed` is set
for the nozzle.

### Why a time per filament type

With Kiln OS's stock settings a swap is the same for every filament:
calibrating PLA and PETG gives the same time, because nothing in a swap
reads the plastic. The plugin still stores a time per type and picks it by
the type the file declares, because the type can change a swap: set
`material_swap_wipes`/`material_swap_brush` (or `material_passes`) for one
type -- extra brush strokes for PETG, say -- and that type's swaps take
longer than PLA's. The per-type store is what lets such a difference be
counted in the estimate.

### Why the estimate uses the file's colours

A swap's time depends on how much it purges, and that comes from the two
colours. The plugin reads the colours the file declares (its header, per
tool) and works out the purge rounds with the same `flush_volume` formula
the IFS uses: over `purge_volume_threshold` (400) means two rounds, else
one (an unknown colour means two). Each swap is then priced at the
calibrated `dark_to_light` (two rounds) or `light_to_dark` (one) time. The
estimate therefore matches a print run with those colours. If the print is
really run with other colours in the slots, the real purge, and so the swap
time, can differ and the estimate can be off: a black-to-white change is
two rounds, white to black one, so the same file on swapped colours changes
what each swap costs. The colours set in the IFS must match the colours in
the file.

## The estimator binary

`root/klipper_estimator_linux.real` is a prebuilt MIPS binary of Annex
Engineering's `klipper_estimator` (MIT), from the fork
[`alexshev86/klipper-estimator-mips`](https://github.com/alexshev86/klipper-estimator-mips)
at commit `f2fd2b2` (tag `v3.7.4`), which is upstream `v3.7.3` (`dbcff4a`)
plus the planner fix that stops the OOM on files with several
`; ESTIMATOR_ADD_TIME` markers.

[`SOURCES`](SOURCES) names all of that in one place -- the pin, the upstream
it is based on, every change the fork makes against upstream, the Rust
nightly, the target spec, the build flags and the binary's sha256 -- and
[`tools/build_estimator.sh`](tools/build_estimator.sh) builds it again from
that pin and stops when the result is not the shipped file.

## Layout

    plugin.json            plugin metadata
    plugin.cfg             the PRINT_ESTIMATOR_CALIBRATE macro (Fluidd button)
    moonraker.conf         [analysis], [print_estimator], [update_manager]
    moonraker/components/print_estimator.py   starts a calibration
    SOURCES                what root/klipper_estimator_linux.real is built from
    tools/build_estimator.sh   builds that binary from the pinned commit
    root/install.sh        copies the files into place (ROOT=1)
    root/update.sh         same, after a git update changed root/
    root/uninstall.sh      removes the files again
    root/klipper_estimator_linux       the wrapper Moonraker calls
    root/klipper_estimator_linux.real  the real klipper_estimator binary
    root/analyze_file.py               stage 1: file tail -> types/swaps/meta
    root/ifs-swap-time.py              stage 2: swap scan + markers
    root/ifs_calibration.py            the calibration store + measurement
    root/i18n.py                       prompt-window text + frozen language
    lib/                   the same sources, kept for reading

Moonraker's `[analysis]` uses a fixed path with no option to move it:
`<data_path>/tools/klipper_estimator/klipper_estimator_<platform>`. The
`moonraker.conf` here sets `platform: linux`, and `root/install.sh` puts
the wrapper under that name, the real binary next to it as `.real`, and
the stage scripts (`analyze_file.py`, `ifs-swap-time.py`,
`ifs_calibration.py`) plus `i18n.py` beside them.

## Install

From the catalog, the plugin manager installs it and runs `root/` for
you. To enable it with the files copied into place:

    ENABLE_PLUGIN NAME=print-estimator ROOT=1

Then restart Moonraker (or the printer). Disabling or removing the plugin
runs `root/uninstall.sh` and takes the files back out; Moonraker
downloads the stock estimator again on its next start if it needs one.

By hand (a git clone under `/data/ad5x/plugins/print-estimator`):

    cd /data/ad5x/plugins/print-estimator/root
    sh ./install.sh

## Notes

- The files are copied from `root/` as they are; nothing under the
  plugin directory is executed as root.
- `default_estimator_cfg.json` is not shipped: Moonraker writes it itself
  from the live printer config the first time it needs it.
- The dialog needs Klipper's `[respond]` (Kiln OS's config has it on) and
  Moonraker on `localhost`. `PE_MOONRAKER` overrides the URL.
- The dialog text is bilingual (Russian/English). The language is frozen at
  **install/update time**: `root/install.sh` reads `language` from
  `/data/ad5x/helixscreen/config/settings.json` (`"ru"` -> Russian, anything
  else or a missing file -> English) once and writes it to the `i18n_lang`
  file next to `i18n.py`. The runtime reads only that file, so the windows
  keep this language until the plugin is installed or updated again; a
  missing `i18n_lang` means English. `PE_HELIX_SETTINGS` overrides the
  settings path at install time; `PE_I18N_LANG` forces the language and
  `PE_I18N_LANG_FILE` moves the frozen file (tests, a dev run). The window
  *text* and the button *labels* are translated; the button *tokens* the
  wrapper watches for in `/server/gcode_store` (`PRINT_ESTIMATOR_*`) never
  are.
- The buttons are read from `/server/gcode_store` once a second
  (`PE_ESTIMATOR_POLL`, 1.0 s); the *Re-estimate?* wait is
  `PE_ESTIMATOR_REDO_TIMEOUT` (60 s).
- Tests are described in [`docs/test_gcode.md`](docs/test_gcode.md).
- The plugin detects the no-purge mode both on the printer and in the
  file, but it has **not** yet been tested with the `zmod-compact`,
  `bambufy-compact` and `nopoop` plugins, nor with files sliced with the
  Bambufy profile. Until those runs are done, the estimate is not
  guaranteed to be exact for them.
- Tested on the AD5X. `estimate` on a 17.8 MB, 583386-move file takes
  about 6 s; the full wrapper `post-process` path, swap time included,
  about 3 minutes. Most of that is `ifs-swap-time.py` reading the file
  once per line; on a 41.8 MB, 412-swap file the scan went from about
  3m35s to about 45s when the per-line work was taken out of the regular
  expressions.

## License

MIT.
