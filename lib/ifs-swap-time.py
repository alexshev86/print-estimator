#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs-swap-time.py -- stage 2: price a G-code's IFS swaps and inject markers.

The file-analysis side of the plugin is split by stage (spec
plugin-analiz-faila-spec.md, "файл = этап"):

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

The tail (types/colours) comes from stage 1 -- analyze_file.read_meta -- so
the tail is read exactly once per run. The SECONDS come from the calibration,
never from a simulation (the old ifs-swap-time.py simulator was removed).

CLI (on the printer):
    python3 ifs-swap-time.py <file.gcode> [--inject]
"""
import argparse
import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# Версия модуля: её читает обёртка (print_estimator.py) и пишет в маркер
# "; Processed by ifs_estimator <версия>" в конце файла после пересчёта.
__version__ = "0.4.0"

# Этап 1 (analyze_file.py): отдаёт типы/цвета/метку из хвоста за один проход.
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

# Extra seconds added to the file's FIRST swap when injecting markers: the
# measured first swap runs longer (needs more tests, provisional value).
FIRST_SWAP_EXTRA = float(os.environ.get("KILN_FIRST_SWAP_EXTRA", "8.47"))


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
            raise RuntimeError("analyze_file.py не найден (искал: %s)"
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
# G-code scanning: find the T<n> tool changes
# ---------------------------------------------------------------------------

def _tool_change(code):
    """Номер инструмента из 'T<digits>' в начале строки или None (эквивалент
    ^T(цифры) с границей слова), без регекспа."""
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
    """Разбор строк G-кода: только смены инструмента. iterable выдаёт пары
    (lineno, raw). Возвращает список смен, каждая — кортеж
    (old, new, None, None, None, None, lineno): old/new — инструменты T,
    lineno — 1-индекс строки T<N> (для встраивания маркера после неё). Смена —
    это строка T<N>, отличная от активного инструмента; первая T-строка лишь
    задаёт инструмент. Движения/слои/полигоны не разбираются: analyze_file
    использует лишь old/new/lineno, а разбор G-строк -- главный расход на
    больших файлах."""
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
            continue                   # нет-T строку не разбираем вовсе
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
    """Блочный разбор смен инструмента: побайтово-эквивалентен _scan(построчно),
    но тяжёлую часть (разбиение на строки, отсев не-кандидатов) делает C.
    Построчный обход 1.5 млн строк Python был главным расходом этапа 2 на 40 МБ
    (полный приоритет -> пик нагрузки); блочно -- доли секунды, память O(block).

    Номера строк считаем по '\\n' -- РОВНО как _rewrite_markers, поэтому lineno
    смен совпадают с точками вставки маркеров (иначе маркер встал бы не туда).
    Декодируем только строки-кандидаты (начинаются с 'T', ' ' или '\\t')."""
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
                if c0 == 0x3B:                     # ';' -- комментарий
                    continue
                if c0 != 0x54 and c0 not in (0x20, 0x09):   # 'T', ' ', '\t'
                    continue                       # нет-T строку не разбираем
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                h = line.find(";")
                code = (line[:h] if h >= 0 else line).strip()
                if not code or code[0] != "T":
                    continue
                tool = _tool_change(code)
                if tool is None:
                    continue
                if active is None:
                    active = tool                 # стартовый филамент
                elif tool != active:
                    changes.append((active, tool, None, None, None, None,
                                    lineno))
                    active = tool
        if buf:                                    # хвост без завершающего '\n'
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
    """Разбор файла по пути; см. _scan_block (только смены T)."""
    return _scan_block(path)


# ---------------------------------------------------------------------------
# Marker insertion (idempotent, block-wise)
# ---------------------------------------------------------------------------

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
    эквивалентна построчной реализации (см. tests/test_rewrite_equiv.py), но
    тяжёлую работу делает C: finditer по блоку для удаления, count/find для
    смещений. Память O(block). Возвращает число вставленных маркеров."""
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


# ---------------------------------------------------------------------------
# Orchestration: price every swap from the calibration
# ---------------------------------------------------------------------------

def analyze_file(path, meta=None, ifs_py=DEFAULT_IFS_PY, calib_path=None,
                 threshold=DEFAULT_PURGE_THRESHOLD, log=print):
    """Analyze a G-code: find T<n> swaps (the first T<n> is the starting
    filament, not a swap), classify each by flush_volume rounds and price it
    from the calibration for the file's filament type.

    meta -- stage 1's read_meta(path) dict (types/colors/...). When None it is
    read here, so the tail is still read only once per run (stage 1 otherwise
    passes it in).

    Returns {type, types, distinct_types, n_filaments, calibrated, colors,
    changes, per_swap:[...], swaps, declared, warn}.
      swaps==0 -> single-colour (klipper_estimator only, no markers).
      n_filaments -- number of distinct tools used in the body (1 when there
      is no swap). distinct_types -- the file's non-empty filament types,
      normalized and de-duplicated (the "variant B/C" test of the spec).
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
    per_swap = []
    for idx, ch in enumerate(changes):
        told, tnew = ch[0], ch[1]
        lineno = ch[-1]
        c_old = colors[told] if (told is not None and 0 <= told < len(colors)) \
            else None
        c_new = colors[tnew] if (tnew is not None and 0 <= tnew < len(colors)) \
            else None
        rounds, vol = classify_rounds(alg, c_old, c_new, threshold)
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
            "declared": meta.get("swaps"), "warn": warn}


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
