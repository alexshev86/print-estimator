#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""analyze_file.py -- stage 1: read the G-code's metadata in one tail pass.

The file-analysis side of the plugin is split by stage (spec
plugin-analiz-faila-spec.md, "file = stage"):

  * analyze_file.py    (this file) -- stage 1: the tail of the file
    (filament types/colours, the "already processed" marker, the slicer's
    declared swap count) plus the bridge to the calibration store. ONE pass
    over the tail yields everything the later stages need, so stage 2 never
    reads the tail again.
  * ifs-swap-time.py   -- stage 2: scan the body for T<n> swaps, classify
    each by the real flush_volume formula and price it from the calibration;
    insert the "; ESTIMATOR_ADD_TIME <sec> KILN_OVERHEAD" markers.
  * print_estimator.py -- the wrapper (driver + Fluidd windows), stages 3-4.
  * ifs_calibration.py -- the calibration store and measurement (unchanged).

Slicers put their metadata in the TAIL of the file: OrcaSlicer 2.5 writes a
CONFIG_BLOCK (filament_type, filament_colour, total filament change, ...)
after the body. We therefore read only a small tail, streaming it in
_META_BLOCK-sized blocks: the whole tail is never held in memory (memory
O(block), not O(tail size)). The older variant (fh.read()+splitlines()) built
a list of hundreds of thousands of str -- on files of hundreds of MB that is
critical with 238 MB RAM.

The tail is read in GROWING windows (_META_WINDOWS): the block lives in the
last few tens of KB, so a small window already yields everything. As soon as
the window contains the CONFIG_BLOCK_START anchor we stop -- the block, the
trailer and the "already processed" marker (always the last line) all sit
between that anchor and EOF. Only files WITHOUT a CONFIG_BLOCK fall back to
the full _META_TAIL_BYTES.

The "already processed" marker (both klipper_estimator's and ours) is also in
the tail, so the same pass reports it. The calibration times themselves are
NOT read here beyond what get_times() returns; this module only bridges to
ifs_calibration.py so stage 2 does not have to know how to load it.

CLI (on the printer):
    python3 analyze_file.py <file.gcode>
"""
import argparse
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# The module version: the wrapper (print_estimator.py) reads it and writes it
# into the marker "; Processed by ifs_estimator <version>" at the end of the
# file after the re-estimate.
__version__ = "1.0.0"

# The slicer metadata and the "already processed" marker sit in the file TAIL.
_META_TAIL_BYTES = int(os.environ.get("KILN_META_TAIL_BYTES", "8000000"))
_META_BLOCK = int(os.environ.get("KILN_META_BLOCK", "65536"))
# The tail is read in GROWING windows: the slicer block and the marker sit in
# the last few tens of KB, so the first window is usually enough. As soon as
# the window covers the CONFIG_BLOCK_START anchor there is nothing more to read
# (the block, the trailer and the marker all sit between the anchor and EOF).
# Without CONFIG_BLOCK we go all the way to the full _META_TAIL_BYTES.
_META_WINDOWS = (65536, 262144, 1048576, _META_TAIL_BYTES)
_ANCHOR = "CONFIG_BLOCK_START"

# The "file already re-estimated" marker: ours and the real estimator's.
TAIL_BYTES = int(os.environ.get("KILN_TAIL_BYTES", "65536"))
DONE_MARKER_RE = re.compile(r"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
KLIPPER_DONE_RE = re.compile(r"^;\s*Processed by klipper_estimator\b")

FIL_TYPE_RE = re.compile(r"^\s*;\s*filament_type\s*=\s*(.+?)\s*$", re.I)
_COLOUR_RE = re.compile(r"^\s*;\s*filament_colour\s*=\s*(.*)$", re.I)

# The slicer writes '; total filament change = N' (and '; total toolchanges =
# N') only when the swap count is above zero -- this is the exact number of
# swaps, and a full pass over the file is NOT needed to count them (verified on
# a 41.8 MB file: 412 == 412).
_DECL_RE = re.compile(r"^\s*;\s*total filament change\s*=\s*(\d+)\s*$", re.I)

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
            raise RuntimeError("ifs_calibration.py not found: %s" % _CALIB_PATH)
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


_NEED_MORE = object()   # _iter_tail_lines: the window did not reach the file start


def _iter_tail_lines(path, nbytes=None, block=None):
    """Lazily yields the tail lines (the last nbytes bytes) from the tail start
    to the end, reading the file in blocks of block bytes. Memory O(block + line
    length). If the tail does not start at the file start, the first (possibly
    truncated) line is dropped. As its last element it yields _NEED_MORE if the
    window did not reach the file start (then the tail may be wider and a call
    with a larger nbytes is needed)."""
    if nbytes is None:
        nbytes = _META_TAIL_BYTES
    if block is None:
        block = _META_BLOCK
    try:
        size = os.path.getsize(path)
        fh = open(path, "rb")
    except OSError:
        return
    with fh:
        start = size - nbytes if size > nbytes else 0
        fh.seek(start)
        drop = start > 0          # the first tail line may be truncated
        buf = b""
        pos = 0                   # index into buf (without rebuilding the buffer)
        while True:
            chunk = fh.read(block)
            if not chunk:
                break
            if pos:
                buf = buf[pos:]   # shift once per block, not per line
                pos = 0
            buf += chunk
            while True:
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    break
                line = buf[pos:nl]
                pos = nl + 1
                if drop:
                    drop = False
                    continue
                yield line.decode("utf-8", "replace")
        if pos < len(buf) and not drop:
            yield buf[pos:].decode("utf-8", "replace")
        if start > 0:
            yield _NEED_MORE


def _parse_tail(path, nbytes):
    """Parses the tail nbytes wide. Returns (meta, need_more, anchor):
      meta      -- dict as in read_meta;
      need_more -- True if the window did not reach the file start (wider needed);
      anchor    -- True if CONFIG_BLOCK_START was seen (the whole block and the
                   marker after it are already in the window -- wider not needed)."""
    types = []
    colors = []
    swaps = None
    processed = False
    version = None
    need_more = False
    anchor = False
    for line in _iter_tail_lines(path, nbytes):
        if line is _NEED_MORE:
            need_more = True
            break
        s = line.strip()
        if _ANCHOR in line:
            anchor = True
        if not types and "filament_type" in line:
            m = FIL_TYPE_RE.match(line)
            if m:
                types = [t.strip() for t in m.group(1).split(";")]
        if not colors and "filament_colour" in line:
            m = _COLOUR_RE.match(line)
            if m:
                colors = [c.strip().strip('"')
                          for c in m.group(1).split(";")]
        if swaps is None and "total filament change" in line:
            m = _DECL_RE.match(line)
            if m:
                swaps = int(m.group(1))
        if not processed:
            m = DONE_MARKER_RE.match(s)
            if m:
                processed = True
                version = m.group(1)
            elif KLIPPER_DONE_RE.match(s):
                processed = True
        if types and colors and swaps is not None and processed:
            break
    meta = {"types": types, "colors": colors, "swaps": swaps,
            "processed": processed, "version": version}
    return meta, need_more, anchor


def read_meta(path):
    """ONE logical pass over the tail: everything stages 1-2 need.

    Returns a dict:
      types       -- list of filament types per tool T<n> (or [])
      colors      -- list of colours '#RRGGBB' per tool T<n> (or [])
      swaps       -- the swap count declared by the slicer (int) or None
      processed   -- True if the tail has a klipper_estimator/ifs_estimator mark
      version     -- the version from the ifs_estimator mark, else None

    The tail is read in GROWING windows (_META_WINDOWS). The slicer block and
    the marker sit in the last few tens of KB, so the first 64 KB window is
    usually enough (0.04 s instead of ~4.6 s on the full 8 MB). We widen the
    window only while the CONFIG_BLOCK_START anchor is not covered (the whole
    block and the marker are behind it) and while the file start is not reached;
    files without CONFIG_BLOCK are read up to _META_TAIL_BYTES, as before."""
    meta = None
    for nbytes in _META_WINDOWS:
        meta, need_more, anchor = _parse_tail(path, nbytes)
        if anchor or not need_more or nbytes >= _META_TAIL_BYTES:
            break
    if meta is None:
        meta = {"types": [], "colors": [], "swaps": None,
                "processed": False, "version": None}
    return meta


def already_processed(path):
    """True if the file tail has a klipper_estimator OR ifs_estimator mark --
    the file has already been estimated (stage 1.2 of the spec)."""
    return read_meta(path)["processed"]


def processed_version(path):
    """The version from the marker '; Processed by ifs_estimator <v>' in the
    file tail, else None."""
    return read_meta(path)["version"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("gcode", nargs="?", help="G-code to read")
    a = p.parse_args(argv)
    if not a.gcode or not os.path.isfile(a.gcode):
        print("ERROR: file not found: %s" % a.gcode, file=sys.stderr)
        return 2
    meta = read_meta(a.gcode)
    print("types=%r colors=%r swaps=%r processed=%r version=%r"
          % (meta["types"], meta["colors"], meta["swaps"],
             meta["processed"], meta["version"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
