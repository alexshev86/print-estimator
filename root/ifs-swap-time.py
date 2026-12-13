#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs-swap-time.py -- stage 2: price a G-code's IFS swaps and inject markers.

The file-analysis side of the plugin is split by stage (spec
plugin-analiz-faila-spec.md, "file = stage"):

  * analyze_file.py    -- stage 1: the tail of the file (filament types/
    colours, the "already processed" marker, the slicer's declared swap
    count) in one pass, plus the bridge to the calibration store.
  * ifs-swap-time.py   (this file) -- stage 2: scan the body for T<n> swaps,
    classify each by the real flush_volume formula (from the installed ifs.py)
    and price it from the measured times of ifs_calibration.py, then write

        ; ESTIMATOR_ADD_TIME <seconds> KILN_OVERHEAD

    after each swap's T<n> line. This module ONLY analyses files; the
    calibration itself (measuring the times) lives in ifs_calibration.py and
    the Fluidd windows and orchestration live in print_estimator.py.

NO-PURGE SWAPS (the nopoop / zmod-compat / bambufy-compat mechanism).
A swap can be done WITHOUT purging at the box (the slicer's prime tower or
flush takes the purge). Then its time is no_purge (ifs_calibration), not the
light/dark purged time. The analysis reproduces ifs.py's _swap_purges()
priority, so a swap is priced no_purge only when the printer would really
skip the box purge:

  * the printer must have [ifs] purge_mode_variable configured (the nopoop /
    zmod-compat plugin is on; otherwise ifs.py always purges, whatever the
    file says);
  * the file must ask for it: `SAVE_VARIABLE VARIABLE=use_trash_on_print
    VALUE=0|2` in the start G-code (zmod/nopoop slicer mode: 0 and 2 = the
    slicer purges) and/or an active `_NOPOOP` line right before a T<n>
    (bambufy-compat: that one change only primes);
  * the FIRST tool load of the print always purges -- unless it carries no
    PURGE= of its own and the mode says slicer (ifs.py: first_swap_pending).

The tail (types/colours) comes from stage 1 -- analyze_file.read_meta -- so
the tail is read exactly once per run. The SECONDS come from the calibration,
never from a simulation (the old ifs-swap-time.py simulator was removed).

CLI (on the printer):
    python3 ifs-swap-time.py <file.gcode> [--inject]
"""
import argparse
import importlib.util
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

# The module version: the wrapper (print_estimator.py) reads it and writes it
# into the marker "; Processed by ifs_estimator <version>" at the end of the
# file after the re-estimate.
__version__ = "1.0.0"

# Stage 1 (analyze_file.py): yields the types/colours/mark from the tail in one
# pass.
STAGE1_ENV = "KILN_IFS_ANALYZE"
STAGE1_CANDIDATES = (
    os.path.join(HERE, "analyze_file.py"),
    "/data/ad5x/printer_data/tools/klipper_estimator/analyze_file.py",
)
_STAGE1 = None

DEFAULT_IFS_PY = os.environ.get("KILN_IFS_PY",
                                "/usr/lib/klipper/klippy/extras/ifs.py")
DEFAULT_PURGE_THRESHOLD = float(os.environ.get("KILN_PURGE_THRESHOLD", "400"))

TAG = "KILN_OVERHEAD"

# --- No-purge mode (the nopoop / zmod-compat / bambufy-compat mechanism) ----
# The save variable the slicer writes (zmod/nopoop): 0 and 2 = the slicer
# purges, anything else = the printer purges at the box. The name is what
# [ifs] purge_mode_variable holds (the nopoop plugin sets it to this).
PURGE_VAR_DEFAULT = os.environ.get("KILN_PURGE_VAR", "use_trash_on_print")
# Moonraker, for reading [ifs] purge_mode_variable (is the mechanism on?).
MOONRAKER_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
HTTP_TIMEOUT = 5.0
# The slicer-mode values of the purge variable (the slicer purges).
SLICER_MODES = (0, 2)


def _stage1_module():
    """Load analyze_file.py (stage 1) by path: the wrapper is not an
    importable package, and the hyphenated names rule out a plain import."""
    global _STAGE1
    if _STAGE1 is None:
        env = os.environ.get(STAGE1_ENV)
        cands = [env] if env else list(STAGE1_CANDIDATES)
        for c in cands:
            if c and os.path.isfile(c):
                spec = importlib.util.spec_from_file_location("analyze_file", c)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _STAGE1 = mod
                break
        if _STAGE1 is None:
            raise RuntimeError("analyze_file.py not found (searched: %s)"
                               % ", ".join(str(c) for c in cands))
    return _STAGE1


# ---------------------------------------------------------------------------
# The real flush_volume formula, straight from the installed ifs.py
# ---------------------------------------------------------------------------

def parse_color(text):
    """'#RRGGBB' -> (r, g, b) 0..255, or None."""
    if not text:
        return None
    m = re.match(r"#?([0-9a-fA-F]{6})", str(text).strip())
    if not m:
        return None
    h = m.group(1)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return None


def load_ifs_module(path):
    """Import the installed ifs.py (stdlib imports only) and return it."""
    spec = importlib.util.spec_from_file_location("_ifs_live", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_algorithm(ifs_py):
    """flush_volume + stock_color_quirk (imported) from the installed ifs.py.
    Nothing here is baked into this script; only the purge-rounds formula is
    needed now that the simulator is gone."""
    mod = load_ifs_module(ifs_py)
    return {"flush_volume": mod.flush_volume,
            "stock_color_quirk": getattr(mod, "stock_color_quirk", None)}


def classify_rounds(alg, c_old, c_new, threshold):
    """Purge rounds for a colour pair via the real flush_volume formula
    (Q1, method A). None colours -> 2 (conservative, the heavier swap)."""
    a = parse_color(c_old) if c_old else None
    b = parse_color(c_new) if c_new else None
    if a is None or b is None:
        return 2, None
    vol = alg["flush_volume"](a, b)
    return (2 if vol > threshold else 1), vol


# ---------------------------------------------------------------------------
# No-purge mode: which swaps skip the box purge (the nopoop / zmod-compat /
# bambufy-compat mechanism, reproducing ifs.py's _swap_purges priority)
# ---------------------------------------------------------------------------

def purge_mode_variable(url=MOONRAKER_URL):
    """The save variable [ifs] purge_mode_variable names, or None when the
    printer has none configured. Without it ifs.py ALWAYS purges at the box
    (whatever the file says), so the analysis must not price any swap as
    no-purge. Read live from Moonraker; a failure (offline, Moonraker down)
    returns None -- the conservative purged pricing."""
    try:
        req = urllib.request.Request(
            url.rstrip("/") + "/printer/objects/query?configfile")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        ifs = (((data.get("result", {}).get("status", {})
                 .get("configfile", {}) or {}).get("settings", {}) or {})
               .get("ifs", {}) or {})
        return ifs.get("purge_mode_variable") or None
    except Exception:  # noqa: BLE001 -- offline: assume no mechanism
        return None


def _mode_value(text, var):
    """The integer value of `SAVE_VARIABLE VARIABLE=<var> VALUE=<n>` on one
    line, or None when the line is not that command / the value is not an
    integer. The slicer writes it in the start G-code; `VALUE=` is the last
    word. Comments (a leading ';') are ignored by the caller. var None/'' (the
    printer has no purge_mode_variable) -> always None: the mode does not
    apply."""
    if not var or "SAVE_VARIABLE" not in text or var not in text:
        return None
    m = re.search(r"\bVARIABLE\s*=\s*(\S+).*?\bVALUE\s*=\s*(-?\d+)", text)
    if not m or m.group(1) != var:
        return None
    return int(m.group(2))


def _scan_purge_signals(path, var=None, block=None):
    """Scan the body once for the no-purge signals (block-wise, like
    scan_changes):

      * mode      -- the last `SAVE_VARIABLE VARIABLE=<var> VALUE=n` seen in
                     the body (n), or None if never seen. The slicer writes it
                     in the start G-code, so it applies to the whole print.
      * nopoop    -- True if a `_NOPOOP` line is present (bambufy-compat:
                     marks the NEXT tool change as prime-only);
      * nopoop_at -- {lineno: True} for the T<n> line right after a _NOPOOP,
                     so exactly that one swap is priced no-purge (the flag
                     resets itself in the macro);
      * purge0    -- {lineno: True} for T<n> lines that already carry PURGE=0
                     (a direct no-purge swap in the file).

    Returns (mode, nopoop_present, nopoop_at, purge0)."""
    if block is None:
        block = _BLOCK_BYTES
    mode = None
    nopoop_present = False
    nopoop_at = {}
    purge0 = {}
    pending_nopoop = False
    lineno = 0
    buf = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(block)
            if not chunk:
                break
            buf += chunk
            nl = buf.rfind(b"\n")
            if nl < 0:
                continue
            data = buf[:nl + 1]
            buf = buf[nl + 1:]
            start = lineno
            for i, raw in enumerate(data.split(b"\n")[:-1]):
                lineno = start + i + 1
                if not raw:
                    continue
                s = raw.strip()
                if s.startswith(b";"):
                    # A comment: the slicer often echoes its start G-code in
                    # the config block. Honour the echoed command too, but do
                    # not treat a _NOPOOP mention in a comment as a signal.
                    if var and b"SAVE_VARIABLE" in s and var.encode() in s:
                        text = raw.decode("utf-8", "replace")
                        v = _mode_value(text, var)
                        if v is not None:
                            mode = v
                    continue
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                if b"_NOPOOP" in s:
                    nopoop_present = True
                    # _NOPOOP itself is a macro call, not the T<n>; the flag
                    # applies to the NEXT T<n> line.
                    if _tool_change(text.strip()) is None:
                        pending_nopoop = True
                        continue
                v = _mode_value(text, var)
                if v is not None:
                    mode = v
                    continue
                code = text.split(";", 1)[0].strip()
                tool = _tool_change(code)
                if tool is None:
                    continue
                if pending_nopoop:
                    nopoop_at[lineno] = True
                    pending_nopoop = False
                if re.search(r"\bPURGE\s*=\s*0\b", code):
                    purge0[lineno] = True
    return mode, nopoop_present, nopoop_at, purge0


def _is_no_purge(lineno, idx, mode, nopoop_at, purge0):
    """Whether the swap at lineno (idx = 1-based order) skips the box purge,
    reproducing ifs.py's _swap_purges() priority EXACTLY:

      1. the FIRST tool load of the print (ifs.py first_swap_pending): it
         purges in full UNLESS the mode says the slicer purges (0/2) AND the
         swap carries no PURGE= of its own -- then it only primes. Note: a
         PURGE=0 on that first swap does NOT make it no-purge (the kernel's
         first branch returns True whenever PURGE= was given);
      2. an explicit PURGE=0 on the swap line, or a _NOPOOP-marked change
         (bambufy-compat writes PURGE=0 for that one change): no box purge;
      3. otherwise the save variable (mode): 0/2 = the slicer purges -> no box
         purge; anything else, or no mechanism at all, -> the box purges.
    """
    # Source of truth: kiln-os klipper/extras/ifs.py IFS._swap_purges()
    # (~line 3427). Keep this in sync with the kernel; see REFERENCE-ifs.md.
    purge_given = bool(purge0.get(lineno) or nopoop_at.get(lineno))
    slicer = mode in SLICER_MODES if mode is not None else False
    if idx == 1:
        # First load: purges unless the mode is the slicer's and no PURGE= was
        # given (nopoop's first_swap_pending branch).
        return slicer and not purge_given
    if purge_given:
        return True
    if mode is None:
        return False
    return slicer


# ---------------------------------------------------------------------------
# G-code scanning: find the T<n> tool changes
# ---------------------------------------------------------------------------

def _tool_change(code):
    """The tool number from 'T<digits>' at the start of the line, or None (the
    equivalent of ^T(digits) with a word boundary), without a regex."""
    if not code or code[0] != "T":
        return None
    n = len(code)
    k = 1
    while k < n and code[k].isdigit():
        k += 1
    if k == 1:
        return None
    if k < n and (code[k].isalnum() or code[k] == "_"):
        return None
    return int(code[1:k])


def _scan(iterable):
    """Parse G-code lines: tool changes only. iterable yields pairs
    (lineno, raw). Returns a list of changes, each a tuple
    (old, new, None, None, None, None, lineno): old/new are the T tools,
    lineno is the 1-based line number of the T<N> line (to insert the marker
    after it). A change is a T<N> line different from the active tool; the
    first T line only sets the tool. Moves/layers/polygons are not parsed:
    analyze_file uses only old/new/lineno, and parsing G-code lines is the main
    cost on large files."""
    changes = []
    active = None
    for lineno, raw in iterable:
        line = raw.rstrip("\r\n")
        if not line:
            continue
        c0 = line[0]
        if c0 == ";":
            continue
        if c0 != "T" and c0 not in " \t":
            continue                   # a non-T line is not parsed at all
        h = line.find(";")
        code = (line[:h] if h >= 0 else line).strip()
        if not code or code[0] != "T":
            continue
        tool = _tool_change(code)
        if tool is None:
            continue
        if active is None:
            active = tool              # the initial tool: nothing to swap
        elif tool != active:
            changes.append((active, tool, None, None, None, None, lineno))
            active = tool
    return changes


def _scan_block(path, block=None):
    """Block-wise scan for tool changes: byte-for-byte equivalent to
    _scan(line-by-line), but the heavy part (splitting into lines, discarding
    non-candidates) is done by C. A per-line pass over 1.5M lines in Python was
    the main cost of stage 2 on 40 MB (full priority -> a load peak); block-wise
    it is a fraction of a second, memory O(block).

    Line numbers are counted by '\\n' -- EXACTLY like _rewrite_markers, so the
    swap lineno values match the marker insertion points (otherwise the marker
    would go in the wrong place). We decode only candidate lines (starting with
    'T', ' ' or '\\t')."""
    if block is None:
        block = _BLOCK_BYTES
    changes = []
    active = None
    lineno = 0
    buf = b""
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(block)
            if not chunk:
                break
            buf += chunk
            nl = buf.rfind(b"\n")
            if nl < 0:
                continue
            data = buf[:nl + 1]
            buf = buf[nl + 1:]
            start = lineno
            for i, raw in enumerate(data.split(b"\n")[:-1]):
                lineno = start + i + 1
                if not raw:
                    continue
                c0 = raw[0]
                if c0 == 0x3B:                     # ';' -- a comment
                    continue
                if c0 != 0x54 and c0 not in (0x20, 0x09):   # 'T', ' ', '\t'
                    continue                       # a non-T line is not parsed
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                h = line.find(";")
                code = (line[:h] if h >= 0 else line).strip()
                if not code or code[0] != "T":
                    continue
                tool = _tool_change(code)
                if tool is None:
                    continue
                if active is None:
                    active = tool                 # the starting filament
                elif tool != active:
                    changes.append((active, tool, None, None, None, None,
                                    lineno))
                    active = tool
        if buf:                                    # tail without a trailing '\n'
            lineno += 1
            raw = buf
            c0 = raw[0]
            if not (c0 == 0x3B or (c0 != 0x54 and c0 not in (0x20, 0x09))):
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                h = line.find(";")
                code = (line[:h] if h >= 0 else line).strip()
                if code and code[0] == "T":
                    tool = _tool_change(code)
                    if tool is not None:
                        if active is None:
                            active = tool
                        elif tool != active:
                            changes.append((active, tool, None, None, None,
                                            None, lineno))
                            active = tool
    return changes


def scan_changes(path):
    """Parse the file by path; see _scan_block (T changes only)."""
    return _scan_block(path)


# ---------------------------------------------------------------------------
# Marker insertion (idempotent, block-wise)
# ---------------------------------------------------------------------------

# The byte version of the marker: insertion is done in binary mode (no
# decode/encode on each of the millions of lines -- faster on large files).
MARKER_RE_B = re.compile(rb"ESTIMATOR_ADD_TIME.*" + TAG.encode())
MARKER_FMT_B = b"; ESTIMATOR_ADD_TIME %.2f " + TAG.encode() + b"\n"

# Old KILN_OVERHEAD markers are removed in WHOLE BLOCKS by C (re.MULTILINE
# .finditer), and insertions are counted by offsets. A per-line pass over 1.5M
# lines in Python + an `in` test on each line cost ~8 s on 40 MB; the block
# processing is a fraction of a second (measured on the printer: 23.2 s -> 7.3 s
# on a 42 MB file).
_DROP_RE_B = re.compile(rb"^;\s*ESTIMATOR_ADD_TIME\s+[\d.]+\s+"
                        + TAG.encode() + rb"\s*$")
_DROP_RE_M_B = re.compile(rb"^[ \t]*;[ \t]*ESTIMATOR_ADD_TIME[ \t]+[\d.]+[ \t]+"
                          + TAG.encode() + rb"[ \t]*\r?\n", re.M)
_BLOCK_BYTES = 1 << 20


def _is_drop_marker(raw):
    """Whether the line is a previous KILN_OVERHEAD marker (compared as in the
    per-line code: strip() + ^...$)."""
    return _DROP_RE_B.match(raw.strip()) is not None


def _emit(w, data, a, b, normalize):
    seg = data[a:b]
    if normalize:
        seg = seg.replace(b"\r\n", b"\n")
    w.write(seg)


def _rewrite_markers(src, dst, points, fmt, normalize=False, block=_BLOCK_BYTES):
    """Block-wise rewrite: removes previous markers and inserts fmt % seconds
    right after each line in points (lineno -> seconds). Byte-for-byte
    equivalent to the per-line implementation (see tests/test_rewrite_equiv.py),
    but the heavy work is done by C: finditer over a block for removal,
    count/find for offsets. Memory O(block). Returns the number of inserted
    markers."""
    targets = sorted(points)
    n = len(targets)
    ti = 0
    lineno = 0
    buf = b""
    written = 0
    with open(src, "rb") as r, open(dst, "wb") as w:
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
            first = lineno + 1
            last = first + data.count(b"\n") - 1

            events = []                       # (offset, kind, payload)
            for m in _DROP_RE_M_B.finditer(data):
                events.append((m.start(), 0, None))   # drop start
                events.append((m.end(), 1, None))     # drop end
            while ti < n and targets[ti] < first:
                ti += 1
            tpos = 0
            tcur = first
            j = ti
            while j < n and targets[j] <= last:
                t = targets[j]
                while tcur <= t:
                    tpos = data.find(b"\n", tpos) + 1
                    tcur += 1
                events.append((tpos, 2, points[t]))
                j += 1

            # on equal offset: drop-end, insert, drop-start
            rank = {1: 0, 2: 1, 0: 2}
            events.sort(key=lambda e: (e[0], rank[e[1]]))
            cur = 0
            in_drop = False
            for off, kind, val in events:
                if kind == 0:                 # start of a removed marker
                    if not in_drop:
                        _emit(w, data, cur, off, normalize)
                        in_drop = True
                    cur = off
                elif kind == 1:               # end of a removed marker
                    if in_drop:
                        in_drop = False
                        cur = off
                else:                         # insertion
                    ls = data.rfind(b"\n", 0, off - 1) + 1
                    if not _is_drop_marker(data[ls:off]):
                        if not in_drop:
                            _emit(w, data, cur, off, normalize)
                            w.write(fmt % val)
                            written += 1
                    cur = off
            if not in_drop:
                _emit(w, data, cur, len(data), normalize)
            lineno = last
        if buf:
            lineno += 1
            raw = buf
            if not _is_drop_marker(raw):
                line = raw.rstrip(b"\r\n") if normalize else raw
                w.write(line)
                if normalize or not raw.endswith(b"\n"):
                    w.write(b"\n")
                if lineno in points:
                    w.write(fmt % points[lineno])
                    written += 1
    return written


def inject_markers(path, per_swap, log=print):
    """Insert '; ESTIMATOR_ADD_TIME <sec> KILN_OVERHEAD' after each swap's
    T<n> line. Old KILN_OVERHEAD markers are removed (idempotent), the file
    is written atomically. Returns the number of markers written."""
    points = {s["lineno"]: s["seconds"] for s in per_swap}
    tmp = "%s.calib.%d.tmp" % (path, os.getpid())
    written = _rewrite_markers(path, tmp, points, MARKER_FMT_B)
    os.replace(tmp, path)
    return written


# ---------------------------------------------------------------------------
# Orchestration: price every swap from the calibration
# ---------------------------------------------------------------------------

def analyze_file(path, meta=None, ifs_py=DEFAULT_IFS_PY, calib_path=None,
                 threshold=DEFAULT_PURGE_THRESHOLD, log=print, purge_var="auto"):
    """Analyze a G-code: find T<n> swaps (the first T<n> is the starting
    filament, not a swap), classify each by flush_volume rounds and price it
    from the calibration for the file's filament type.

    meta -- stage 1's read_meta(path) dict (types/colors/...). When None it is
    read here, so the tail is still read only once per run (stage 1 otherwise
    passes it in).

    purge_var -- the save variable that carries the no-purge mode (nopoop /
    zmod-compat / bambufy-compat): the name from [ifs] purge_mode_variable.
    "auto" reads it from Moonraker; None disables the no-purge detection (the
    printer has no mechanism, so every swap purges); a string forces that name.

    Returns {type, types, distinct_types, n_filaments, calibrated, colors,
    changes, per_swap:[...], swaps, declared, warn, purge_mode, no_purge}.
      swaps==0 -> single-colour (klipper_estimator only, no markers).
      n_filaments -- number of distinct tools used in the body (1 when there
      is no swap). distinct_types -- the file's non-empty filament types,
      normalized and de-duplicated (the "variant B/C" test of the spec).
      purge_mode -- the SAVE_VARIABLE value seen in the file (0/2 = the
      slicer purges), or None. no_purge -- the swaps priced no_purge.
    """
    s1 = _stage1_module()
    if meta is None:
        meta = s1.read_meta(path)
    types = meta.get("types") or []
    colors = meta.get("colors") or []
    alg = load_algorithm(ifs_py)
    ftype = s1.norm_type(types[0]) if types else ""
    distinct = sorted({t for t in (s1.norm_type(x) for x in types) if t})
    changes = scan_changes(path)
    tools = set()
    for ch in changes:
        tools.add(ch[0])
        tools.add(ch[1])
    n_filaments = len(tools) if tools else 1
    times_map, calibrated = s1.get_times(ftype, calib_path)
    # The no-purge mode (nopoop / zmod-compat / bambufy-compat). The printer
    # must have the mechanism on ([ifs] purge_mode_variable); its name is what
    # the file's SAVE_VARIABLE uses. A printer without it always purges.
    if purge_var == "auto":
        purge_var = purge_mode_variable()
    mode, nopoop_present, nopoop_at, purge0 = \
        _scan_purge_signals(path, var=purge_var)
    if not purge_var:
        mode = None            # no mechanism: ignore the file's save variable
    per_swap = []
    n_no_purge = 0
    for idx, ch in enumerate(changes):
        told, tnew = ch[0], ch[1]
        lineno = ch[-1]
        c_old = colors[told] if (told is not None and 0 <= told < len(colors)) \
            else None
        c_new = colors[tnew] if (tnew is not None and 0 <= tnew < len(colors)) \
            else None
        no_purge = _is_no_purge(lineno, idx + 1, mode, nopoop_at, purge0)
        if no_purge:
            rounds, vol = 0, None
            sec = times_map["no_purge"]
            n_no_purge += 1
        else:
            rounds, vol = classify_rounds(alg, c_old, c_new, threshold)
            sec = times_map["dark_to_light"] if rounds == 2 \
                else times_map["light_to_dark"]
        per_swap.append({"idx": idx + 1, "lineno": lineno, "rounds": rounds,
                         "vol": vol, "seconds": sec, "no_purge": no_purge,
                         "from": c_old, "to": c_new})
    warn = None
    if changes and not calibrated:
        warn = ("no calibration for type '%s' -- using the default time"
                % (ftype or "?"))
    return {"type": ftype, "types": types, "distinct_types": distinct,
            "n_filaments": n_filaments, "calibrated": calibrated,
            "colors": colors, "swaps": len(changes), "per_swap": per_swap,
            "declared": meta.get("swaps"), "warn": warn,
            "purge_mode": mode, "no_purge": n_no_purge}


def cmd_analyze(path, ifs_py, do_inject, calib_path, log=print):
    """analyze + optional marker injection. Returns the analyze dict."""
    res = analyze_file(path, ifs_py=ifs_py, calib_path=calib_path, log=log)
    log("Filament type: %s%s" % (res["type"] or "not specified",
                                 "" if res["calibrated"]
                                 else " (NOT calibrated)"))
    if res["colors"]:
        log("Colours from the file: %s" % ";".join(res["colors"]))
    if res["purge_mode"] is not None:
        log("No-purge mode from the file (use_trash_on_print=%s): %d of %d "
            "swaps without a box purge." % (res["purge_mode"],
                                            res["no_purge"], res["swaps"]))
    if res["swaps"] == 0:
        log("Single-colour print: no T<> swaps, markers not needed "
            "(klipper_estimator only).")
        return res
    for s in res["per_swap"]:
        if s.get("no_purge"):
            log("  swap %d (line %d): %s -> %s, NO PURGE, %.2f s%s"
                % (s["idx"], s["lineno"], s["from"] or "?", s["to"] or "?",
                   s["seconds"], " +first" if s["idx"] == 1 else ""))
        else:
            log("  swap %d (line %d): %s -> %s, rounds %d (vol=%s), %.2f s%s"
                % (s["idx"], s["lineno"], s["from"] or "?", s["to"] or "?",
                   s["rounds"], ("%.0f" % s["vol"]) if s["vol"] is not None
                   else "n/a", s["seconds"],
                   " +first" if s["idx"] == 1 else ""))
    if res["warn"]:
        log("WARNING: " + res["warn"])
    if do_inject:
        n = inject_markers(path, res["per_swap"], log=log)
        log("Markers inserted: %d (%s)" % (n, path))
    return res


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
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
        print("ERROR: file not found: %s" % a.gcode, file=sys.stderr)
        return 2
    try:
        cmd_analyze(a.gcode, a.ifs_py, a.inject, a.calibration)
    except Exception as e:  # noqa: BLE001
        print("ERROR analysing: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
