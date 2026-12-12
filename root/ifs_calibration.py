#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs_calibration.py -- measured IFS swap times, per filament type.

Replaces the simulated swap time with values measured on the printer
(PLAN-calibration.md). This module measures and stores the times; the file
analysis lives in analyze_file.py, the orchestration in print_estimator.py.

Stage 1.1: the prerequisites check. A calibration run needs at least TWO
slots loaded with the SAME filament type (colour does not matter: the slot
colours are overridden to white/black during the run and restored after).

Data source is Moonraker's ifs_materials object (IfsMaterials.get_status ->
IFS.materials_status in ifs.py): per-slot type/color/temp. The ifs object
additionally reports `inserted` (a strand physically in the lane); when it is
available, a lane without a strand does not count as loaded.

Calibration as a real print. The test print runs through the T0/T1 macros so
that Klipper and the IFS behave exactly as in a real print (the tool map is
used). Before the print the tool map is snapshotted and the two chosen slots
are mapped to T0/T1; the colours are forced to white/black. Everything is
restored in a `finally` -- also when the user cancels the print or an error
happens -- so a cancelled calibration never leaves the printer remapped.

Preparation: if the extruder already holds our WHITE slot, it is left in
place; otherwise the loaded slot is pulled out and WHITE is loaded (one
IFS_SWAP FORCE=1), so the print always starts from WHITE. Not measured.

Route (three measured swaps): 1) white->black purged, 2) black->white purged,
3) white->black NO purge (back to black: swap 2 left WHITE loaded, so the
no-purge swap must target the OTHER slot -- a swap to the already loaded one
is a no-op, "channel already loaded"). light_to_dark = swap 1,
dark_to_light = swap 2, no_purge = swap 3.

The interactive flow (Fluidd windows) lives in calibrate_command(): a
"calibration impossible" window when fewer than two filaments of the type are
loaded, then a confirmation window with [Continue/Cancel], then the run.

CLI (on the printer):
    python3 ifs_calibration.py check [--type PLA]
    python3 ifs_calibration.py calibrate --type PLA [--yes]
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

__version__ = "0.5"

DEFAULT_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
HTTP_TIMEOUT = 5.0
CHANNELS = (1, 2, 3, 4)

# Slot colours forced during a calibration run (restored afterwards).
WHITE = "#FFFFFF"
BLACK = "#000000"

# Where the calibration G-code is written (the Moonraker gcodes directory).
GCODES_DIR = os.environ.get("KILN_GCODES", "/data/ad5x/printer_data/gcodes")

CAL_BEGIN_RE = re.compile(r"CAL_BEGIN_(\d+)")
CAL_END_RE = re.compile(r"CAL_END_(\d+)")
CAL_DONE = "CAL_DONE"
END_STATES = ("complete", "cancelled", "error", "standby")

# --- Fluidd windows --------------------------------------------------------
# The same action:prompt_* contract the wrapper uses (print_estimator.py).
PROMPT_TITLE = "print-estimator"
# Tokens a window button sends back as `RESPOND MSG=<TOKEN>`; the module finds
# them in /server/gcode_store.
CONTINUE_TOKEN = "PRINT_ESTIMATOR_CAL_CONTINUE"
CANCEL_TOKEN = "PRINT_ESTIMATOR_CAL_CANCEL"
# How long to wait for a button before giving up (a window closed counts too).
CHOICE_TIMEOUT = float(os.environ.get("KILN_CAL_CHOICE_TIMEOUT", "120"))
# How often to poll gcode_store for a button press.
POLL_INTERVAL = float(os.environ.get("KILN_CAL_POLL", "1.0"))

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


def log(msg):
    """Diagnostics to stderr (stdout stays clean for the JSON result)."""
    sys.stderr.write("kiln-ifs-calibration: %s\n" % msg)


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
    """printer.ifs: channel, loaded_channels, tool_map, operation, busy."""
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


def find_pair(slots, present=None, want=None):
    """(TYPE, chan_a, chan_b) of the first two slots with the same filament
    type, or (None, None, None). When `present` (a set of channels with a
    physical strand) is given, only those channels are considered. When `want`
    is given, only that filament type is considered."""
    want = norm_type(want)
    seen = {}
    types = loaded_types(slots)
    for c in CHANNELS:
        if present is not None and c not in present:
            continue
        t = types.get(c)
        if not t:
            continue
        if want and t != want:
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


def check_prerequisites(materials, ifs_status=None, want=None):
    """Validate the calibration prerequisites.

    `want` -- optional filament type the user asked for (the macro argument).

    Returns a dict:
      ok       -- True when a same-type pair exists;
      type     -- the filament type to calibrate (when ok);
      channels -- [chan_a, chan_b]: chan_a becomes WHITE (T0), chan_b BLACK (T1);
      temp     -- nozzle temperature for the type (from the slot, else None);
      message  -- user-facing summary (Russian, as the rest of the UI).
    """
    want = norm_type(want)
    slots = (materials or {}).get("slots") or {}
    present = present_channels(ifs_status)
    ftype, ca, cb = find_pair(slots, present, want=want)
    if ftype is None:
        if want:
            msg = ("Калибровка невозможна! Убедитесь что в принтер загружено "
                   "минимум 2 филамента %s. Сейчас: %s"
                   % (want, describe(slots, present)))
        else:
            msg = ("Для калибровки нужно минимум 2 филамента ОДНОГО типа "
                   "(физически вставленных). Сейчас: "
                   + describe(slots, present))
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


def color_arg(col):
    """A colour value for IFS_SET_COLOR: bare RRGGBB.

    Klipper's G-code parser drops an unquoted '#' (it starts a comment), so
    `IFS_SET_COLOR CHANNEL=n COLOR=#FFFFFF` arrives as an empty value and
    silently CLEARS the slot colour (format_color('') -> None). A cleared
    colour makes ifs.py report `flush volume None` and force two purge rounds
    for every swap, which is what broke the measured times. Bare hex parses
    fine (parse_color accepts RRGGBB).
    """
    return str(col or "").lstrip("#")


def get_print_state(url):
    data = mr_get(url, "/printer/objects/query?print_stats")
    return (data.get("result", {}).get("status", {})
            .get("print_stats", {}) or {}).get("state")


def get_tool_map(url):
    """printer.ifs.tool_map as {tool_index: channel} with int keys/values."""
    st = get_ifs(url)
    tm = st.get("tool_map")
    if not isinstance(tm, dict):
        return {}
    out = {}
    for k, v in tm.items():
        try:
            out[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def set_tool_map(url, mapping):
    """Apply a {tool: channel} map via IFS_MAP_TOOL TOOL=n SLOT=m (one command
    per tool, ascending). IFS_MAP_TOOL validates that the slot has filament."""
    for tool in sorted(mapping):
        post_script(url, "IFS_MAP_TOOL TOOL=%d SLOT=%d"
                    % (tool, mapping[tool]))


def slot_color(url, chan):
    """The live colour of a slot from ifs_materials ('#RRGGBB' or None)."""
    slots = get_materials(url).get("slots") or {}
    return (slots.get(str(chan)) or {}).get("color")


def restore_slot_colors(url, saved_colors, log=print):
    """Re-issue IFS_SET_COLOR for every saved slot colour and VERIFY it by
    reading ifs_materials back, retrying once on a mismatch.

    The calibration overwrites BOTH slots it uses (the pair is forced to
    white/black), so the user's colours of both slots must be put back. A
    fire-and-forget IFS_SET_COLOR can be lost (observed: the black slot
    stayed black after a run), so every write is read back; a slot that
    still does not match after the retry is reported. Returns the list of
    slots that could not be restored ([] on success).
    """
    failed = []
    for c in sorted(saved_colors):
        col = saved_colors[c]
        if not col:
            continue
        want = str(col)
        ok = False
        for attempt in (1, 2):
            try:
                post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s"
                            % (c, color_arg(col)))
                got = slot_color(url, c)
                if got == want:
                    ok = True
                    break
                log("цвет слота %d не восстановился (попытка %d): "
                    "ждали %s, получили %s" % (c, attempt, want, got))
            except Exception as e:  # noqa: BLE001
                log("не удалось восстановить цвет слота %d: %s" % (c, e))
        if not ok:
            failed.append(c)
    return failed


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


def build_gcode(ftype, ca, cb, temp, cx, cy, tool_a=0, tool_b=1, preload=False):
    """The calibration print: THREE measured swaps, each wrapped in M118
    CAL_BEGIN_i/CAL_END_i, the head centred before and after every swap.

    Runs AS A PRINT (print_stats.state=printing), so ifs.py behaves exactly
    as in a real print: first_swap_pending, _at_print_ok, allow_pre_cut.

    The route:
      1. white->black, purged (T<tool_b>)
      2. black->white, purged (T<tool_a>)
      3. white->black, NO purge (direct IFS_SWAP CHANNEL=cb PURGE=0)

    Swaps 1-2 go through the T<> macros -- as in a real print -- so the tool
    map is used and the purge follows the print logic (no PURGE= argument:
    T<> carries none). The mapping is set by the caller (set_tool_map):
    tool_a -> ca (white), tool_b -> cb (black). Swap 3 is a direct no-purge
    IFS_SWAP to cb: swap 2 left WHITE (ca) loaded, so the no-purge swap must
    change to the OTHER slot -- a swap to the already loaded one is a no-op
    ("IFS: channel N already loaded", ifs.py) and would measure ~0 s.

    light_to_dark is swap 1 (the print's first swap, measured as-is: no
    first-swap extra is added in the calculation).

    preload=True inserts an UNMARKED `IFS_SWAP CHANNEL=ca FORCE=1` first:
    the print's first load (as PRINT_START does), filling the nozzle with
    WHITE. The caller passes preload=True only when WHITE is NOT already in
    the extruder (see run_calibration). Without markers it is never counted
    as a measured swap.

    No PRINT_START (a slicer macro). The G-code ends with M104 S0 so the
    nozzle does not stay hot after the calibration print (a real print's end
    gcode turns it off; this G-code is hand-built). The bed is never heated.
    """
    lines = ["; ifs_calibration %s: white=%d black=%d" % (ftype, ca, cb),
             "M109 S%g" % temp, "G28", "G90"]

    def centre():
        lines.append("G0 X%.1f Y%.1f F6000" % (cx, cy))
        lines.append("M400")

    if preload:
        centre()
        lines.append("IFS_SWAP CHANNEL=%d FORCE=1" % ca)
    for i, cmd in enumerate(("T%d" % tool_b, "T%d" % tool_a,
                             "IFS_SWAP CHANNEL=%d PURGE=0" % cb), 1):
        centre()
        lines.append("M118 CAL_BEGIN_%d" % i)
        lines.append(cmd)
        lines.append("M118 CAL_END_%d" % i)
    centre()
    lines.append("M118 " + CAL_DONE)
    # The print is over: the nozzle must not stay hot. The bed was never
    # heated (no M140), so only the extruder heater is turned off.
    lines.append("M104 S0")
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
    Stops at CAL_DONE or a print end state (a cancelled print ends here too).
    """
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


def run_calibration(url, ftype=None, log=print):
    """The calibration sequence (PLAN-calibration.md, stage 1.2).

    1. Refuse while printing; check the same-type pair (stage 1.1), filtered
       by `ftype` when given.
    2. Snapshot the tool map and the colours of BOTH chosen slots; map the two
       chosen slots to T0/T1 (so the T<> macros drive the swap, as in a real
       print) and force chan_a=white, chan_b=black. In `finally` -- also when
       the print is cancelled or an error happens -- the tool map and both
       slot colours are restored; each colour is read back and retried once
       (restore_slot_colors), and an unrestored slot is reported.
    3. Preparation: if the extruder already holds our WHITE slot (ca), leave
       it; otherwise replace the loaded slot with WHITE (one IFS_SWAP FORCE=1
       -- it cuts + unloads the current slot + loads ca). Not measured.
    4. Write the calibration G-code and run it AS A PRINT, so ifs.py sees
       print_stats.state=printing and behaves as in a real print.
    5. Measure three swaps from the M118 markers:
          1 white->black (purged), 2 black->white (purged),
          3 white->black (no purge).
       light_to_dark = swap 1; dark_to_light = swap 2; no_purge = swap 3.

    Returns {type, channels, temp, light_to_dark, dark_to_light, no_purge, ts}.
    """
    if get_print_state(url) == "printing":
        raise RuntimeError("идёт печать -- калибровка невозможна")
    materials = get_materials(url)
    ifs_status = get_ifs(url)
    pre = check_prerequisites(materials, ifs_status, want=ftype)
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
    saved_colors = {c: (slots.get(str(c)) or {}).get("color")
                    for c in (ca, cb)}
    saved_map = get_tool_map(url)
    cur = ifs_status.get("channel") or 0
    # Preparation: if the extruder already holds our WHITE slot (ca), leave
    # it; otherwise replace whatever is loaded with WHITE. IFS_SWAP ... FORCE
    # does the cut + unload of the current slot + load of ca in one step, so
    # a different loaded slot is pulled out automatically. Not measured.
    preload = cur != ca
    log("Калибровка %s: слот %d=белый (T0), слот %d=чёрный (T1); "
        "сопло %sC, центр (%.0f,%.0f)"
        % (ftype, ca, cb, temp, cx, cy))
    log("Исходные цвета слотов: %s"
        % ", ".join("%d=%s" % (c, saved_colors.get(c) or "(нет)")
                    for c in (ca, cb)))
    if preload:
        log("В экструдере слот %d -- заменяю на белый (слот %d), "
            "не измеряется." % (cur or 0, ca))
    times = {}
    try:
        post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s"
                    % (ca, color_arg(WHITE)))
        post_script(url, "IFS_SET_COLOR CHANNEL=%d COLOR=%s"
                    % (cb, color_arg(BLACK)))
        set_tool_map(url, {0: ca, 1: cb})
        fname = "ifs_calibration_%s.gcode" % ftype
        path = os.path.join(GCODES_DIR, fname)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(build_gcode(ftype, ca, cb, temp, cx, cy,
                                 tool_a=0, tool_b=1, preload=preload))
        log("Запускаю калибровочную печать (%s)..." % fname)
        print_start(url, fname)
        times = collect_times(url, log=log)
    finally:
        # The print is over (or cancelled). Restore the tool map first, then
        # the slot colours -- a cancelled calibration must not leave the
        # printer remapped. Both colours are read back and retried once.
        if saved_map:
            try:
                set_tool_map(url, saved_map)
            except Exception as e:  # noqa: BLE001
                log("не удалось восстановить tool_map: %s" % e)
        failed = restore_slot_colors(url, saved_colors, log=log)
        if failed:
            log("ВНИМАНИЕ: цвета слотов %s не восстановились -- "
                "задайте их вручную." % failed)
        else:
            log("tool_map и цвета слотов восстановлены.")
    missing = [i for i in (1, 2, 3) if i not in times]
    if missing:
        raise RuntimeError("не удалось измерить смены %s: печать прервана "
                           "или метки не пришли" % missing)
    # light_to_dark = swap 1 (the print's first swap, measured as-is: no
    # first-swap extra is added in the calculation).
    return {"type": ftype, "channels": [ca, cb], "temp": temp,
            "light_to_dark": times[1], "dark_to_light": times[2],
            "no_purge": times[3], "ts": time.time()}


# --- Fluidd dialogs --------------------------------------------------------

def _clean(text):
    """One line without quotes/newlines: it goes inside MSG=\"...\"."""
    return text.replace('"', "'").replace("\r", " ").replace("\n", " ")


def prompt_show(url, text, buttons=()):
    """Show/refresh the action:prompt window in Fluidd. buttons -- a list of
    (label, command, colour); a button sends `RESPOND MSG=<TOKEN>`. A failure
    of the indicator must not break the run, so everything is in try."""
    parts = ['RESPOND TYPE=command MSG="action:prompt_begin %s"' % PROMPT_TITLE,
             'RESPOND TYPE=command MSG="action:prompt_text %s"' % _clean(text)]
    for label, command, color in buttons:
        parts.append('RESPOND TYPE=command MSG="action:prompt_button %s|%s|%s"'
                     % (_clean(label), _clean(command), color))
    parts.append('RESPOND TYPE=command MSG="action:prompt_show"')
    try:
        post_script(url, "\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log("не удалось обновить окно в Fluidd: %s" % e)


def _gcode_store(url, count=100):
    """Moonraker console entries: dicts with 'message', 'time', 'type'.
    A window button sends a G-code, so its entry has type == 'command'."""
    data = mr_get(url, "/server/gcode_store?count=%d" % count)
    return data.get("result", {}).get("gcode_store", [])


class PressWatcher:
    """Looks in /server/gcode_store for a fresh button press. On creation it
    remembers the latest time of the existing commands (mark); afterwards it
    accepts only newer entries, so earlier presses (and an earlier
    prompt_end) are not counted. closed=True when the window was closed with
    the X (Fluidd sends action:prompt_end)."""

    def __init__(self, url, tokens, store=None):
        self.url = url
        self.tokens = tuple(tokens)
        self.closed = False
        self.mark = time.time()
        try:
            entries = _gcode_store(url) if store is None else store
            self.mark = max([self.mark] + [e.get("time", 0) for e in entries
                                           if e.get("type") == "command"])
        except Exception as e:  # noqa: BLE001
            log("не удалось прочитать gcode_store: %s" % e)

    def poll(self):
        """The pressed token or None. Never raises: a network failure is just
        'no press happened'."""
        try:
            entries = _gcode_store(self.url)
        except Exception as e:  # noqa: BLE001
            log("не удалось прочитать gcode_store: %s" % e)
            return None
        for e in entries:
            if e.get("type") != "command":
                continue
            if e.get("time", 0) <= self.mark:
                continue
            msg = e.get("message", "")
            if "action:prompt_end" in msg:
                self.closed = True
                continue
            # Our own windows (prompt_begin/text/button/show) are in
            # gcode_store too and contain the tokens in their button text --
            # they must not be taken for a press. A real press is a bare
            # RESPOND MSG=<TOKEN> without "action:prompt".
            if "action:prompt" in msg:
                continue
            for tok in self.tokens:
                if tok in msg:
                    return tok
        return None


def wait_for_choice(url, tokens, timeout):
    """Wait for one of `tokens` for at most `timeout` seconds. None -- no
    answer (timeout or the window was closed)."""
    watcher = PressWatcher(url, tokens)
    deadline = time.time() + timeout
    while time.time() < deadline:
        tok = watcher.poll()
        if tok:
            return tok
        if watcher.closed:
            return None
        time.sleep(POLL_INTERVAL)
    return None


def calibrate_command(url, ftype="", assume_yes=False, log=print):
    """The interactive calibration flow (the PRINT_ESTIMATOR_CALIBRATE macro).

    Window 1: "Калибровка невозможна!" when fewer than two filaments of the
    requested type are loaded -> stop.
    Window 2: confirmation "Калибровка для <TYPE> ... платформа свободна!"
    with [Продолжить/Отмена] (skipped when assume_yes).
    Then the run, the stored result and a success window.

    Returns 0 on success, 1 on a refusal/cancel, 2 on an error.
    """
    ftype = norm_type(ftype)
    try:
        materials = get_materials(url)
        ifs_status = get_ifs(url)
    except Exception as e:  # noqa: BLE001
        prompt_show(url, "Не удалось связаться с Moonraker: %s" % e)
        return 2
    if get_print_state(url) == "printing":
        prompt_show(url, "Идёт печать -- калибровка невозможна.")
        return 1
    pre = check_prerequisites(materials, ifs_status, want=ftype)
    if not pre["ok"]:
        prompt_show(url, pre["message"])
        return 1
    t = pre["type"]
    if not assume_yes:
        prompt_show(
            url,
            "Калибровка для %s\nВо время калибровки будет запущена тестовая "
            "смена филамента, убедитесь что платформа свободна!" % t,
            buttons=[("Продолжить", "RESPOND MSG=%s" % CONTINUE_TOKEN,
                      "primary"),
                     ("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
        choice = wait_for_choice(url, (CONTINUE_TOKEN, CANCEL_TOKEN),
                                 CHOICE_TIMEOUT)
        if choice != CONTINUE_TOKEN:
            prompt_show(url, "Калибровка отменена.")
            return 1
    prompt_show(url, "Калибровка %s: идёт тестовая смена филамента..." % t)
    try:
        res = run_calibration(url, ftype=t, log=log)
    except Exception as e:  # noqa: BLE001
        log("ОШИБКА калибровки: %s" % e)
        prompt_show(url, "Ошибка калибровки: %s" % e)
        return 2
    record_result(res)
    prompt_show(
        url,
        "Калибровка %s завершена: светл.→тёмн. %.1f с, тёмн.→светл. %.1f с, "
        "без продувки %.1f с."
        % (res["type"], res["light_to_dark"], res["dark_to_light"],
           res["no_purge"]))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("command", choices=("check", "calibrate"),
                   help="check = prerequisites; calibrate = measured times")
    p.add_argument("--url", default=DEFAULT_URL, help="Moonraker URL")
    p.add_argument("--type", default="",
                   help="filament type to calibrate, e.g. PLA")
    p.add_argument("--yes", action="store_true",
                   help="calibrate: skip the confirmation dialog")
    a = p.parse_args(argv)

    if a.command == "calibrate":
        return calibrate_command(a.url, a.type, a.yes)

    try:
        materials = get_materials(a.url)
        ifs_status = get_ifs(a.url)
    except Exception as e:  # noqa: BLE001
        print("ОШИБКА: Moonraker недоступен (%s): %s" % (a.url, e),
              file=sys.stderr)
        return 2
    res = check_prerequisites(materials, ifs_status, want=a.type)
    print(res["message"])
    if not res["ok"]:
        return 1
    print(json.dumps({k: res[k] for k in ("type", "channels", "temp")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
