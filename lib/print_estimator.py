#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""print_estimator.py -- a drop-in wrapper for klipper_estimator.

Why. klipper_estimator only counts the moves it sees in the file: it does not
expand Klipper macros, so an IFS filament change costs it 0 seconds. The swap
time is computed by stage 2 (ifs-swap-time.py) from the formula in the live
ifs.py and from the calibration (ifs_calibration.py). The estimator understands
exactly one way to add this time:

    ; ESTIMATOR_ADD_TIME <seconds> <description>

This file is installed *instead of* the real binary: the real one is renamed to
klipper_estimator_linux.real next to it, and Moonraker keeps calling the usual
path. All arguments are passed through as-is, so estimate, post-process,
dump-config and --version work as before.

How the re-estimate is started. enable_auto_analysis is off, so nothing happens
on file upload. The owner starts the estimate manually -- in Fluidd that is a
right click on the file in the "Jobs" tab -> "Perform Time Analysis" (the same
as POST /server/analysis/process). Moonraker calls post-process:

    klipper_estimator_linux --config_file <cfg> post-process <file>

It rewrites M73 P<percent> R<minutes> from the running time. That is why the
markers must be in the file BEFORE it runs -- that is what the wrapper does.

The "file = stage" structure (spec plugin-analiz-faila-spec.md).

  1. analyze_file.py    -- stage 1: the file TAIL in ONE pass (filament
     types/colours, the "already processed" mark, the swap count declared by
     the slicer) + the bridge to calibration. From this tail the driver picks
     variant A/B/C without loading the whole file.
  2. ifs-swap-time.py   -- stage 2: scan the body for T<n>, classify by
     flush_volume and price from the calibration; inject the markers
     ESTIMATOR_ADD_TIME after T<>.
  3. This file          -- driver + Fluidd windows, stages 3-4 inside:
     stage 3 = run the real post-process, stage 4 = the "print time" window
     and the marker "; Processed by ifs_estimator <version>" at the end.

Stages (plugin-analiz-faila-spec.md).

  1. Read the file. WITHOUT a window the tail is read (types/colours/swap
     count/mark); a failure (no analyze_file.py or unreadable) -> exit, the
     estimator does not run: without tail data the estimate is unreliable. Then
     the tail is checked for klipper_estimator/ifs_estimator marks. Marks
     present -> the window "this file has already been estimated"
     [Repeat/Cancel]. Repeat = re-estimate from scratch; Cancel = exit, do not
     change the file. Then, from the tail: how many filaments and whether they
     are of one type.
       - one filament             -> stage 3;
       - different types          -> the "...different types..." window -> exit;
       - one type, no calibration -> the "calibration ... missing!" window
                                     [Continue/Cancel];
       - one type, calibrated     -> stage 2.
  2. Analyse the IFS work. The "Analysing IFS work..." window [Cancel]; compute
     the swap time and inject/update the ESTIMATOR_ADD_TIME marks after T<>.
     The file is written atomically (temp + os.replace), so a cancel is safe --
     the file stays as it was. Cancel or a compute failure -> exit, do not
     change the file.
  3. Print-time estimate. The "Estimating print time..." window (no buttons);
     run the real post-process.
  4. Result. The "Print time: <time>" window and the marker
     "; Processed by ifs_estimator <version>" at the end.

Window buttons.

  * Cancel -- on stages 1 and 2 (the file is not yet changed or is written
    atomically, so interrupting is safe). The button sends the G-code
    RESPOND MSG=PRINT_ESTIMATOR_CANCEL; the wrapper sees it in
    /server/gcode_store. On stages 3-4 there is NO cancel button: the binary
    rewrites the file in place, and interrupting would leave it corrupt.

  * "Already re-estimated". After a successful re-estimate the wrapper appends
    the marker "; Processed by ifs_estimator <version>" to the end of the file.
    Before working, stage 1 reads the tail: if there is a klipper_estimator or
    ifs_estimator mark, it asks "this file has already been estimated" with the
    buttons Repeat (RESPOND MSG=PRINT_ESTIMATOR_REDO) and Cancel. No answer
    within REDO_TIMEOUT seconds (or the window was closed) -- the file is left
    as it is.

Idempotency: ifs-swap-time.py --inject first removes previous markers with the
same KILN_OVERHEAD tag, so a re-run does not double the time.

Priority. Re-estimating a 42 MB file is heavy work for the printer's 2 cores.
A live run through Fluidd has no nice/ionice, so its phases (reading the tail,
scanning swaps, injecting markers, writing the marker and the child .real)
raised loadavg to ~2.3, competing with Klipper/Moonraker. Now on the
post-process path the wrapper lowers its own priority (os.nice) and runs .real
through nice/ionice. Levels: KILN_ESTIMATOR_NICE (default 19),
KILN_ESTIMATOR_IONICE (default 3). No nice/ionice -- we run as before
(best-effort).

License: MIT.

Install (on the printer):
    cd /data/ad5x/printer_data/tools/klipper_estimator
    cp klipper_estimator_linux klipper_estimator_linux.real
    cp print_estimator.py    klipper_estimator_linux
    cp analyze_file.py       analyze_file.py
    cp ifs-swap-time.py      ifs-swap-time.py
    cp ifs_calibration.py    ifs_calibration.py
    cp i18n.py               i18n.py
    chmod +x klipper_estimator_linux klipper_estimator_linux.real
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

# The window text and the language of the Fluidd windows. i18n.py sits next to
# this file (root/install.sh copies it). Add this file's own directory to
# sys.path first: when run as a script it is already sys.path[0], but a test
# loading this file by path (importlib) is not guaranteed that.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import i18n

REAL_SUFFIX = ".real"
SUBCOMMANDS = ("estimate", "post-process")

# Stage scripts: next to the wrapper, or via the environment.
# Stage 1 (analyze_file.py) -- tail/mark/types; stage 2 (ifs-swap-time.py) --
# scan/classification/markers.
STAGE1_ENV = "KILN_IFS_ANALYZE"
STAGE1_NAME = "analyze_file.py"
STAGE2_ENV = "KILN_IFS_SWAP"
STAGE2_NAME = "ifs-swap-time.py"

# How to invoke the computation: the same interpreter as the wrapper's.
PYTHON = os.environ.get("KILN_PYTHON", sys.executable or "python3")

# Lowering the priority of the heavy phases. A live re-estimate of a 42 MB file
# through Fluidd has no nice/ionice (unlike the isolated test) and on 2 cores
# raises loadavg to ~2.3, disturbing Klipper/Moonraker. We lower the priority of
# both the wrapper process itself (in-process phases: reading the tail, scanning
# swaps, injecting markers, writing the marker) and the child .real. Best-effort:
# no nice/ionice -- we run as is. Levels are set via the environment without
# editing the file.
NICE_LEVEL = int(os.environ.get("KILN_ESTIMATOR_NICE", "19"))
IONICE_CLASS = os.environ.get("KILN_ESTIMATOR_IONICE", "3")

# The Fluidd window: drawn from action:prompt_* of the Moonraker API.
MOONRAKER_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
PROMPT_TITLE = "print-estimator"
HTTP_TIMEOUT = 5.0          # one POST/GET; an indicator failure is not critical

# Window buttons: the commands Fluidd sends on a click (G-code via
# RESPOND MSG=...). The wrapper looks for them in /server/gcode_store.
CANCEL_TOKEN = "PRINT_ESTIMATOR_CANCEL"
REDO_TOKEN = "PRINT_ESTIMATOR_REDO"
# The "Continue" button in the "no calibration" window: the analysis continues
# with the default values.
CONTINUE_TOKEN = "PRINT_ESTIMATOR_CONTINUE"

# How long to wait for an answer in the "already re-estimated" dialog. No
# answer (or the window was closed) -- we do nothing. Set via the environment
# so it can be changed without editing.
REDO_TIMEOUT = float(os.environ.get("KILN_ESTIMATOR_REDO_TIMEOUT", "60"))
# How often to poll gcode_store for a button press.
POLL_INTERVAL = float(os.environ.get("KILN_ESTIMATOR_POLL", "1.0"))

# The "file already re-estimated by print-estimator" marker. Sits in the tail.
DONE_MARKER = "; Processed by ifs_estimator %s"
# Byte version: the marker is written/searched in binary mode (no decode/encode
# on each of the millions of lines).
DONE_MARKER_RE_B = re.compile(rb"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
# Block removal of previous DONE markers: re.MULTILINE over a whole block (C),
# not a per-line `in` test + regex on each of the millions of lines. Measured on
# the printer: a per-line pass over 40 MB ~19 s, the block one -- a fraction of
# a second.
DONE_MARKER_DROP_RE_M = re.compile(
    rb"^[ \t]*;[ \t]*Processed by ifs_estimator[ \t]+\S+[ \t]*\r?\n", re.M)
_BLOCK_BYTES = 1 << 20
VERSION_RE = re.compile(r'^\s*__version__\s*=\s*["\']([^"\']+)["\']')

# The slicer line "estimated printing time (normal mode) = ..." -- .real
# rewrites it during post-process into the full format (2h 13m 45s). This is
# where we take the time for the "print time: <...>" window (M73 has no seconds).
EST_TIME_RE = re.compile(
    r"^\s*;\s*estimated printing time\b.*=\s*(.+?)\s*$")
_UNIT_RE = re.compile(r"(\d+)\s*([dhms])")


def log(msg):
    """Diagnostics go to stderr only: Moonraker parses stdout of 'estimate'
    as JSON."""
    sys.stderr.write("kiln-ifs-overhead: %s\n" % msg)


def real_binary(argv0):
    """The real estimator, renamed to .real next to this file."""
    here = os.path.abspath(argv0)
    for cand in (here + REAL_SUFFIX,
                 os.path.join(os.path.dirname(here),
                              os.path.basename(here) + REAL_SUFFIX)):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def stage_script(argv0, env, name):
    """Path to the stage script: from the environment, then next to the wrapper."""
    path = os.environ.get(env)
    if path and os.path.isfile(path):
        return path
    here = os.path.abspath(argv0)
    cand = os.path.join(os.path.dirname(here), name)
    if os.path.isfile(cand):
        return cand
    return None


def script_version(script):
    """The version from __version__ in the stage script, else None. We read the
    file without running the script: one line is enough."""
    if not script:
        return None
    try:
        with open(script, "r", errors="replace") as f:
            for line in f:
                m = VERSION_RE.match(line)
                if m:
                    return m.group(1)
    except Exception as e:  # noqa: BLE001
        log("failed to read the script version: %s" % e)
    return None


def load_module(name, script):
    """Loads the stage script as a module (the wrapper itself is not a module,
    its name has no .py; script names use a hyphen)."""
    spec = importlib.util.spec_from_file_location(name, script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _clean(text):
    """A single line without quotes and newlines: it goes inside
    MSG=\"...\" of one RESPOND command."""
    return text.replace('"', "'").replace("\r", " ").replace("\n", " ")


def _post_script(script):
    body = json.dumps({"script": script}).encode("utf-8")
    req = urllib.request.Request(
        MOONRAKER_URL + "/printer/gcode/script",
        data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        resp.read()


def _gcode_store(count=100):
    """Moonraker console entries: a list of dicts with 'message', 'time',
    'type'. Commands (what a window button sends) have type == 'command'."""
    req = urllib.request.Request(
        MOONRAKER_URL + "/server/gcode_store?count=%d" % count)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return data.get("result", {}).get("gcode_store", [])


def prompt_show(text, buttons=()):
    """Show/refresh the action:prompt window in Fluidd. begin resets the previous
    content, so refreshing means sending the same commands again. buttons -- a
    list of (text, command, colour). An indicator failure must not break the
    re-estimate, so everything is in try."""
    parts = ['RESPOND TYPE=command MSG="action:prompt_begin %s"' % PROMPT_TITLE,
             'RESPOND TYPE=command MSG="action:prompt_text %s"' % _clean(text)]
    for label, command, color in buttons:
        parts.append('RESPOND TYPE=command MSG="action:prompt_button %s|%s|%s"'
                     % (_clean(label), _clean(command), color))
    parts.append('RESPOND TYPE=command MSG="action:prompt_show"')
    try:
        _post_script("\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log("failed to refresh the Fluidd window: %s" % e)


class PressWatcher:
    """Looks in /server/gcode_store for a fresh window button press. On creation
    it remembers the latest time of the existing commands (mark); afterwards it
    accepts only entries newer than that -- so previous presses (and a previous
    prompt_end) do not count, and clocks/timeouts do not matter. closed=True if
    the window was closed with the cross (Fluidd sends action:prompt_end)."""

    def __init__(self, tokens, store=None):
        self.tokens = tuple(tokens)
        self.closed = False
        self.mark = time.time()
        try:
            entries = _gcode_store() if store is None else store
            self.mark = max([self.mark] + [e.get("time", 0) for e in entries
                                           if e.get("type") == "command"])
        except Exception as e:  # noqa: BLE001
            log("failed to read gcode_store: %s" % e)

    def poll(self):
        """The pressed token or None. Never raises: a network failure is just
        'there was no press'."""
        try:
            entries = _gcode_store()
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
            # Our own windows (prompt_begin/text/button/show) are also in
            # gcode_store and contain tokens in the button text -- they must not
            # be taken for a press. A real press is a bare RESPOND MSG=<TOKEN>
            # without "action:prompt".
            if "action:prompt" in msg:
                continue
            for tok in self.tokens:
                if tok in msg:
                    return tok
        return None


def wait_for_choice(watcher, timeout):
    """Waits for a token from watcher for at most timeout seconds. None -- there
    was no answer (timeout or the window was closed)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tok = watcher.poll()
        if tok:
            return tok
        if watcher.closed:
            return None
        time.sleep(POLL_INTERVAL)
    return None


def _fmt_duration(seconds):
    """Seconds -> '2ч 13м 45с' (ru) or '2h 13m 45s' (en), no leading zero
    units (decision Q3). The unit letters follow the window language."""
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    uh, um, us = ("ч", "м", "с") if i18n.language() == "ru" else ("h", "m", "s")
    parts = []
    if h:
        parts.append("%d%s" % (h, uh))
    if m:
        parts.append("%d%s" % (m, um))
    if s or not parts:
        parts.append("%d%s" % (s, us))
    return " ".join(parts)


def _parse_est_time(text):
    """'2h 13m 45s' -> '2ч 13м 45с'. Without units -- the text as is."""
    secs = 0
    found = False
    for num, unit in _UNIT_RE.findall(text):
        found = True
        secs += int(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    if not found:
        return text.strip()
    return _fmt_duration(secs)


def print_time_text(gcode):
    """The print time from the 'estimated printing time ... = ...' line (.real
    writes it during post-process in the 'Xh Ym Zs' format). Returns
    '2ч 13м 45с' or None. M73 has no seconds, so we take exactly this line
    (stage 3.3)."""
    try:
        with open(gcode, "r", errors="replace") as f:
            for line in f:
                m = EST_TIME_RE.match(line)
                if m:
                    return _parse_est_time(m.group(1))
    except Exception as e:  # noqa: BLE001
        log("failed to read the print time: %s" % e)
    return None


def _drop_marker_blocks(src, dst, drop_re_m, block=_BLOCK_BYTES):
    """Copies src to dst, cutting out whole blocks matching drop_re_m
    (re.MULTILINE). The heavy work is done by C (finditer over a block), memory
    O(block): it does not load the file into memory and does not walk millions of
    lines in Python. Returns the number of cut markers."""
    removed = 0
    with open(src, "rb") as r, open(dst, "wb") as w:
        buf = b""
        while True:
            chunk = r.read(block)
            if not chunk:
                break
            buf += chunk
            nl = buf.rfind(b"\n")
            if nl < 0:
                continue
            data = buf[:nl + 1]
            buf = buf[nl + 1:]
            cur = 0
            for m in drop_re_m.finditer(data):
                w.write(data[cur:m.start()])
                cur = m.end()
                removed += 1
            w.write(data[cur:])
        if buf:
            # tail without a trailing '\n': the marker in it may be the last
            # line -- then we cut it (like the per-line strip() did); otherwise
            # we write the line back, adding the missing '\n' (like the per-line
            # code), so the marker after it does not get glued on.
            if DONE_MARKER_RE_B.match(buf.strip()):
                removed += 1
            else:
                w.write(buf if buf.endswith(b"\n") else buf + b"\n")
    return removed


def write_done_marker(gcode, version):
    """Stage 4: appends the marker '; Processed by ifs_estimator <v>' at the end,
    removing previous identical ones. In blocks: old markers are cut with a regex
    over a whole block (C), the file is not loaded into memory -- the previous
    read().splitlines() built a list of millions of str and fell over on OOM
    (bug 2). We write atomically (temp + os.replace) so an interruption does not
    leave the file corrupt."""
    tmp = "%s.kiln-est.%d.tmp" % (gcode, os.getpid())
    try:
        _drop_marker_blocks(gcode, tmp, DONE_MARKER_DROP_RE_M)
        with open(tmp, "ab") as w:
            w.write((DONE_MARKER % version).encode("utf-8") + b"\n")
        os.replace(tmp, gcode)
    except Exception as e:  # noqa: BLE001
        log("failed to write the marker: %s" % e)
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass


def _nice_prefix():
    """The nice/ionice prefix for the child process. [] if they are not present
    (best-effort: priority is not critical for correctness)."""
    pre = []
    if os.path.exists("/bin/nice") or os.path.exists("/usr/bin/nice"):
        pre += ["nice", "-n", str(NICE_LEVEL)]
    if os.path.exists("/bin/ionice") or os.path.exists("/usr/bin/ionice"):
        pre += ["ionice", "-c", IONICE_CLASS]
    return pre


def _low_priority_self():
    """Lower the priority of the wrapper process itself: the heavy in-process
    phases (reading the tail, scanning swaps, injecting markers, writing the
    marker) must not compete with Klipper/Moonraker for 2 cores. Best-effort."""
    try:
        os.nice(NICE_LEVEL)
    except Exception:  # noqa: BLE001
        pass


def run(real, args):
    return subprocess.run(_nice_prefix() + [real] + args).returncode


def run_estimate(real, args, gcode, version):
    """Stage 3: the real post-process (the 'estimating print time...' window).
    Stage 4: the marker '; Processed by ifs_estimator <v>' at the end of the
    file and the 'print time: <...>' window."""
    prompt_show(i18n.T("pe_estimating"))
    rc = run(real, args)
    if rc != 0:
        prompt_show(i18n.T("pe_failed", code=rc))
        return rc
    if version:
        write_done_marker(gcode, version)
    text = print_time_text(gcode)
    if text:
        prompt_show(i18n.T("pe_print_time", time=text))
    else:
        prompt_show(i18n.T("pe_done"))
    return rc


def main(argv):
    argv0 = argv[0]
    args = argv[1:]

    real = real_binary(argv0)
    if real is None:
        log("real estimator not found next to %s" % argv0)
        return 127

    # Look for the subcommand; everything else (--version, dump-config, help)
    # is passed through.
    sub = None
    for a in args:
        if a in SUBCOMMANDS:
            sub = a
            break
    if sub is None:
        return run(real, args)

    gcode = args[-1] if args else ""
    if not gcode or gcode.startswith("-") or not os.path.isfile(gcode):
        return run(real, args)

    # The swap-time markers are needed ONLY before post-process: it rewrites M73
    # from the running time. estimate -f json counts minutes differently, and
    # distributed markers there would split the file into Runs (analysis reads
    # sequences[0]); so estimate is passed through as is.
    if sub != "post-process":
        return run(real, args)

    # The heavy path (re-estimating 42 MB): lower the wrapper's priority so its
    # in-process phases do not raise the load on 2 cores.
    _low_priority_self()

    stage1_script = stage_script(argv0, STAGE1_ENV, STAGE1_NAME)
    stage2_script = stage_script(argv0, STAGE2_ENV, STAGE2_NAME)
    # The version for the marker: from the analysis module (stage 2), else stage 1.
    version = script_version(stage2_script) or script_version(stage1_script)
    name = os.path.basename(gcode)

    # --- Stage 1: the tail in one pass (mark, types, colours, swap count) ---
    watcher = PressWatcher((CANCEL_TOKEN,))
    if stage1_script is None:
        log("analyze_file.py not found")
        prompt_show(i18n.T("pe_no_stage1"))
        return 0
    #prompt_show(i18n.T("pe_analysing_file", name=name),
                #buttons=[(i18n.T("btn_cancel"),
                #          "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    try:
        s1 = load_module("analyze_file", stage1_script)
        meta = s1.read_meta(gcode)
    except Exception as e:  # noqa: BLE001
        log("failed to read the file tail: %s" % e)
        prompt_show(i18n.T("pe_read_failed"))
        return 0

    if watcher.poll():
        prompt_show(i18n.T("pe_cancelled"))
        return 0

    # --- Stage 1.2: check the tail for marks --------------------------------
    if meta["processed"]:
        prompt_show(
            i18n.T("pe_already"),
            buttons=[(i18n.T("btn_repeat"), "RESPOND MSG=%s" % REDO_TOKEN,
                      "primary"),
                     (i18n.T("btn_cancel"), "RESPOND MSG=%s" % CANCEL_TOKEN,
                      "error")])
        choice = wait_for_choice(PressWatcher((REDO_TOKEN, CANCEL_TOKEN)),
                                 REDO_TIMEOUT)
        if choice != REDO_TOKEN:
            prompt_show(i18n.T("pe_cancelled"))
            return 0
        # Repeat = re-estimate from scratch: continue (inject is idempotent).

    # --- Stage 1.3: variant A/B/C from the tail (no full pass) --------------
    types = meta["types"] or []
    ftype = s1.norm_type(types[0]) if types else ""
    distinct = sorted({t for t in (s1.norm_type(x) for x in types) if t})
    declared = meta["swaps"]

    # Variant B: the file has filaments of different types -- work stops.
    if len(distinct) > 1:
        prompt_show(i18n.T("pe_mixed_types", types=", ".join(distinct)))
        return 0

    # Variant A: one filament (single-colour print; the slicer declared no
    # swaps) -> straight to stage 3.
    if not declared:
        return run_estimate(real, args, gcode, version)

    # Variant C: several filaments of one type. No calibration -- a warning
    # window [Continue/Cancel]; present -- straight to stage 2.
    times_map, calibrated = s1.get_times(ftype)
    if not calibrated:
        ft = ftype or "?"
        prompt_show(
            i18n.T("pe_no_calibration", type=ft),
            buttons=[(i18n.T("btn_continue"), "RESPOND MSG=%s" % CONTINUE_TOKEN,
                      "primary"),
                     (i18n.T("btn_cancel"), "RESPOND MSG=%s" % CANCEL_TOKEN,
                      "error")])
        choice = wait_for_choice(
            PressWatcher((CONTINUE_TOKEN, CANCEL_TOKEN)), REDO_TIMEOUT)
        if choice != CONTINUE_TOKEN:
            prompt_show(i18n.T("pe_cancelled"))
            return 0

    if stage2_script is None:
        log("ifs-swap-time.py not found")
        prompt_show(i18n.T("pe_no_stage2"))
        return 0

    # --- Stage 2: compute the swap time and inject/update the markers -------
    prompt_show(i18n.T("pe_analysing_ifs"),
                buttons=[(i18n.T("btn_cancel"), "RESPOND MSG=%s" % CANCEL_TOKEN,
                          "error")])
    if watcher.poll():
        prompt_show(i18n.T("pe_cancelled"))
        return 0
    try:
        s2 = load_module("ifs_swap_time", stage2_script)
        res = s2.analyze_file(gcode, meta=meta, log=log)
        n = s2.inject_markers(gcode, res["per_swap"])
        log("markers injected: %d" % n)
    except Exception as e:  # noqa: BLE001
        log("failed to compute the swap time: %s" % e)
        prompt_show(i18n.T("pe_swap_failed"))
        return 0

    # --- Stages 3-4: print-time estimate and result ------------------------
    return run_estimate(real, args, gcode, version)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
