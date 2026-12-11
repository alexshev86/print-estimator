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


# Слайсеры кладут метаданные в ХВОСТ файла: OrcaSlicer 2.5 пишет CONFIG_BLOCK
# (filament_type, filament_colour) в самый конец, после тела. Тип и цвет ищем
# только в последних _META_TAIL_BYTES байтах, читая ПОТОКОВО блоками по
# _META_BLOCK байт: весь хвост в память не поднимается (память O(блок), а не
# O(размер хвоста)). Прежний вариант (fh.read()+splitlines()) строил список из
# сотен тысяч str -- на файлах в сотни МБ это критично при 238 МБ RAM.
_META_TAIL_BYTES = int(os.environ.get("KILN_META_TAIL_BYTES", "8000000"))
_META_BLOCK = int(os.environ.get("KILN_META_BLOCK", "65536"))
_COLOUR_RE = re.compile(r"^\s*;\s*filament_colour\s*=\s*(.*)$", re.I)


def _iter_tail_lines(path, nbytes=None, block=None):
    """Лениво выдаёт строки хвоста (последние nbytes байт) от начала хвоста к
    концу, читая файл блоками по block байт. Память O(block + длина строки).
    Если хвост начат не с начала файла, первая (возможно обрезанная) строка
    отбрасывается."""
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


def parse_file_types(path, limit=200000):
    """Filament types per tool from '; filament_type = A;B' in the file's tail
    (limit kept for call compatibility, unused)."""
    types = []
    for line in _iter_tail_lines(path):
        if "filament_type" not in line:
            continue
        m = FIL_TYPE_RE.match(line)
        if m:
            types = [t.strip() for t in m.group(1).split(";")]
    return types


def parse_meta(path, nbytes=None):
    """(types, colors) из ХВОСТА файла за ОДИН проход: filament_type и
    filament_colour. Прежний анализ читал хвост дважды (типы + цвета) --
    двойная работа. Останавливаемся, как только найдено и то, и другое."""
    types = []
    colors = []
    for line in _iter_tail_lines(path, nbytes):
        if not types and "filament_type" in line:
            m = FIL_TYPE_RE.match(line)
            if m:
                types = [t.strip() for t in m.group(1).split(";")]
        if not colors and "filament_colour" in line:
            m = _COLOUR_RE.match(line)
            if m:
                colors = [c.strip().strip('"')
                          for c in m.group(1).split(";")]
        if types and colors:
            break
    return types, colors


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
    types, colors = parse_meta(path)
    ftype = norm_type(types[0]) if types else ""
    distinct = sorted({t for t in (norm_type(x) for x in types) if t})
    changes, _decl, _obj = mod.scan_changes(path, coords=False)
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


# Байтовая версия маркера: вставка идёт в бинарном режиме (без decode/encode
# на каждой из миллионов строк -- быстрее на больших файлах).
MARKER_RE_B = re.compile(rb"ESTIMATOR_ADD_TIME.*" + TAG.encode())
MARKER_FMT_B = b"; ESTIMATOR_ADD_TIME %.2f " + TAG.encode() + b"\n"

# Старые маркеры KILN_OVERHEAD убираем ЦЕЛЫМИ БЛОКАМИ силами C (re.MULTILINE
# .finditer), а вставки считаем по смещениям. Построчный обход 1.5 млн строк
# Python + `in`-тест на каждой строке стоил ~8 с на 40 МБ; блочная обработка --
# доли секунды (замер на принтере: 23.2 с -> 7.3 с на файле 42 МБ).
_DROP_RE_B = re.compile(rb"^;\s*ESTIMATOR_ADD_TIME\s+[\d.]+\s+"
                        + TAG.encode() + rb"\s*$")
_DROP_RE_M_B = re.compile(rb"^[ \t]*;[ \t]*ESTIMATOR_ADD_TIME[ \t]+[\d.]+[ \t]+"
                          + TAG.encode() + rb"[ \t]*\r?\n", re.M)
_BLOCK_BYTES = 1 << 20


def _is_drop_marker(raw):
    """Строка -- прежний маркер KILN_OVERHEAD (сравнение как в построчном
    коде: strip() + ^...$)."""
    return _DROP_RE_B.match(raw.strip()) is not None


def _emit(w, data, a, b, normalize):
    seg = data[a:b]
    if normalize:
        seg = seg.replace(b"\r\n", b"\n")
    w.write(seg)


def _rewrite_markers(src, dst, points, fmt, normalize=False, block=_BLOCK_BYTES):
    """Блочная перезапись: удаляет прежние маркеры и вставляет fmt % seconds
    сразу после каждой строки из points (lineno -> seconds). Побайтово
    эквивалентна построчной реализации (см. tests/proto_rewrite.py), но тяжёлую
    работу делает C: finditer по блоку для удаления, count/find для смещений.
    Память O(block). Возвращает число вставленных маркеров."""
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

            # при равном offset: drop-end, insert, drop-start
            rank = {1: 0, 2: 1, 0: 2}
            events.sort(key=lambda e: (e[0], rank[e[1]]))
            cur = 0
            in_drop = False
            for off, kind, val in events:
                if kind == 0:                 # начало удаляемого маркера
                    if not in_drop:
                        _emit(w, data, cur, off, normalize)
                        in_drop = True
                    cur = off
                elif kind == 1:               # конец удаляемого маркера
                    if in_drop:
                        in_drop = False
                        cur = off
                else:                         # вставка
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
