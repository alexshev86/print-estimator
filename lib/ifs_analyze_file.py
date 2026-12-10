#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs_analyze_file.py -- price a G-code's IFS swaps and inject markers.

The file-analysis side of the plugin. It scans a G-code for T<n> tool changes,
classifies every swap by the real flush_volume formula (from the installed
ifs.py) and prices it with the measured times of ifs_calibration.py. The
result is written back into the file as

    ; ESTIMATOR_ADD_TIME <seconds> KILN_OVERHEAD

markers (one after each swap's T<n> line), which klipper_estimator reads when
it recomputes M73. This module ONLY analyses files; the calibration itself
(measuring the times) lives in ifs_calibration.py, and the Fluidd windows and
orchestration live in print_estimator.py.

CLI (on the printer):
    python3 ifs_analyze_file.py analyze <file.gcode> [--inject]
"""
import argparse
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# Версия модуля: её читает обёртка (print_estimator.py) и пишет в маркер
# "; Processed by ifs_estimator <версия>" в конце файла после пересчёта.
__version__ = "0.2.0"

# The swap-time script stays ONLY for classification: scan_changes (find the
# T<n>), parse_file_colors (the file's colours), load_algorithm (the real
# flush_volume formula from ifs.py). The SECONDS come from the calibration,
# never from the simulation.
SWAP_SCRIPT_ENV = "KILN_IFS_SWAP"
SWAP_CANDIDATES = (
    os.path.join(HERE, "ifs-swap-time.py"),
    "/data/ad5x/printer_data/tools/klipper_estimator/ifs-swap-time.py",
)
DEFAULT_IFS_PY = os.environ.get("KILN_IFS_PY",
                                "/usr/lib/klipper/klippy/extras/ifs.py")
DEFAULT_PURGE_THRESHOLD = float(os.environ.get("KILN_PURGE_THRESHOLD", "400"))

TAG = "KILN_OVERHEAD"
MARKER_RE = re.compile(r"ESTIMATOR_ADD_TIME.*" + TAG)
FIL_TYPE_RE = re.compile(r"^\s*;\s*filament_type\s*=\s*(.+?)\s*$", re.I)

# Extra seconds added to the file's FIRST swap when injecting markers: the
# measured first swap runs longer (needs more tests, provisional value).
FIRST_SWAP_EXTRA = float(os.environ.get("KILN_FIRST_SWAP_EXTRA", "8.47"))

# The calibration module (ifs_calibration.py) provides the stored/measured
# times and the type normaliser. Loaded lazily, by file path: the wrapper is
# not an importable package.
_CALIB_PATH = os.environ.get("KILN_IFS_CALIBRATION",
                             os.path.join(HERE, "ifs_calibration.py"))
_CALIB = None


def _calibration_module():
    global _CALIB
    if _CALIB is None:
        if not os.path.isfile(_CALIB_PATH):
            raise RuntimeError("ifs_calibration.py не найден: %s" % _CALIB_PATH)
        spec = importlib.util.spec_from_file_location("ifs_calibration",
                                                      _CALIB_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CALIB = mod
    return _CALIB


def norm_type(t):
    """' PLA ' -> 'PLA' (from ifs_calibration.py)."""
    return _calibration_module().norm_type(t)


def get_times(ftype, path=None):
    """(times_dict, calibrated) for a filament type (from ifs_calibration.py)."""
    return _calibration_module().get_times(ftype, path)


def load_swap_module(path=None):
    """Load ifs-swap-time.py (hyphenated name -> importlib)."""
    cands = [path] if path else list(SWAP_CANDIDATES)
    for c in cands:
        if c and os.path.isfile(c):
            spec = importlib.util.spec_from_file_location("ifs_swap_time", c)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise RuntimeError("ifs-swap-time.py не найден (искал: %s)"
                       % ", ".join(str(c) for c in cands))


def parse_file_types(path, limit=200000):
    """Filament types per tool from '; filament_type = A;B' in the header."""
    types = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= limit:
                break
            m = FIL_TYPE_RE.match(line)
            if m:
                types = [t.strip() for t in m.group(1).split(";")]
    return types


def classify_rounds(mod, alg, c_old, c_new, threshold):
    """Purge rounds for a colour pair via the real flush_volume formula
    (Q1, method A). None colours -> 2 (conservative, the heavier swap)."""
    a = mod.parse_color(c_old) if c_old else None
    b = mod.parse_color(c_new) if c_new else None
    if a is None or b is None:
        return 2, None
    vol = alg["flush_volume"](a, b)
    return (2 if vol > threshold else 1), vol


def analyze_file(path, ifs_py=DEFAULT_IFS_PY, calib_path=None,
                 threshold=DEFAULT_PURGE_THRESHOLD, log=print):
    """Analyze a G-code: find T<n> swaps (the first T<n> is the starting
    filament, not a swap), classify each by flush_volume rounds and price it
    from the calibration for the file's filament type.

    Returns {type, types, distinct_types, n_filaments, calibrated, colors,
    changes, per_swap:[...], swaps, warn}.
      swaps==0 -> single-colour (klipper_estimator only, no markers).
      n_filaments -- number of distinct tools used in the body (1 when there
      is no swap). distinct_types -- the file's non-empty filament types,
      normalized and de-duplicated (the "variant B/C" test of the spec).
    """
    mod = load_swap_module()
    alg = mod.load_algorithm(ifs_py)
    colors, _src = mod.parse_file_colors(path)
    types = parse_file_types(path)
    ftype = norm_type(types[0]) if types else ""
    distinct = sorted({t for t in (norm_type(x) for x in types) if t})
    changes, _decl, _obj = mod.scan_changes(path)
    tools = set()
    for ch in changes:
        tools.add(ch[0])
        tools.add(ch[1])
    n_filaments = len(tools) if tools else 1
    times_map, calibrated = get_times(ftype, calib_path)
    per_swap = []
    for idx, ch in enumerate(changes):
        told, tnew = ch[0], ch[1]
        lineno = ch[-1]
        c_old = colors[told] if (told is not None and 0 <= told < len(colors)) \
            else None
        c_new = colors[tnew] if (tnew is not None and 0 <= tnew < len(colors)) \
            else None
        rounds, vol = classify_rounds(mod, alg, c_old, c_new, threshold)
        sec = times_map["dark_to_light"] if rounds == 2 \
            else times_map["light_to_dark"]
        if idx == 0:
            sec += FIRST_SWAP_EXTRA
        per_swap.append({"idx": idx + 1, "lineno": lineno, "rounds": rounds,
                         "vol": vol, "seconds": sec,
                         "from": c_old, "to": c_new})
    warn = None
    if changes and not calibrated:
        warn = ("калибровка для типа '%s' не выполнялась -- время по "
                "умолчанию" % (ftype or "?"))
    return {"type": ftype, "types": types, "distinct_types": distinct,
            "n_filaments": n_filaments, "calibrated": calibrated,
            "colors": colors, "swaps": len(changes), "per_swap": per_swap,
            "warn": warn}


def inject_markers(path, per_swap, log=print):
    """Insert '; ESTIMATOR_ADD_TIME <sec> KILN_OVERHEAD' after each swap's
    T<n> line. Old KILN_OVERHEAD markers are removed (idempotent), the file
    is written atomically. Returns the number of markers written."""
    points = {s["lineno"]: s["seconds"] for s in per_swap}
    tmp = "%s.calib.%d.tmp" % (path, os.getpid())
    written = 0
    with open(path, "r", encoding="utf-8", errors="replace") as r, \
            open(tmp, "w", encoding="utf-8", newline="") as w:
        for lineno, raw in enumerate(r, 1):
            if MARKER_RE.search(raw):
                continue
            w.write(raw if raw.endswith("\n") else raw + "\n")
            if lineno in points:
                w.write("; ESTIMATOR_ADD_TIME %.2f %s\n"
                        % (points[lineno], TAG))
                written += 1
    os.replace(tmp, path)
    return written


def cmd_analyze(path, ifs_py, do_inject, calib_path, log=print):
    """analyze + optional marker injection. Returns the analyze dict."""
    res = analyze_file(path, ifs_py=ifs_py, calib_path=calib_path, log=log)
    log("Тип филамента: %s%s" % (res["type"] or "не указан",
                                 "" if res["calibrated"]
                                 else " (НЕ откалиброван)"))
    if res["colors"]:
        log("Цвета из файла: %s" % ";".join(res["colors"]))
    if res["swaps"] == 0:
        log("Одноцветная печать: смен T<> нет, маркеры не нужны "
            "(только klipper_estimator).")
        return res
    for s in res["per_swap"]:
        log("  смена %d (строка %d): %s -> %s, раундов %d (vol=%s), %.2f с%s"
            % (s["idx"], s["lineno"], s["from"] or "?", s["to"] or "?",
               s["rounds"], ("%.0f" % s["vol"]) if s["vol"] is not None
               else "n/a", s["seconds"],
               " +первая" if s["idx"] == 1 else ""))
    if res["warn"]:
        log("ВНИМАНИЕ: " + res["warn"])
    if do_inject:
        n = inject_markers(path, res["per_swap"], log=log)
        log("Вставлено маркеров: %d (%s)" % (n, path))
    return res


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=("analyze",),
                   help="analyze = price a G-code's swaps")
    p.add_argument("gcode", nargs="?", help="G-code to analyze")
    p.add_argument("--ifs-py", default=DEFAULT_IFS_PY,
                   help="installed ifs.py (flush_volume formula)")
    p.add_argument("--inject", action="store_true",
                   help="write ESTIMATOR_ADD_TIME markers into the file")
    p.add_argument("--calibration", default=None,
                   help="calibration.json path (default: next to "
                        "ifs_calibration.py)")
    a = p.parse_args(argv)

    if not a.gcode or not os.path.isfile(a.gcode):
        print("ОШИБКА: файл не найден: %s" % a.gcode, file=sys.stderr)
        return 2
    try:
        cmd_analyze(a.gcode, a.ifs_py, a.inject, a.calibration)
    except Exception as e:  # noqa: BLE001
        print("ОШИБКА анализа: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
