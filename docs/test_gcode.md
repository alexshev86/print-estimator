# g-code test results

A report on real testing of the print-estimator plugin: file analysis + real
printing, comparing the estimator's estimate against the slicer and against
reality.

---

## Where the print-time count starts

Established by direct measurement: **the print-time count starts at the first
extrusion**, not at the start of the G-code. Anything before the first
extrusion (heating, `G28`, mesh, prime line) is not part of that time — and it
differs for the three extruder states at start.

### The three states and what the count includes

| Extruder state at start | The count starts at… | What is excluded |
|---|---|---|
| Filament already loaded | **prime line** | — (prime line counted) |
| Extruder empty | **start of the purge** (filament loading) | — |
| A different filament in the extruder | **start of the purge** (filament loading) | — |

### Numbers from a live run

For a file where the filament was already loaded:

| Source | Time |
|---|---|
| Slicer estimate | 17:14 |
| klipper_estimator estimate | 17:19 |
| **Real print** | **17:30** |

The prime line lasts **≈10 s**. It lives in `PRINT_START`, so
**klipper_estimator does not see it** — hence the gap between the estimate
(17:19) and reality (17:30): the missing ≈10 s is the prime line.
klipper_estimator counts only the moves inside the file, and `PRINT_START`
(together with the prime line) is not part of the file.

### Key conclusion

**The print-time count starts at the first extrusion.** Both **Fluidd** and
**HelixScreen** do this — both count from the first extrusion, not from the
start of the G-code. Therefore:

- when the filament is already loaded — the count runs from the prime line
  (the first extrusion *is* the prime line);
- when the extruder is empty or holds another filament — the count runs from
  the start of the purge (the first extrusion happens in the purge while
  loading the filament).

This explains why the slicer/klipper_estimator estimates (17:14/17:19) are
shorter than reality (17:30) by ≈10–16 s: they do not include the prime line
from `PRINT_START`.

### Separately: HelixScreen overestimates in the 2nd and 3rd cases

In the **second and third** states (extruder empty / holds another filament)
HelixScreen, conversely, **starts overestimating** the print time badly —
especially noticeably **at the start** of the print. The reason is the same:
the count starts at the beginning of the purge (the first extrusion during
filament loading), and the purge/loading at the start is slow and uneven, so
the initial estimate drifts up. As the print goes on the estimate usually
recovers. This is one more argument that the first extrusion is the reference
point, not the start of the G-code.

---

## Test 1 `TEST_PE_PETG_20m42s.gcode`

### File description

- Sliced in **Orca Slicer v2.5.3**.
- Printer profile: **"AD5X 0.4 nozzle (Kiln)"**.
- Print profile: **"0.20mm Standard @Kiln AD5X 0.4"** —
  i.e. the stock profile shipped with Kiln OS.
- **Prime tower enabled.**
- **Prime tower flush volume: 45 mm³.**


### The three numbers to compare

| Source | Time |
|---|---|
| Slicer estimate | **1242 s (20m 42s)** |
| Plugin estimate (estimator + 10 swap markers) | **1469 s (24m 29s)** |
| Reality (`print_duration`) | **1487 s (24m 47s)** |
| Pure klipper_estimator (base, no swap markers) | 450.5 s (7m 31s) |

The plugin inserted 10 markers (`ESTIMATOR_ADD_TIME`):
5× `76.19` (light→dark) + 5× `127.52` (dark→light),
total insertions **1018.55 s** — from the live PETG calibration
(`light_to_dark 76.19`, `dark_to_light 127.52`).

`ESTIMATOR_ADD_TIME` markers in the file (lines):
4355, 5371, 6837, 7854, 8960, 10159, 11359, 12465, 13504, 14780.


### Error

| Comparison | Abs. | Rel. |
|---|---|---|
| **Plugin: 1469 s vs reality 1487 s** | **−18 s** | **−1.2 %** |
| Slicer: 1242 s vs reality 1487 s | −245 s | **−16.5 %** |
| Pure klipper_estimator: 450.5 s vs reality 1487 s | −1036 s | −69.7 % |
| Plugin 1469 s vs slicer 1242 s | +227 s | +18.3 % |

### Conclusions

- **The plugin is more accurate than the slicer.** The plugin's estimate
  deviated from reality by **−1.2 %** (−18 s), while the slicer fell short by
  **−16.5 %** (−245 s).
- The slicer underestimates because its filament-swap estimate is noticeably
  more optimistic than the real IFS mechanics (by calibration one swap is
  light→dark ≈ 76.2 s, dark→light ≈ 127.5 s).
- The plugin "overestimates" versus the slicer (+227 s) — but that very
  overestimate is what brings it closer to the truth.
- Pure klipper_estimator (no swap markers) gives no swap estimate:
  shortfall ≈ 70 %.

**Summary: estimate error with the plugin = −1.2 % (−18 s), with the slicer =
−16.5 % (−245 s), with pure klipper_estimator = −69.7 %.** The plugin improves
estimate accuracy roughly 13× relative to the slicer.


---

## Test 2 `TEST_PE_40_PETG_1h17m.gcode`

### File description

- Sliced in **Orca Slicer v2.5.3**.
- Printer profile: **"AD5X 0.4 nozzle (Kiln)"**.
- Print profile: **"0.20mm Standard @Kiln AD5X 0.4"**.
- **Prime tower enabled.**
**Prime tower flush volume: 20 mm³.**
- **40 filament swaps** (20× light→dark + 20× dark→light) — a stress test for
  colour swaps: swap time dominates over print time.
- Two tools: `filament used [mm] = 1489.78, 860.89`,
  `[g] = 4.55, 2.63`.

### The three numbers to compare

| Source | Time |
|---|---|
| Slicer estimate | **4604 s (1h 16m 44s)** |
| Plugin estimate (estimator + 40 swap markers) | **5586 s (1h 33m 6s)** |
| Reality (last run, `print_duration`) | **5620 s (1h 33m 40s)** |
| Pure klipper_estimator (base, no swap markers) | 1512 s (25m 12s) |

The plugin inserted 40 markers (`ESTIMATOR_ADD_TIME`):
20× `76.19` (light→dark) + 20× `127.52` (dark→light),
total insertions **4074.2 s** — from the live PETG calibration
(`light_to_dark 76.19`, `dark_to_light 127.52`).

`ESTIMATOR_ADD_TIME` markers in the file (lines):
4128, 5123, 6569, 7569, 9193, 10373, 11999, 12997, 14441, 15436, 17690,
18867, 20314, 21313, 23389, 24570, 26645, 27644, 29540, 31256, 32973,
33973, 35869, 36961, 38677, 39852, 41743, 42293, 44279, 45461, 47178,
48172, 49618, 50616, 52241, 53419, 55047, 56046, 57513, 58770.


### Error

| Comparison | Abs. | Rel. |
|---|---|---|
| **Plugin: 5586 s vs reality 5620 s** | **−34 s** | **−0.6 %** |
| Slicer: 4604 s vs reality 5620 s | −1016 s | **−18.1 %** |
| Pure klipper_estimator: 1512 s vs reality 5620 s | −4108 s | −73.1 % |
| Plugin 5586 s vs slicer 4604 s | +982 s | +21.3 % |

### Conclusions

- **Same result:** the plugin is more accurate than the slicer. The plugin's
  deviation from reality is **−0.6 %** (−34 s), the slicer fell short by
  **−18.1 %** (−1016 s).
- 40 filament swaps add **4074 s** — ~73 % of the total print time. Without
  counting swaps the pure estimator gives only 1512 s and is off by **−73 %**:
  on "colour" files the swap contribution is decisive.
- The slicer estimate is again more optimistic than the real IFS mechanics
  (light→dark ≈ 76.2 s, dark→light ≈ 127.5 s per swap).

**Summary: estimate error with the plugin = −0.6 % (−34 s), with the slicer =
−18.1 % (−1016 s), with pure klipper_estimator = −73.1 %.**

### Note on the `estimated printing time` line in the file

On `post-process`, `klipper_estimator` **overwrites** the line
`; estimated printing time (normal mode) = ...` in the file. So on the printer
the processed file shows `1h 33m 6s` (the **plugin's** estimate), not the
slicer's `1h 16m 44s`. The original slicer estimate is taken from the local
copy of the file (or from the file name `1h17m`).


---

## Test 3 `TEST_PE_100_PETG_3h5m_20.gcode`

### File description

- Sliced in **Orca Slicer 2.5.3** (2026-12-12).
- Printer profile: **"AD5X 0.4 nozzle (Kiln)"**.
- Print profile: **"0.20mm Standard @Kiln AD5X 0.4"**.
- **Prime tower enabled**, flush volume **`prime_volume = 20` mm³**.
- **100 filament swaps** (`total filament change = 100`) — 50× light→dark +
  50× dark→light. Another stress test for colour swaps.
- Two tools: `filament used [mm] = 3112.22, 2008.87`,
  `[g] = 9.51, 6.14`.
- File: **3.81 MB (3 810 806 bytes), 132 880 lines**, PETG;PETG.

### The three numbers to compare

| Source | Time |
|---|---|
| Slicer estimate (from the file name) | **≈3h 5m (11 100 s)** |
| Plugin estimate (estimator + 100 swap markers) | **13 580 s (3h 46m 20s)** |
| Reality (`print_duration`) | **13 674 s (3h 47m 54s)** |
| Pure klipper_estimator (base, no swap markers) | ≈3 394 s (56m 34s) |

The plugin inserted 100 markers (`ESTIMATOR_ADD_TIME`):
50× `76.19` (light→dark) + 50× `127.52` (dark→light),
total insertions **10 185.5 s** — from the live PETG calibration
(`light_to_dark 76.19`, `dark_to_light 127.52`).

`ESTIMATOR_ADD_TIME` markers in the file (lines):
4788, 5765, 6741, 7718, 9314, 10470, 12067, 13043, 14459, 15432, 16585,
17740, 19340, 20318, 21735, 22799, 23952, 25107, 26171, 27145, 28563,
29540, 30698, 31858, 33455, 34428, 35846, 36915, 38605, 39760, 40735,
41710, 43570, 44725, 45885, 47040, 48460, 49439, 50858, 52014, 53707,
54778, 56196, 56732, 58779, 59942, 61542, 62518, 63939, 64918, 66610,
67766, 69278, 70257, 71675, 72833, 74527, 75598, 76579, 77559, 78978,
80134, 81830, 82901, 84321, 85298, 87339, 88498, 89566, 90544, 91967,
92948, 94641, 95273, 96875, 97853, 99276, 100258, 101421, 102586, 103749,
104732, 106156, 107136, 108834, 109999, 111073, 112058, 113928, 115004,
117238, 118313, 120182, 121167, 123309, 124474, 126343, 127328, 129378,
130567.

### Error

| Comparison | Abs. | Rel. |
|---|---|---|
| **Plugin: 13 580 s vs reality 13 674 s** | **−94 s** | **−0.7 %** |
| Slicer: 11 100 s vs reality 13 674 s | −2 574 s | **−18.8 %** |
| Pure klipper_estimator: 3 394 s vs reality 13 674 s | −10 280 s | −75.2 % |
| Plugin 13 580 s vs slicer 11 100 s | +2 480 s | +22.3 % |

### Conclusions

- **The result is stable across 100 swaps:** the plugin deviated from reality
  by **−0.7 %** (−94 s), the slicer fell short by **−18.8 %** (−2 574 s).
- 100 filament swaps add **10 185.5 s** — ~75 % of the total print time.
  Without counting swaps the pure estimator gives ≈3 394 s and is off by
  **−75 %**: this confirms the conclusion of test 2 — on "colour" files the
  swap contribution is decisive.
- The slicer estimate is again more optimistic than the real IFS mechanics
  (light→dark ≈ 76.2 s, dark→light ≈ 127.5 s per swap).

**Summary: estimate error with the plugin = −0.7 % (−94 s), with the slicer =
−18.8 % (−2 574 s), with pure klipper_estimator = −75.2 %.**


---

## Test 4 — `TEST_KE_PETG_17m14s.gcode` (single-colour print)

### File

- Sliced in **Orca Slicer 2.5.3** (2026-12-12).
- Printer profile: **"AD5X 0.4 nozzle (Kiln)"**.
- Print profile: **"0.20mm Standard @Kiln AD5X 0.4"**.

### Numbers

| Source | Time |
|---|---|
| File name (slicer) | 17m 14s |
| Slicer line in the file (before post-process) | 17m 19s |
| Plugin estimate (in the file after post-process) | **17m 19s** |
| Reality (full print, `completed`) | **1050.7 s = 17m 30.7s** |


### Conclusions

- **Single-colour file without swaps:** the plugin has nothing to add — the
  swap contribution is zero, the estimate matches the base
  `klipper_estimator` and is close to reality (17m 19s vs 17m 30.7s).

---

## Overall conclusion across all tests

### Summary

| Test | Swaps | Slicer | Plugin | Reality | Plugin err. |
|---|---|---|---|---|---|
| 1 `TEST_PE_PETG_20m42s` | 10 | 1 242 s | 1 469 s | 1 487 s | −1.2 % |
| 2 `TEST_PE_40_PETG_1h17m` | 40 | 4 604 s | 5 586 s | 5 620 s | −0.6 % |
| 3 `TEST_PE_100_PETG_3h5m_20` | 100 | 11 100 s | 13 580 s | 13 674 s | −0.7 % |
| 4 `TEST_KE_PETG_17m14s` | 0 | 1 034 s | 1 039 s | 1 051 s | −1.1 % |

### Prime-line correction

The prime line (≈10 s) lives in `PRINT_START` and is **not part of the file**,
so neither `klipper_estimator` nor the plugin **sees it**. The plugin's
estimate is therefore always shorter than reality by at least those ≈10 s.
With this correction:

| Test | Plugin + ≈10 s | Reality | Error |
|---|---|---|---|
| 1 | 1 479 s | 1 487 s | −0.5 % |
| 2 | 5 596 s | 5 620 s | −0.4 % |
| 3 | 13 590 s | 13 674 s | −0.6 % |
| 4 | 1 049 s | 1 051 s | −0.2 % |

### Key conclusions

- **The plugin is consistently an order of magnitude more accurate than the
  slicer.** Across all tests the plugin's deviation from reality stays within
  **−0.6…−1.2 %**, while the slicer falls short by **−16.5…−18.8 %** — and this
  does not change across 10/40/100 swaps.
- **The swap contribution is decisive, and it is accounted for correctly.** On
  "colour" files the pure movement time is only ~25 % of reality; the rest is
  IFS swaps. Without markers the pure `klipper_estimator` is off by
  **−70…−75 %**, while the plugin with markers is within ~1 %.
- **The single-colour file (test 4) is the control:** no swaps, zero marker
  contribution, the plugin adds nothing and does not break the base estimate
  (same ≈17m19s).
- **The prime-line correction** gives a fixed, not a growing, gap. With it the
  plugin's deviation narrows to **−0.2…−0.6 %** across the whole range — from a
  single-colour print to 100 filament swaps.

**Summary: with the prime-line correction the plugin estimates within
−0.2…−0.6 % of reality across the whole test range.**

---
