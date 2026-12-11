#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""analyze_file.py -- stage 1: read the G-code's metadata in one tail pass.

The file-analysis side of the plugin is split by stage (spec
plugin-analiz-faila-spec.md, "файл = этап"):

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

# Версия модуля: её читает обёртка (print_estimator.py) и пишет в маркер
# "; Processed by ifs_estimator <версия>" в конце файла после пересчёта.
__version__ = "0.3.0"

# Метаданные слайсера и маркер "уже обработан" лежат в ХВОСТЕ файла.
_META_TAIL_BYTES = int(os.environ.get("KILN_META_TAIL_BYTES", "8000000"))
_META_BLOCK = int(os.environ.get("KILN_META_BLOCK", "65536"))
# Хвост читаем ВОЗРАСТАЮЩИМИ окнами: блок слайсера и маркер лежат в последних
# десятках КБ, поэтому первого окна обычно хватает. Как только окно накрыло
# якорь CONFIG_BLOCK_START -- дальше читать нечего (блок, трейлер и метка все
# между якорем и EOF). Без CONFIG_BLOCK доходим до полного _META_TAIL_BYTES.
_META_WINDOWS = (65536, 262144, 1048576, _META_TAIL_BYTES)
_ANCHOR = "CONFIG_BLOCK_START"

# Маркер "файл уже пересчитан": наш и настоящего эстиматора.
TAIL_BYTES = int(os.environ.get("KILN_TAIL_BYTES", "65536"))
DONE_MARKER_RE = re.compile(r"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
KLIPPER_DONE_RE = re.compile(r"^;\s*Processed by klipper_estimator\b")

FIL_TYPE_RE = re.compile(r"^\s*;\s*filament_type\s*=\s*(.+?)\s*$", re.I)
_COLOUR_RE = re.compile(r"^\s*;\s*filament_colour\s*=\s*(.*)$", re.I)

# Слайсер пишет '; total filament change = N' (и '; total toolchanges = N')
# только когда смен больше нуля -- это точное число смен, полный проход файла
# для их подсчёта НЕ нужен (сверено на 41.8 МБ файле: 412 == 412).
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


_NEED_MORE = object()   # _iter_tail_lines: окно не дошло до начала файла


def _iter_tail_lines(path, nbytes=None, block=None):
    """Лениво выдаёт строки хвоста (последние nbytes байт) от начала хвоста к
    концу, читая файл блоками по block байт. Память O(block + длина строки).
    Если хвост начат не с начала файла, первая (возможно обрезанная) строка
    отбрасывается. Последним элементом выдаёт _NEED_MORE, если окно не дошло
    до начала файла (тогда хвост может быть шире и нужен вызов с большим
    nbytes)."""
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
        drop = start > 0          # первая строка хвоста может быть обрезана
        buf = b""
        pos = 0                   # индекс в buf (без пересоздания буфера)
        while True:
            chunk = fh.read(block)
            if not chunk:
                break
            if pos:
                buf = buf[pos:]   # сдвиг один раз на блок, а не на строку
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
    """Разбирает хвост шириной nbytes. Возвращает (meta, need_more, anchor):
      meta      -- dict как в read_meta;
      need_more -- True, если окно не дошло до начала файла (нужен шире);
      anchor    -- True, если встретился CONFIG_BLOCK_START (весь блок и метка
                   после него уже в окне -- шире не нужно)."""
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
    """ОДИН логический проход по хвосту: всё, что нужно этапам 1-2.

    Возвращает dict:
      types       -- список типов филамента по инструментам T<n> (или [])
      colors      -- список цветов '#RRGGBB' по инструментам T<n> (или [])
      swaps       -- заявленное слайсером число смен (int) или None
      processed   -- True, если в хвосте метка klipper_estimator/ifs_estimator
      version     -- версия из метки ifs_estimator, иначе None

    Хвост читаем ВОЗРАСТАЮЩИМИ окнами (_META_WINDOWS). Блок слайсера и метка
    лежат в последних десятках КБ, поэтому обычно хватает первого окна 64 КБ
    (0.04 с вместо ~4.6 с на полных 8 МБ). Расширяем окно только пока не
    накрыли якорь CONFIG_BLOCK_START (за ним уже весь блок и метка) и пока не
    дошли до начала файла; файлы без CONFIG_BLOCK читаются вплоть до
    _META_TAIL_BYTES, как и раньше."""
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
    """True, если в хвосте файла есть метка klipper_estimator ИЛИ
    ifs_estimator -- файл уже оценивался (этап 1.2 ТЗ)."""
    return read_meta(path)["processed"]


def processed_version(path):
    """Версия из маркера '; Processed by ifs_estimator <v>' в хвосте файла,
    иначе None."""
    return read_meta(path)["version"]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("gcode", nargs="?", help="G-code to read")
    a = p.parse_args(argv)
    if not a.gcode or not os.path.isfile(a.gcode):
        print("ОШИБКА: файл не найден: %s" % a.gcode, file=sys.stderr)
        return 2
    meta = read_meta(a.gcode)
    print("types=%r colors=%r swaps=%r processed=%r version=%r"
          % (meta["types"], meta["colors"], meta["swaps"],
             meta["processed"], meta["version"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
