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

Before the FIRST swap the head soaks for PAUSE_SECONDS (60 s by default),
placed AFTER the WHITE filament is loaded, so the printer reaches its working
temperature before the swap is timed: without the soak the first swap reads
longer (measured on PETG: ~84.6 s vs ~77.8 s with a 60 s soak).
PE_CAL_PAUSE=0 disables the soak.

The no-purge swap (3) is driven the way the nopoop / zmod-compat /
bambufy-compat plugins drive it: when [ifs] names a purge_mode_variable (the
save variable `use_trash_on_print`), the calibration sets it to 0 and does a
normal tool change, so ifs.py takes its real no-purge path; the original value
is restored right after. When no purge_mode_variable is configured, the swap
falls back to a direct `IFS_SWAP ... PURGE=0`.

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

# The window text and the language of the Fluidd windows. i18n.py sits next to
# this file (root/install.sh copies it). Add this file's own directory to
# sys.path first: when run as a script it is already sys.path[0], but a test
# loading this file by path (importlib) is not guaranteed that.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import i18n

__version__ = "1.0"

DEFAULT_URL = os.environ.get("PE_MOONRAKER", "http://localhost:7125")
HTTP_TIMEOUT = 5.0
CHANNELS = (1, 2, 3, 4)

# Slot colours forced during a calibration run (restored afterwards).
WHITE = "#FFFFFF"
BLACK = "#000000"

# Where the calibration G-code is written (the Moonraker gcodes directory).
GCODES_DIR = os.environ.get("PE_GCODES", "/data/ad5x/printer_data/gcodes")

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
CHOICE_TIMEOUT = float(os.environ.get("PE_CAL_CHOICE_TIMEOUT", "120"))
# How often to poll gcode_store for a button press.
POLL_INTERVAL = float(os.environ.get("PE_CAL_POLL", "1.0"))

# --- Storage (stage 1.3) ---------------------------------------------------
# Measured times live here, per filament type; the analysis side reads them.
CALIBRATION_FILE = os.environ.get(
    "PE_CALIBRATION",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "calibration.json"))

# Fallback times (seconds) when a type was never calibrated. From the user's
# measured swap_time_accuracy run (to be replaced by a calibration, Q2):
# light->dark 77.5 s, dark->light 127.5 s, no-purge 31.5 s.
DEFAULT_TIMES = {
    "light_to_dark": float(os.environ.get("PE_DEF_L2D", "77.5")),
    "dark_to_light": float(os.environ.get("PE_DEF_D2L", "127.5")),
    "no_purge": float(os.environ.get("PE_DEF_NOPURGE", "31.5")),
}
TIME_KEYS = ("light_to_dark", "dark_to_light", "no_purge")

# Soak before the FIRST measured swap. After the nozzle reaches temperature
# and the WHITE filament is loaded, the head waits in place for this many
# seconds so the printer settles at its working temperature (heat into the
# freshly loaded filament, the extruder and the motors) before the swap. It is
# placed AFTER the load, right before the swap: with the soak before the load
# the filament is loaded cold and the swap starts at once -- the first-swap
# overrun this removes. A 60 s soak cut the first PETG swap from ~84.6 s to
# ~77.8 s. PE_CAL_PAUSE=0 disables the soak (a direct A/B comparison).
PAUSE_SECONDS = float(os.environ.get("PE_CAL_PAUSE", "60"))


def log(msg):
    """Diagnostics to stderr (stdout stays clean for the JSON result)."""
    sys.stderr.write("pe-ifs-calibration: %s\n" % msg)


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


def get_purge_mode_var(url):
    """The save variable [ifs] purge_mode_variable names (the nopoop plugin's
    `use_trash_on_print`), or None when the printer has none configured.

    When it is set, ifs.py decides a swap's purge from that save variable, as
    the nopoop / zmod-compat / bambufy-compat plugins make it do. The
    calibration then drives its no-purge swap through the variable, instead of
    a direct `IFS_SWAP ... PURGE=0`."""
    data = mr_get(url, "/printer/objects/query?configfile")
    ifs = ((data.get("result", {}).get("status", {})
            .get("configfile", {}) or {}).get("settings", {}) or {}).get(
                "ifs", {}) or {}
    return ifs.get("purge_mode_variable") or None


def get_save_variable(url, name):
    """The value of a save variable, or None when it is not set."""
    data = mr_get(url, "/printer/objects/query?save_variables")
    return (data.get("result", {}).get("status", {})
            .get("save_variables", {}) or {}).get("variables", {}).get(name)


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
    """Human-readable loadout with the physical state, in the window language,
    e.g. 'slot 1: пусто, slot 2: тип не задан, slot 3: PLA (нет филамента)'."""
    types = loaded_types(slots)
    parts = []
    for c in CHANNELS:
        t = types.get(c)
        if present is not None and c not in present:
            state = (i18n.T("cal_slot_no_filament", type=t) if t
                     else i18n.T("cal_slot_empty"))
        else:
            state = t or i18n.T("cal_slot_untyped")
        parts.append(i18n.T("cal_slot", c=c, state=state))
    return ", ".join(parts)


def check_prerequisites(materials, ifs_status=None, want=None):
    """Validate the calibration prerequisites.

    `want` -- optional filament type the user asked for (the macro argument).

    Returns a dict:
      ok       -- True when a same-type pair exists;
      type     -- the filament type to calibrate (when ok);
      channels -- [chan_a, chan_b]: chan_a becomes WHITE (T0), chan_b BLACK (T1);
      temp     -- nozzle temperature for the type (from the slot, else None);
      message  -- user-facing summary in the window language (ru/en).
    """
    want = norm_type(want)
    slots = (materials or {}).get("slots") or {}
    present = present_channels(ifs_status)
    ftype, ca, cb = find_pair(slots, present, want=want)
    if ftype is None:
        if want:
            msg = i18n.T("cal_cant", type=want, now=describe(slots, present))
        else:
            msg = i18n.T("cal_need_one_type", now=describe(slots, present))
            types = loaded_types(slots)
            untyped = [c for c in sorted(present or ()) if c not in types]
            if untyped:
                msg += i18n.T("cal_untyped",
                              slots=",".join(str(c) for c in untyped))
        return {
            "ok": False, "type": None, "channels": None, "temp": None,
            "message": msg,
        }
    m = slots.get(str(ca)) or {}
    return {
        "ok": True, "type": ftype, "channels": [ca, cb], "temp": m.get("temp"),
        "message": i18n.T("cal_type_slots", type=ftype, a=ca, b=cb,
                          temp=m.get("temp") or "?"),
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
                log("slot %d colour did not restore (attempt %d): "
                    "expected %s, got %s" % (c, attempt, want, got))
            except Exception as e:  # noqa: BLE001
                log("failed to restore slot %d colour: %s" % (c, e))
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
        raise RuntimeError("failed to read the bed size "
                           "(stepper_x/stepper_y position_max)")
    return mx / 2.0, my / 2.0


def bed_center_z(url):
    """Mid-travel Z from the live config (stepper_z position_min/max).

    The calibration swaps run with the head at the middle of the Z travel
    (not at the homing position), so the IFS moves match a mid-print swap.
    """
    data = mr_get(url, "/printer/objects/query?configfile")
    settings = (data.get("result", {}).get("status", {})
                .get("configfile", {}).get("settings", {}) or {})
    try:
        zmin = float(settings["stepper_z"]["position_min"])
        zmax = float(settings["stepper_z"]["position_max"])
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("failed to read the Z travel "
                           "(stepper_z position_min/max)")
    return (zmin + zmax) / 2.0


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
        raise RuntimeError("swap to channel %d did not start (60 s)" % chan)
    while time.time() - begin < timeout:
        st = get_ifs(url)
        if st.get("error"):
            raise RuntimeError("IFS: %s" % st["error"])
        if not (st.get("operation") or "") and not st.get("busy"):
            return time.time() - begin
        time.sleep(poll)
    raise RuntimeError("swap to channel %d did not finish within %d s"
                       % (chan, timeout))


def build_gcode(ftype, ca, cb, temp, cx, cy, tool_a=0, tool_b=1, preload=False,
                cz=105.0, purge_var=None, purge_var_restore=1):
    """The calibration print: THREE measured swaps, each wrapped in M118
    CAL_BEGIN_i/CAL_END_i, the head centred before and after every swap.

    Start (parallel): M104 starts the nozzle heating without waiting; G28
    homes; then one move (_PRINT_START_TO_BOX) lifts the bed to the
    mid-travel Z (cz) and brings the head to the front of the purge box,
    where M109 waits for the nozzle (ooze drops in the box). centre() then
    takes the head to the bed centre (cx, cy), so a swap runs from a
    mid-travel position as in a real print. At the end the head goes back to
    the box (_PURGE_BOX), so the last ooze after M104 S0 drops in the box,
    not on the bed. Each measured swap is followed by M400 (wait for moves to
    finish) INSIDE the window, before CAL_END_i: a T<>/IFS_SWAP returns
    before its queued moves (the walk back from the box, the wipe) are done,
    so without the M400 that tail falls outside the measured window and the
    swap reads short.

    Soak (PAUSE_SECONDS): the WHITE filament is loaded IN THE BOX (the preload
    IFS_SWAP ... FORCE=1, as a real PRINT_START does; or WHITE is already in
    the nozzle), then G4 P<PAUSE_SECONDS*1000> waits in the box -- the head is
    still there from _PURGE_BOX, so any ooze drops there -- and only then does
    centre() take the head to the bed centre for the first measured swap. The
    heat soaks into the freshly loaded filament and the extruder/motors settle
    at their working temperature, so the first swap is not timed on a printer
    that just started heating. The soak must sit AFTER the load: with the pause
    before the load the filament is loaded cold and the swap starts at once.
    PE_CAL_PAUSE=0 removes the soak.

    Runs AS A PRINT (print_stats.state=printing), so ifs.py behaves exactly
    as in a real print: first_swap_pending, _at_print_ok, allow_pre_cut.

    The route:
      1. white->black, purged (T<tool_b>)
      2. black->white, purged (T<tool_a>)
      3. white->black, NO purge (T<tool_b> with the mode variable at 0, when
         purge_var is set; else a direct IFS_SWAP CHANNEL=cb PURGE=0)

    Swaps 1-2 go through the T<> macros -- as in a real print -- so the tool
    map is used and the purge follows the print logic (no PURGE= argument:
    T<> carries none). The mapping is set by the caller (set_tool_map):
    tool_a -> ca (white), tool_b -> cb (black). Swap 3 must change to the
    OTHER slot: swap 2 left WHITE (ca) loaded, so a swap to the already loaded
    one is a no-op ("IFS: channel N already loaded", ifs.py) and would measure
    ~0 s.

    purge_var: when set (the printer has [ifs] purge_mode_variable, i.e. the
    nopoop / zmod-compat / bambufy-compat plugins are on), the purged swaps
    are forced by writing the variable 1 first -- a leftover 0/2 (slicer mode)
    would otherwise turn swaps 1-2 into no-purge and skew the measurement --
    and swap 3 is a normal T<tool_b> with the variable at 0, so ifs.py takes
    its real no-purge path. The variable is written outside the measured
    windows (the SAVE_VARIABLE calls are not counted) and restored to
    purge_var_restore at the end. When purge_var is None, swap 3 stays a
    direct `IFS_SWAP CHANNEL=cb PURGE=0` and no variable is touched.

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
             # Heat, home, lift the bed and travel to the purge box in
             # parallel (as PRINT_START does): M104 starts the nozzle heating
             # without waiting; the homing and the box move run while it
             # heats. The nozzle reaches temperature while the head waits in
             # the box -- where any ooze drops -- instead of the printer
             # sitting still at the start.
             "M104 S%g" % temp,
             "G28",
             "G90",
             # One move: the bed up to the mid-travel Z (cz) and the head to
             # the front of the purge box (_PRINT_START_TO_BOX).
             "_PRINT_START_TO_BOX Z=%.1f SPEED=15" % (cz,),
             "_PURGE_BOX",
             # Wait for the nozzle in the box; centre() below then takes the
             # head to the bed centre, where the measured swaps run from.
             "M109 S%g" % temp]

    def centre():
        lines.append("G0 Z%.1f F600" % (cz,))
        lines.append("G0 X%.1f Y%.1f F6000" % (cx, cy))
        lines.append("M400")
        # Settle in the centre before the swap: a short pause after the move
        # (G4 P1000 = 1000 ms = 1 s), so the head does not go straight from the
        # travel into the tool change.
        lines.append("G4 P1000")

    if purge_var:
        # Force the purged swaps (1-2 and the preload) with the mode variable
        # at 1: a leftover 0/2 (the slicer purges) would make ifs.py skip the
        # box purge for them too and the measured purged times would collapse
        # to no-purge ones. The original value is restored at the end.
        lines.append("SAVE_VARIABLE VARIABLE=%s VALUE=1" % purge_var)
    if preload:
        # Load WHITE IN THE BOX, as a real PRINT_START does (IFS_SWAP ... FORCE=1
        # right after M109, no move to the centre first): the head is still in
        # the box from _PURGE_BOX, so the load's own purge and any ooze drop in
        # the box, not on the bed. Not measured.
        lines.append("IFS_SWAP CHANNEL=%d FORCE=1" % ca)
    # The soak: in the BOX, AFTER the white filament is loaded and right before
    # the first measured swap, so the heat soaks into the freshly loaded
    # filament and the extruder/motors settle while the head waits over the
    # box (any ooze drops there). It must NOT sit before the load (the earlier
    # probe variant did): then the filament is loaded cold and the swap starts
    # at once -- the first-swap overrun this removes. centre() below then takes
    # the head to the bed centre for the measured swap. G4 P<ms> waits in
    # milliseconds; PE_CAL_PAUSE=0 disables it.
    if PAUSE_SECONDS > 0:
        lines.append("G4 P%d" % int(PAUSE_SECONDS * 1000))
    for i, cmd in enumerate(("T%d" % tool_b, "T%d" % tool_a), 1):
        centre()
        lines.append("M118 CAL_BEGIN_%d" % i)
        lines.append(cmd)
        lines.append("M400")
        lines.append("M118 CAL_END_%d" % i)
    # Swap 3: white->black, NO purge.
    centre()
    if purge_var:
        # Set the mode variable to 0 (the slicer's prime tower takes the
        # purge) and do a normal tool change, so ifs.py takes its no-purge
        # path exactly as in a real print. The writes sit OUTSIDE the measured
        # window (before CAL_BEGIN_3 / after CAL_END_3) so their cost is not
        # counted; the original value is put back right after.
        lines.append("SAVE_VARIABLE VARIABLE=%s VALUE=0" % purge_var)
        lines.append("M118 CAL_BEGIN_3")
        lines.append("T%d" % tool_b)
        lines.append("M400")
        lines.append("M118 CAL_END_3")
        lines.append("SAVE_VARIABLE VARIABLE=%s VALUE=%s"
                     % (purge_var, purge_var_restore))
    else:
        lines.append("M118 CAL_BEGIN_3")
        lines.append("IFS_SWAP CHANNEL=%d PURGE=0" % cb)
        lines.append("M400")
        lines.append("M118 CAL_END_3")
    # End in the purge box, as the start began in it. The whole print runs
    # at Z=cz, so the head is already at the right height; _PURGE_BOX (XY
    # only) enters the box. The last ooze after M104 S0 drops in the box,
    # not on the bed.
    lines.append("_PURGE_BOX")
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
            log("failed to read gcode_store: %s" % e)
            entries = []
        done = False
        for e in entries:
            if e.get("type") == "command":
                continue
            t = float(e.get("time", 0) or 0)
            # gcode_store.time is time.time() in Moonraker (one-second
            # resolution), so two adjacent markers -- a CAL_END and the next
            # CAL_BEGIN -- can share a stamp. Skip only strictly older entries
            # and de-duplicate markers by index: with "<=" the second of the
            # pair was dropped and its swap went missing (failed to measure
            # swaps [3]).
            if t < mark:
                continue
            mark = t
            msg = str(e.get("message", ""))
            mb = CAL_BEGIN_RE.search(msg)
            if mb:
                i = int(mb.group(1))
                if i not in begin:
                    begin[i] = t
                continue
            me = CAL_END_RE.search(msg)
            if me:
                i = int(me.group(1))
                if i not in end:
                    end[i] = t
                    if i in begin:
                        log("  swap %d: %.1f s" % (i, end[i] - begin[i]))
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
    4. Write the calibration G-code (with a PAUSE_SECONDS soak after the
       WHITE load and before the first swap) and run it AS A PRINT, so ifs.py
       sees print_stats.state=printing and behaves as in a real print.
    5. Measure three swaps from the M118 markers:
          1 white->black (purged), 2 black->white (purged),
          3 white->black (no purge).
       light_to_dark = swap 1; dark_to_light = swap 2; no_purge = swap 3.

    Returns {type, channels, temp, light_to_dark, dark_to_light, no_purge, ts}.
    """
    if get_print_state(url) == "printing":
        raise RuntimeError("a print is in progress -- calibration impossible")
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
        raise RuntimeError("no temperature set for type %s" % ftype)
    cx, cy = bed_center(url)
    cz = bed_center_z(url)
    # The no-purge swap is driven the way the nopoop / zmod-compat /
    # bambufy-compat plugins drive it: through [ifs] purge_mode_variable's
    # save variable, if the printer has one. Without it a direct
    # IFS_SWAP ... PURGE=0 is used instead (see build_gcode).
    purge_var = get_purge_mode_var(url)
    purge_var_old = None
    if purge_var:
        try:
            purge_var_old = get_save_variable(url, purge_var)
        except Exception as e:  # noqa: BLE001
            log("failed to read save variable %s: %s" % (purge_var, e))
    purge_var_restore = purge_var_old if purge_var_old is not None else 1
    if purge_var:
        log("no-purge swap via save variable %s=%r (nopoop / zmod-compat / "
            "bambufy-compat mechanism); it is restored afterwards"
            % (purge_var, purge_var_old))
    else:
        log("no purge_mode_variable in [ifs]: the no-purge swap uses a "
            "direct IFS_SWAP ... PURGE=0")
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
    log("Calibration %s: slot %d=white (T0), slot %d=black (T1); "
        "nozzle %sC, centre (%.0f,%.0f,%.0f); soak %.0f s before the first "
        "swap" % (ftype, ca, cb, temp, cx, cy, cz, PAUSE_SECONDS))
    log("Initial slot colours: %s"
        % ", ".join("%d=%s" % (c, saved_colors.get(c) or "(none)")
                    for c in (ca, cb)))
    if preload:
        log("Extruder holds slot %d -- replacing with white (slot %d), "
            "not measured." % (cur or 0, ca))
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
            fh.write(build_gcode(ftype, ca, cb, temp, cx, cy, cz=cz,
                                 tool_a=0, tool_b=1, preload=preload,
                                 purge_var=purge_var,
                                 purge_var_restore=purge_var_restore))
        log("Starting the calibration print (%s)..." % fname)
        print_start(url, fname)
        times = collect_times(url, log=log)
    finally:
        # The print is over (or cancelled). Restore the tool map first, then
        # the slot colours -- a cancelled calibration must not leave the
        # printer remapped. Both colours are read back and retried once.
        if purge_var:
            # The G-code restores the variable itself; this also covers a run
            # cancelled between writing it and the end of the G-code.
            try:
                post_script(url, "SAVE_VARIABLE VARIABLE=%s VALUE=%s"
                            % (purge_var, purge_var_restore))
            except Exception as e:  # noqa: BLE001
                log("failed to restore save variable %s: %s" % (purge_var, e))
        if saved_map:
            try:
                set_tool_map(url, saved_map)
            except Exception as e:  # noqa: BLE001
                log("failed to restore tool_map: %s" % e)
        failed = restore_slot_colors(url, saved_colors, log=log)
        if failed:
            log("WARNING: slot colours %s did not restore -- "
                "set them manually." % failed)
        else:
            log("tool_map and slot colours restored.")
    missing = [i for i in (1, 2, 3) if i not in times]
    if missing:
        raise RuntimeError("failed to measure swaps %s: the print was "
                           "interrupted or the marks did not arrive" % missing)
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
        log("failed to refresh the Fluidd window: %s" % e)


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
            log("failed to read gcode_store: %s" % e)

    def poll(self):
        """The pressed token or None. Never raises: a network failure is just
        'no press happened'."""
        try:
            entries = _gcode_store(self.url)
        except Exception as e:  # noqa: BLE001
            log("failed to read gcode_store: %s" % e)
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

    Window 1: the "calibration impossible" message when fewer than two
    filaments of the requested type are loaded -> stop.
    Window 2: the confirmation "calibration for <TYPE> ... bed clear!" with
    [Continue/Cancel] (skipped when assume_yes).
    Then the run, the stored result and a success window.

    The window text follows the HelixScreen language (i18n.py).

    Returns 0 on success, 1 on a refusal/cancel, 2 on an error.
    """
    ftype = norm_type(ftype)
    try:
        materials = get_materials(url)
        ifs_status = get_ifs(url)
    except Exception as e:  # noqa: BLE001
        prompt_show(url, i18n.T("cal_moonraker_failed", err=e))
        return 2
    if get_print_state(url) == "printing":
        prompt_show(url, i18n.T("cal_printing"))
        return 1
    pre = check_prerequisites(materials, ifs_status, want=ftype)
    if not pre["ok"]:
        prompt_show(url, pre["message"])
        return 1
    t = pre["type"]
    if not assume_yes:
        prompt_show(
            url,
            i18n.T("cal_confirm", type=t),
            buttons=[(i18n.T("btn_continue"), "RESPOND MSG=%s" % CONTINUE_TOKEN,
                      "primary"),
                     (i18n.T("btn_cancel"), "RESPOND MSG=%s" % CANCEL_TOKEN,
                      "error")])
        choice = wait_for_choice(url, (CONTINUE_TOKEN, CANCEL_TOKEN),
                                 CHOICE_TIMEOUT)
        if choice != CONTINUE_TOKEN:
            prompt_show(url, i18n.T("cal_cancelled"))
            return 1
    prompt_show(url, i18n.T("cal_running", type=t))
    try:
        res = run_calibration(url, ftype=t, log=log)
    except Exception as e:  # noqa: BLE001
        log("Calibration error: %s" % e)
        prompt_show(url, i18n.T("cal_error", err=e))
        return 2
    record_result(res)
    prompt_show(
        url,
        i18n.T("cal_done", type=res["type"], l2d=res["light_to_dark"],
               d2l=res["dark_to_light"], nopurge=res["no_purge"]))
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
        print("ERROR: Moonraker unreachable (%s): %s" % (a.url, e),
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
