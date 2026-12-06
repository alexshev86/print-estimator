# print-estimator: memory / OOM analysis

Why the re-estimate fails with a large (multi-MB) G-code file on the AD5X,
and what the measurements show. This is a diagnostic report; the plugin
itself is not changed by it.

## TL;DR

- The plugin's own phase (`ifs-swap-time.py --inject`) no longer OOMs: it
  streams the file and holds one line at a time.
- The OOM is in the **real `klipper_estimator_linux.real post-process`**
  (process `klipper_estimat`), not in plugin code.
- On a file **without** `ESTIMATOR_ADD_TIME` markers the estimator streams
  and uses ~5-6 MB on **any** size (5 MB ... 41.8 MB) -- it always succeeds.
- With **>= 2** markers the estimator switches to a mode where memory grows
  **with the file size** (~3.5x). 20 MB -> ~147 MB -> OOM on 238 MB RAM.
- So it is the **combination**: the markers switch the mode, the file size
  drives the memory in that mode. Neither alone is the cause.

## Environment

- Printer: FlashForge AD5X, 238 MB RAM, 64 MB swap, Python 3.14.5.
- Estimator: `klipper_estimator` 0.0.1 (`klipper_estimator_linux.real`,
  5.5 MB binary), invoked by Moonraker `[analysis]` as
  `klipper_estimator_linux --config_file default_estimator_cfg.json post-process <file>`.
- Plugin wrapper `klipper_estimator_linux` runs two phases: (1) our
  `ifs-swap-time.py --inject`, (2) the real `.real post-process`.
- Test files live in `/data/ad5x/tmp-bench/`; measurements via
  `/proc/<pid>/status` (VmRSS / VmHWM / VmSwap), polled every 50 ms.
- All file copies are **binary** (`shutil.copyfile` / `rb`+`wb`) so no byte
  is altered. (An earlier run used text mode with `errors="replace"` and
  distorted the byte count -- discarded.)

## Test 1 -- clean source vs the injected file (41.8 MB)

| File | Markers | rc | time | peak VmRSS | peak VmSwap |
|------|---------|----|------|------------|-------------|
| `big_src.gcode` (source, no markers) | 0 | 0 OK | 18.7 s | 6 MB | 0 MB |
| `real_test.gcode` (injected) | 412 | -9 OOM | 7.3 s | 143 MB | 32 MB |

Size difference is exactly `412 * 42 = 17304` bytes -- the only difference
is the markers. Clean: 6 MB. Markers: 143 MB.

`dmesg` at the failure:

```
oom-kill: ... task=klipper_estimat, pid=..., uid=0
Out of memory: Killed process (klipper_estimat)
  total-vm:293456kB, anon-rss:146240kB, UID:0 oom_score_adj:0
```

## Test 2 -- memory vs number of markers (same 41.8 MB file)

| Markers | rc | time | VmRSS | VmSwap |
|---------|----|------|-------|--------|
| 0 | 0 OK | 19.8 s | 6 MB | 0 MB |
| 1 | 0 OK | 18.9 s | 6 MB | 0 MB |
| 2 | -9 OOM | 6.9 s | 145 MB | 33 MB |
| 5 | -9 OOM | 6.3 s | 147 MB | 33 MB |
| 10 | -9 OOM | 6.9 s | 143 MB | 33 MB |
| 50 | -9 OOM | 7.4 s | 149 MB | 32 MB |
| 100 | -9 OOM | 6.5 s | 146 MB | 33 MB |
| 412 | -9 OOM | 6.6 s | 148 MB | 33 MB |

Step function, not linear: 0 and 1 marker -> 6 MB; from **2** markers ->
~145 MB; then flat (2 == 412). The switch flips at 2 markers, the count
above that does not matter.

## Test 3 -- memory vs file size (cut `big_src.gcode`, 413 tool changes)

Cut to ~N MB on a line boundary; "with markers" = a marker after every
`T<>` inside the cut.

| Size | T<> | clean (no markers) | with markers |
|------|-----|--------------------|--------------|
| 5 MB | 17 | 5 MB, rc=0 OK | 13 MB, rc=0 OK |
| 10 MB | 52 | 5 MB, rc=0 OK | 72 MB, rc=0 OK |
| 20 MB | 149 | 5 MB, rc=0 OK | 147 MB, rc=-9 OOM |
| 30 MB | 253 | 6 MB, rc=0 OK | 151 MB, rc=-9 OOM |
| 41.8 MB | 413 | 6 MB, rc=0 OK | 147 MB, rc=-9 OOM |

- Clean: constant ~5-6 MB at every size (streaming).
- With markers: 13 -> 72 -> 147 MB, i.e. **proportional to the file size**
  (roughly 3.5x).
- OOM threshold for a marked file is between **10 and 20 MB** on this printer.

## Mechanism

`ESTIMATOR_ADD_TIME` (from the 2nd marker on) makes the real estimator stop
streaming and **buffer the whole file**; in that mode resident memory is
~3.5x the file size. A small file (1.6 MB, 8 changes) therefore works --
memory stays tiny. A 41.8 MB file needs ~145 MB, which does not fit in
238 MB RAM together with the rest of the system -> OOM.

So: the markers *enable* the mode, the *file size* kills the process.
Neither factor alone reproduces the failure.

## Test scripts

- `monitor_mem.py`   -- peak memory of `.real` on one file (`/proc` poll).
- `mem_by_markers.py`-- memory vs marker count on one file.
- `mem_by_size.py`   -- memory vs file size, with/without markers.
- `mem_by_cut.py`    -- cut one file to 5/10/20/30/41.8 MB, both variants.

Run on the printer:

```
python3 tests/monitor_mem.py /data/ad5x/tmp-bench/big_src.gcode "clean"
python3 tests/mem_by_markers.py
python3 tests/mem_by_size.py
python3 tests/mem_by_cut.py
```

`mem_by_*` expect `/data/ad5x/tmp-bench/big_src.gcode` (the 41.8 MB source
**without** markers) and the real binary at
`/data/ad5x/printer_data/tools/klipper_estimator/klipper_estimator_linux.real`.
