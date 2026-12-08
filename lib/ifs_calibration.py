#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs_calibration.py -- measured IFS swap times, per filament type.

Replaces the simulated swap time with values measured on the printer
(PLAN-calibration.md). This module is the calibration side; the file analysis
side only classifies swaps by flush_volume rounds.

Stage 1.1: the prerequisites check. A calibration run needs at least TWO
slots loaded with the SAME filament type (colour does not matter: the slot
colours are overridden to white/black during the run and restored after).

Data source is Moonraker's ifs_materials object (IfsMaterials.get_status ->
IFS.materials_status in ifs.py): per-slot type/color/temp. The ifs object
additionally reports `inserted` (a strand physically in the lane); when it is
available, a lane without a strand does not count as loaded.

CLI (on the printer):
    python3 ifs_calibration.py check [--url http://localhost:7125]
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request

__version__ = "0.1"

DEFAULT_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
HTTP_TIMEOUT = 5.0
CHANNELS = (1, 2, 3, 4)

# Slot colours forced during a calibration run (restored afterwards).
WHITE = "#FFFFFF"
BLACK = "#000000"

# --- File analysis (stage 1.4) ---------------------------------------------
# The swap-time script stays ONLY for classification: scan_changes (find the
# T<n>), parse_file_colors (the file's colours), load_algorithm (the real
# flush_volume formula from ifs.py). The SECONDS come from the calibration,
# never from the simulation.
HERE = os.path.dirname(os.path.abspath(__file__))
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

# Where the calibration G-code is written (the Moonraker gcodes directory).
GCODES_DIR = os.environ.get("KILN_GCODES", "/data/ad5x/printer_data/gcodes")

CAL_BEGIN_RE = re.compile(r"CAL_BEGIN_(\d+)")
CAL_END_RE = re.compile(r"CAL_END_(\d+)")
CAL_DONE = "CAL_DONE"
END_STATES = ("complete", "cancelled", "error", "standby")

# --- Storage (stage 1.3) ---------------------------------------------------
# Measured times live here, per filament type; the analysis side reads them.
CALIBRATION_FILE = os.environ.get(
    "KILN_CALIBRATION",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "calibration.json"))

# Fallback times (seconds) when a type was never calibrated. From the user's
# measured swap_time_accuracy run (to be replaced by a calibration, Q2):
# white->black 75.58 s, black->white 126.28 s, no-purge 25 s (TBD by tests).
DEFAULT_TIMES = {
    "light_to_dark": float(os.environ.get("KILN_DEF_L2D", "75.58")),
    "dark_to_light": float(os.environ.get("KILN_DEF_D2L", "126.28")),
    "no_purge": float(os.environ.get("KILN_DEF_NOPURGE", "25")),
}
TIME_KEYS = ("light_to_dark", "dark_to_light", "no_purge")

# Extra seconds added to the file's FIRST swap when injecting markers: the
# measured first swap runs longer (needs more tests, provisional value).
FIRST_SWAP_EXTRA = float(os.environ.get("KILN_FIRST_SWAP_EXTRA", "8.47"))


def load_calibration(path=None):
    """The stored calibrations: {"version":1, "types": {TYPE: {...}}}.
    Missing/corrupt file -> an empty store (never raises)."""
    path = path or CALIBRATION_FILE
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("types"), dict):
            return data
    except (IOError, ValueError):
        pass
    return {"version": 1, "types": {}}


def save_calibration(data, path=None):
    """Atomic write (tmp + os.replace), so a crash cannot truncate the store."""
    path = path or CALIBRATION_FILE
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def record_result(res, path=None):
    """Store one run_calibration() result under its filament type."""
    data = load_calibration(path)
    ftype = norm_type(res.get("type"))
    entry = {k: float(res[k]) for k in TIME_KEYS}
    entry.update({"temp": res.get("temp"), "channels": res.get("channels"),
                  "ts": res.get("ts"), "source": "calibrated"})
    data["types"][ftype] = entry
    save_calibration(data, path)
    return entry


def get_times(ftype, path=None):
    """(times_dict, calibrated) for a filament type.

    calibrated=True  -> measured values from the store;
    calibrated=False -> DEFAULT_TIMES (the caller must warn the user, Q2).
    """
    ftype = norm_type(ftype)
    entry = load_calibration(path)["types"].get(ftype)
    if entry and all(entry.get(k) for k in TIME_KEYS):
        return {k: float(entry[k]) for k in TIME_KEYS}, True
    return dict(DEFAULT_TIMES), False


def mr_get(url, path):
    req = urllib.request.Request(url.rstrip("/") + path)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def get_materials(url):
    """printer.ifs_materials: {available, slots, loaded, temperatures}."""
    data = mr_get(url, "/printer/objects/query?ifs_materials")
    return (data.get("result", {}).get("status", {})
            .get("ifs_materials", {}) or {})


def get_ifs(url):
    """printer.ifs: used here only for `inserted` (a strand in the lane)."""
    data = mr_get(url, "/printer/objects/query?ifs")
    return data.get("result", {}).get("status", {}).get("ifs", {}) or {}


def norm_type(t):
    """' PLA ' -> 'PLA'; empty/None -> ''. Types match case-insensitively."""
    return (t or "").strip().upper()


def loaded_types(slots):
    """{chan: TYPE} for slots that name a filament type. The ifs `inserted`
    flag is NOT used: it does not reliably match a physically inserted strand
    (observed on the printer), so filtering by it rejects loaded slots. The
    material type is the only dependable per-slot fact here."""
    out = {}
    for c in CHANNELS:
        m = slots.get(str(c)) or {}
        t = norm_type(m.get("type"))
        if t:
            out[c] = t
    return out


def present_channels(ifs_status):
    """Channels with a physically present strand, from ifs.loaded_channels
    (the MCU silk_state mask). Verified on the printer: loaded_channels=[2,4]
    matched the real loadout while `inserted` was all-False. None if unknown.
    """
    lc = (ifs_status or {}).get("loaded_channels")
    if lc is None:
        return None
    return set(int(c) for c in lc)


def find_pair(slots, present=None):
    """(TYPE, chan_a, chan_b) of the first two slots with the same filament
    type, or (None, None, None). When `present` (a set of channels with a
    physical strand) is given, only those channels are considered."""
    seen = {}
    types = loaded_types(slots)
    for c in CHANNELS:
        if present is not None and c not in present:
            continue
        t = types.get(c)
        if not t:
            continue
        if t in seen:
            return t, seen[t], c
        seen[t] = c
    return None, None, None


def describe(slots, present=None):
    """Human-readable loadout with the physical state, e.g.
    'slot 1: пусто, slot 2: тип не задан, slot 3: PLA (нет филамента)'."""
    types = loaded_types(slots)
    parts = []
    for c in CHANNELS:
        t = types.get(c)
        if present is not None and c not in present:
            parts.append("slot %d: %s" % (c, (t + " (нет филамента)") if t
                                          else "пусто"))
        else:
            parts.append("slot %d: %s" % (c, t or "тип не задан"))
    return ", ".join(parts)


def check_prerequisites(materials, ifs_status=None):
    """Validate the calibration prerequisites.

    Returns a dict:
      ok       -- True when a same-type pair exists;
      type     -- the filament type to calibrate (when ok);
      channels -- [chan_a, chan_b]: chan_a becomes WHITE, chan_b BLACK;
      temp     -- nozzle temperature for the type (from the slot, else None);
      message  -- user-facing summary (Russian, as the rest of the UI).
    """
    slots = (materials or {}).get("slots") or {}
    present = present_channels(ifs_status)
    ftype, ca, cb = find_pair(slots, present)
    if ftype is None:
        msg = ("Для калибровки нужно минимум 2 филамента ОДНОГО типа "
               "(физически вставленных). Сейчас: " + describe(slots, present))
        types = loaded_types(slots)
        untyped = [c for c in sorted(present or ()) if c not in types]
        if untyped:
            msg += (". Во вставленных слотах %s тип не указан -- задайте "
                    "материал" % ",".join(str(c) for c in untyped))
        return {
            "ok": False, "type": None, "channels": None, "temp": None,
            "message": msg,
        }
    m = slots.get(str(ca)) or {}
    return {
        "ok": True, "type": ftype, "channels": [ca, cb], "temp": m.get("temp"),
        "message": ("Калибровка типа %s по слотам %d и %d (температура %s)."
                    % (ftype, ca, cb, m.get("temp") or "?")),
    }


def post_script(url, script):
    """Run a G-code script through Moonraker."""
    body = json.dumps({"script": script}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/printer/gcode/script",
                                 data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        resp.read()


def get_print_state(url):
    data = mr_get(url, "/printer/objects/query?print_stats")
    return (data.get("result", {}).get("status", {})
            .get("print_stats", {}) or {}).get("state")


def bed_center(url):
    """Bed centre from the live config (stepper_x/y position_max)."""
    data = mr_get(url, "/printer/objects/query?configfile")
    settings = (data.get("result", {}).get("status", {})
                .get("configfile", {}).get("settings", {}) or {})
    try:
        mx = float(settings["stepper_x"]["position_max"])
        my = float(settings["stepper_y"]["position_max"])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("не удалось прочитать размеры стола "
                           "(stepper_x/stepper_y position_max)")
    return mx / 2.0, my / 2.0


def measure_swap(url, chan, purge=None, timeout=900.0, poll=0.25):
    """Run IFS_SWAP to `chan` and measure the operation time.

    The clock starts when printer.ifs.operation becomes swap/load and stops
    when it clears (operation done, not busy). purge=0 -> the no-purge swap.
    Raises RuntimeError on an IFS error or a timeout.
    """
    cmd = "IFS_SWAP CHANNEL=%d" % chan
    if purge is not None:
        cmd += " PURGE=%d" % purge
    post_script(url, cmd)
    t0 = time.time()
    begin = None
    while time.time() - t0 < 60.0:
        st = get_ifs(url)
        if st.get("error"):
            raise RuntimeError("IFS: %s" % st["error"])
        if (st.get("operation") or "") in ("swap", "load"):
            begin = time.time()
            break
        time.sleep(poll)
    if begin is None:
        raise RuntimeError("смена на канал %d не началась (60 с)" % chan)
    while time.time() - begin < timeout:
        st = get_ifs(url)
        if st.get("error"):
            raise RuntimeError("IFS: %s" % st["error"])
        if not (st.get("operation") or "") and not st.get("busy"):
            return time.time() - begin
        time.sleep(poll)
    raise RuntimeError("смена на канал %d не завершилась за %d с"
                       % (chan, timeout))


def build_gcode(ftype, ca, cb, temp, cx, cy, preload=False):
    """The calibration print: three measured swaps, each wrapped in M118
    CAL_BEGIN_i/CAL_END_i, the head centred before and after every swap.

    Runs AS A PRINT (print_stats.state=printing), so ifs.py behaves exactly
    as in a real print: first_swap_pending, _at_print_ok, allow_pre_cut.

    preload=True inserts an UNMARKED `IFS_SWAP CHANNEL=ca FORCE=1` first:
    the print's first load (as PRINT_START does), filling the nozzle with
    WHITE when neither slot is in the extruder. Without markers it is never
    counted as a measured swap.

    PURGE=1 forces the purge for swaps 1/2 regardless of the nopoop mode;
    PURGE=0 gives the no-purge swap 3. No PRINT_START (a slicer macro).
    """
    lines = ["; ifs_calibration %s: white=%d black=%d" % (ftype, ca, cb),
             "M109 S%g" % temp, "G28", "G90"]

    def centre():
        lines.append("G0 X%.1f Y%.1f F6000" % (cx, cy))
        lines.append("M400")

    if preload:
        centre()
        lines.append("IFS_SWAP CHANNEL=%d FORCE=1" % ca)
    for i, (chan, purge) in enumerate(((cb, 1), (ca, 1), (cb, 0)), 1):
        centre()
        lines.append("M118 CAL_BEGIN_%d" % i)
        lines.append("IFS_SWAP CHANNEL=%d PURGE=%d" % (chan, purge))
        lines.append("M118 CAL_END_%d" % i)
    centre()
    lines.append("M118 " + CAL_DONE)
    return "\n".join(lines) + "\n"


def print_start(url, filename):
    """Start printing a file from the gcodes directory."""
    body = json.dumps({"filename": filename}).encode("utf-8")
    req = urllib.request.Request(url.rstrip("/") + "/printer/print/start",
                                 data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        resp.read()


def collect_times(url, log=print, timeout=1800.0, poll=1.0):
    """Watch /server/gcode_store during the calibration print; return
    {swap_index: seconds} from the CAL_BEGIN/CAL_END markers (Klipper time).
    Stops at CAL_DONE or a print end state."""
    begin, end = {}, {}
    mark = 0.0
    try:
        entries = mr_get(url, "/server/gcode_store?count=5000") \
            .get("result", {}).get("gcode_store", [])
        mark = max([0.0] + [float(e.get("time", 0) or 0) for e in entries])
    except Exception:  # noqa: BLE001
        pass
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            entries = mr_get(url, "/server/gcode_store?count=5000") \
                .get("result", {}).get("gcode_store", [])
        except Exception as e:  # noqa: BLE001
            log("не удалось прочитать gcode_store: %s" % e)
            entries = []
        done = False
        for e in entries:
            if e.get("type") == "command":
                continue
            t = float(e.get("time", 0) or 0)
            if t <= mark:
                continue
            mark = t
            msg = str(e.get("message", ""))
            mb = CAL_BEGIN_RE.search(msg)
            if mb:
                begin[int(mb.group(1))] = t
                continue
            me = CAL_END_RE.search(msg)
            if me:
                i = int(me.group(1))
                end[i] = t
                if i in begin:
                    log("  смена %d: %.1f с" % (i, end[i] - begin[i]))
                continue
            if CAL_DONE in msg:
                done = True
        state = get_print_state(url)
        if done or state in END_STATES:
            break
        time.sleep(poll)
    return {i: end[i] - begin[i] for i in begin
            if i in end and end[i] > begin[i]}


def run_calibration(url, log=print):
    """The calibration sequence (PLAN-calibration.md, stage 1.2).

    1. Refuse while printing; check the same-type pair (stage 1.1).
    2. Save the slot colours, force chan_a=white, chan_b=black (restored in
       `finally`, also on error).
    3. Write the calibration G-code and run it AS A PRINT, so ifs.py sees
       print_stats.state=printing and behaves as in a real print. If WHITE
       is not in the extruder, an unmarked first load (FORCE=1) goes first.
    4. Measure white->black (1 round), black->white (2 rounds), no-purge
       from the M118 markers.

    Returns {type, channels, temp, light_to_dark, dark_to_light, no_purge, ts}.
    """
    if get_print_state(url) == "printing":
        raise RuntimeError("идёт печать -- калибровка невозможна")
    materials = get_materials(url)
    ifs_status = get_ifs(url)
    pre = check_prerequisites(materials, ifs_status)
    if not pre["ok"]:
        raise RuntimeError(pre["message"])
    ftype, (ca, cb) = pre["type"], pre["channels"]
    temp = pre["temp"]
    if temp is None:
        temp = (materials.get("temperatures") or {}).get(ftype)
    if temp is None:
        raise RuntimeError("не задана температура для типа %s" % ftype)
    cx, cy = bed_center(url)
    slots = materials.get("slots") or {}
    saved = {c: (slots.get(str(c)) or {}).get("color") for c in (ca, cb)}
    cur = ifs_status.get("channel") or 0
    preload = cur != ca
    log("Калибровка %s: слот %d=белый, слот %d=чёрный; сопло %sC, центр (%.0f,%.0f)"
        % (ftype, ca, cb, temp, cx, cy))
    if preload:
        log("Сначала заправка белого в экструдер (слот %d, не измеряется)." % ca)
    times = {}
    try:
        post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s" % (ca, WHITE))
        post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s" % (cb, BLACK))
        fname = "ifs_calibration_%s.gcode" % ftype
        path = os.path.join(GCODES_DIR, fname)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(build_gcode(ftype, ca, cb, temp, cx, cy, preload))
        log("Запускаю калибровочную печать (%s)..." % fname)
        print_start(url, fname)
        times = collect_times(url, log=log)
    finally:
        for c, col in saved.items():
            if col:
                try:
                    post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s"
                                % (c, col))
                except Exception as e:  # noqa: BLE001
                    log("не удалось восстановить цвет слота %d: %s" % (c, e))
        log("Цвета слотов восстановлены.")
    missing = [i for i in (1, 2, 3) if i not in times]
    if missing:
        raise RuntimeError("не удалось измерить смены %s: печать прервана "
                           "или метки не пришли" % missing)
    return {"type": ftype, "channels": [ca, cb], "temp": temp,
            "light_to_dark": times[1], "dark_to_light": times[2],
            "no_purge": times[3], "ts": time.time()}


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

    Returns {type, calibrated, colors, changes, per_swap:[...], swaps, warn}.
    swaps==0 -> single-colour (klipper_estimator only, no markers).
    """
    mod = load_swap_module()
    alg = mod.load_algorithm(ifs_py)
    colors, _src = mod.parse_file_colors(path)
    types = parse_file_types(path)
    ftype = norm_type(types[0]) if types else ""
    changes, _decl, _obj = mod.scan_changes(path)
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
    return {"type": ftype, "calibrated": calibrated, "colors": colors,
            "swaps": len(changes), "per_swap": per_swap, "warn": warn}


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
    p.add_argument("command", choices=("check", "calibrate", "analyze"),
                   help="check = prerequisites; calibrate = measured times; "
                        "analyze = price a G-code's swaps")
    p.add_argument("gcode", nargs="?", help="G-code to analyze")
    p.add_argument("--url", default=DEFAULT_URL, help="Moonraker URL")
    p.add_argument("--ifs-py", default=DEFAULT_IFS_PY,
                   help="installed ifs.py (flush_volume formula)")
    p.add_argument("--inject", action="store_true",
                   help="write ESTIMATOR_ADD_TIME markers into the file")
    p.add_argument("--calibration", default=None,
                   help="calibration.json path (default: next to this file)")
    a = p.parse_args(argv)

    if a.command == "analyze":
        if not a.gcode or not os.path.isfile(a.gcode):
            print("ОШИБКА: файл не найден: %s" % a.gcode, file=sys.stderr)
            return 2
        try:
            cmd_analyze(a.gcode, a.ifs_py, a.inject, a.calibration)
        except Exception as e:  # noqa: BLE001
            print("ОШИБКА анализа: %s" % e, file=sys.stderr)
            return 2
        return 0

    if a.command == "calibrate":
        try:
            res = run_calibration(a.url)
        except Exception as e:  # noqa: BLE001
            print("ОШИБКА калибровки: %s" % e, file=sys.stderr)
            return 2
        record_result(res)
        print(json.dumps(res, ensure_ascii=False))
        print("Сохранено в %s" % CALIBRATION_FILE)
        return 0

    try:
        materials = get_materials(a.url)
        ifs_status = get_ifs(a.url)
    except Exception as e:  # noqa: BLE001
        print("ОШИБКА: Moonraker недоступен (%s): %s" % (a.url, e),
              file=sys.stderr)
        return 2
    res = check_prerequisites(materials, ifs_status)
    print(res["message"])
    if not res["ok"]:
        return 1
    print(json.dumps({k: res[k] for k in ("type", "channels", "temp")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
