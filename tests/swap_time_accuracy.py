#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""swap_time_accuracy.py -- живой замер времени смены филамента против модели.

Один запуск делает всё, и всё пишет в лог в реальном времени, чтобы было
видно, работает он или нет (а не так, что печать прошла, а время не снялось):

  1. берёт нарезанный G-код, который вы будете печатать;
  2. прогоняет его через ifs-swap-time.py и запоминает ПРЕДСКАЗАННОЕ время
     каждой смены;
  3. помечает первые N смен консольными метками M118 прямо в файле, чтобы во
     время печати Klipper печатал их в консоль:
         M118 SWAP_BEGIN_i
         T<n>
         M118 SWAP_END_i
     (M118 безвреден для печати, только сообщение в консоль; повторный запуск
     старые метки убирает, --no-inject отключает правку файла);
  4. ждёт начала печати (Moonraker print_stats), видит её и начинает в
     реальном времени читать /server/gcode_store: как только приходит пара
     BEGIN/END, считает фактическое время смены и пишет строку в лог;
  5. когда печать закончилась, печатает таблицу модель/факт, средний k,
     тренд и предупреждение, если какие-то смены снять не удалось.

Запуск на принтере (в логе видно каждую строку сразу):

    python3 swap_time_accuracy.py /path/to/file.gcode
    python3 swap_time_accuracy.py /path/to/file.gcode --limit 8
    python3 swap_time_accuracy.py /path/to/file.gcode --no-inject
    python3 swap_time_accuracy.py /path/to/file.gcode --json dump.json

Лог по умолчанию -- swap_time_accuracy.log рядом со скриптом; смотрите его
tail -f. Ctrl-C в любой момент печатает частичный отчёт.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SWAP_CANDIDATES = (
    os.path.join(HERE, "..", "lib", "ifs-swap-time.py"),
    "/data/ad5x/printer_data/tools/klipper_estimator/ifs-swap-time.py",
)
DEFAULT_IFS_PY = "/usr/lib/klipper/klippy/extras/ifs.py"
DEFAULT_URL = "http://localhost:7125"
DEFAULT_LOG = os.path.join(HERE, "swap_time_accuracy.log")

BEGIN_RE = re.compile(r"SWAP_BEGIN_(\d+)")
END_RE = re.compile(r"SWAP_END_(\d+)")
HTTP_TIMEOUT = 5.0

# Состояния Moonraker print_stats, которые считаем концом печати.
END_STATES = ("complete", "cancelled", "error", "standby")


# ---------------------------------------------------------------------------
# Лог: строка сразу в stdout и в файл, с временем
# ---------------------------------------------------------------------------

class Log:
    def __init__(self, path):
        self.fh = None
        if path:
            try:
                self.fh = open(path, "a", encoding="utf-8")
            except IOError:
                self.fh = None
        self.t0 = time.time()

    def __call__(self, msg=""):
        stamp = time.strftime("%H:%M:%S")
        line = "[%s] %s" % (stamp, msg)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        if self.fh:
            self.fh.write(line + "\n")
            self.fh.flush()

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except IOError:
                pass
            self.fh = None


LOG = Log(None)


# ---------------------------------------------------------------------------
# Загрузка ifs-swap-time.py (имя с дефисом -> importlib)
# ---------------------------------------------------------------------------

def load_swap(path=None):
    cands = [path] if path else list(SWAP_CANDIDATES)
    for c in cands:
        if c and os.path.isfile(c):
            spec = importlib.util.spec_from_file_location("ifs_swap_time", c)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise SystemExit("ifs-swap-time.py не найден (искал: %s)"
                     % ", ".join(str(c) for c in cands))


# ---------------------------------------------------------------------------
# Moonraker
# ---------------------------------------------------------------------------

def mr_get(url, path):
    req = urllib.request.Request(url.rstrip("/") + path)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def get_print_stats(url):
    data = mr_get(url, "/printer/objects/query?print_stats")
    return data.get("result", {}).get("status", {}).get("print_stats", {}) or {}


def fetch_store(url, count=5000):
    data = mr_get(url, "/server/gcode_store?count=%d" % count)
    return data.get("result", {}).get("gcode_store", [])


def get_ifs(url):
    data = mr_get(url, "/printer/objects/query?ifs")
    return data.get("result", {}).get("status", {}).get("ifs", {}) or {}


# ---------------------------------------------------------------------------
# Фазы: модель (из Machine.mark) и реальные (из printer.ifs)
#
# ВАЖНО: цвета из файла — это ПРОДУКТОВАЯ логика (ifs-swap-time.py,
# apply_file_colors/color_for_chan), а не теста. Тест НЕ дублирует её: он
# зовёт mod.apply_file_colors() и mod.SwapSim, чтобы мерить то, что реально
# считает продукт. Тест отвечает только за замер времени фаз.
# ---------------------------------------------------------------------------


def phase_durations(ph):
    """[(label, seconds)] из [(label, cumulative_time)] маркеров Machine.mark."""
    out = []
    prev = 0.0
    for label, t in ph:
        out.append((label, t - prev))
        prev = t
    return out


def real_phase_segments(t0, t1, transitions):
    """Длительности реальных фаз между t0 и t1 по записям (t, label). Каждая
    запись — НАЧАЛО фазы; фаза длится до следующей записи или до t1."""
    pts = [(t, lbl) for t, lbl in transitions if t0 <= t <= t1]
    segs = []
    for k, (t, lbl) in enumerate(pts):
        end = pts[k + 1][0] if k + 1 < len(pts) else t1
        segs.append((lbl, end - t))
    return segs


# Канонизация имён фаз: принтер трекает PHASES (cutting/unloading/selecting/
# feeding/purging/priming/heating/homing/homing_printer), а модель метит
# before/cut/unload/select/load/purge/after. Приводим РЕАЛЬНЫЕ к меткам модели,
# чтобы таблица фаз в report() сопоставляла их построчно.
PHASE_CANON = {
    "cutting": "cut",
    "unloading": "unload",
    "selecting": "select",
    "feeding": "load",
    "purging": "purge",
    "priming": "prime",
    "heating": "heat",
    "homing": "home",
    "homing_printer": "home_printer",
}


# ---------------------------------------------------------------------------
# Модель (то же, что в main() ifs-swap-time.py, по одной записи на смену)
# ---------------------------------------------------------------------------

def build_cfg(mod, a):
    if a.json:
        with open(a.json, "r", encoding="utf-8") as fh:
            cfg = mod.build_config(mod._status_from_dump(json.load(fh)))
    else:
        cfg = mod.collect_from_moonraker(a.url)
    cfg["algorithm"] = mod.load_algorithm(a.ifs_py)
    return cfg


def model_secs(mod, cfg, src, a):
    """Прогон файла через ПРОДУКТ (ifs-swap-time.py). Возвращает
    (per_swap_seconds, changes, per_swap_phases, details). Цвета берёт
    продуктовая apply_file_colors — тест лишь вызывает её и сообщает, что
    вышло."""
    changes, _declared, objects = mod.scan_changes(src)
    cfg["objects"] = objects
    cfg["prime_margin"] = cfg["algorithm"].get("prime_at_print_margin", 5.0)
    if a.rounds is not None:
        cfg["ifs"]["purge_rounds"] = a.rounds
    if a.flush is not None:
        cfg["ifs"]["flush_length"] = a.flush
    # Цвета из файла (пункт 4а) — продуктовой функцией.
    colors, colour_src = mod.apply_file_colors(cfg, src)
    if colors:
        LOG("Цвета инструментов из файла (%s): %s"
            % (colour_src, ";".join(colors)))
    else:
        LOG("ВНИМАНИЕ: в файле нет filament_colour/extruder_colour — "
            "продукт берёт цвета слотов принтера (раунды могут быть неверны).")
    sim = mod.SwapSim(cfg)
    if a.prime:
        sim._swap_purges = lambda: False  # noqa: SLF001
    elif a.purge:
        sim._swap_purges = lambda: True   # noqa: SLF001
    tool_map = {int(k): int(v) for k, v in
                (cfg["ifs_object"]["tool_map"] or {}).items()}
    out, phases, details = [], [], []
    for (told, tnew, x, y, z, layer, _lineno) in changes:
        old = tool_map.get(told, told) if told is not None else None
        new = tool_map.get(tnew, tnew)
        sec, ph, flush, rounds = sim.swap(old, new, pos=(x, y, z), layer=layer)
        out.append(sec)
        phases.append(phase_durations(ph))
        details.append((told, tnew, old, new, rounds, flush))
    return out, changes, phases, details


# ---------------------------------------------------------------------------
# Метки в файле (потоково, старые метки убираются -> идемпотентно)
# ---------------------------------------------------------------------------

def inject_file(path, points):
    """Вставляет M118 SWAP_BEGIN_i / SWAP_END_i вокруг смен из points
    {lineno: i}. Старые метки SWAP_BEGIN_/SWAP_END_ удаляются. Пишет атомарно,
    файл не читается в память целиком."""
    tmp = "%s.swapmon.%d.tmp" % (path, os.getpid())
    with open(path, "r", encoding="utf-8", errors="replace") as r, \
            open(tmp, "w", encoding="utf-8", newline="") as w:
        for lineno, raw in enumerate(r, 1):
            s = raw.strip()
            if BEGIN_RE.search(s) or END_RE.search(s):
                continue
            if lineno in points:
                i = points[lineno]
                w.write("M118 SWAP_BEGIN_%d\n" % i)
                w.write(raw if raw.endswith("\n") else raw + "\n")
                w.write("M118 SWAP_END_%d\n" % i)
            else:
                w.write(raw)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------

def linear_fit(ys):
    n = len(ys)
    if n < 2:
        return None
    xs = list(range(1, n + 1))
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx if sxx else 0.0
    return my - slope * mx, slope


def report(model, facts, phases=None, transitions=None, wbegin=None,
           wend=None):
    idx = sorted(i for i in facts if 1 <= i <= len(model))
    if not idx:
        LOG("ИТОГ: ни одной смены не сопоставлено с моделью.")
        return
    LOG("=" * 60)
    LOG("%3s  %9s  %8s  %9s  %8s"
        % ("#", "модель,с", "факт,с", "разница,с", "k"))
    LOG("-" * 60)
    ratios, deltas, m_sum, f_sum = [], [], 0.0, 0.0
    for i in idx:
        m = model[i - 1]
        f = facts[i]
        d = f - m
        k = (f / m) if m else float("nan")
        ratios.append(k)
        deltas.append(d)
        m_sum += m
        f_sum += f
        LOG("%3d  %9.2f  %8.2f  %+9.2f  %8.3f" % (i, m, f, d, k))
    n = len(idx)
    k_mean = sum(ratios) / n
    k_sd = (sum((x - k_mean) ** 2 for x in ratios) / n) ** 0.5
    d_mean = sum(deltas) / n
    d_sd = (sum((x - d_mean) ** 2 for x in deltas) / n) ** 0.5
    LOG("-" * 60)
    LOG("Средний k=факт/модель: %.4f  (σ=%.4f, разброс %.1f%%)"
        % (k_mean, k_sd, 100.0 * k_sd / k_mean if k_mean else 0.0))
    LOG("Средняя разница:      %+.2f с  (σ=%.2f с)" % (d_mean, d_sd))
    LOG("Сумма: модель %.1f с, факт %.1f с, разница %+.1f с (%.1f%%)"
        % (m_sum, f_sum, f_sum - m_sum,
           100.0 * (f_sum - m_sum) / m_sum if m_sum else 0.0))
    fit = linear_fit(deltas)
    if fit:
        b0, b1 = fit
        LOG("Тренд разницы по номеру смены: %+.2f с/смена, свободный член %+.2f с"
            % (b1, b0))
        LOG("  (|наклон| >> σ -> систематическая ошибка копится линейно; "
            "наклон ≈ 0 -> случайная, растёт как √N)")

    # Фазовая разбивка: где именно расходится модель и факт. Модель — среднее
    # по сопоставленным сменам; факт — реальные фазы printer.ifs, снятые во
    # время печати (окно смены — по стенным часам wbegin/wend).
    if phases and transitions and wbegin and wend:
        LOG("-" * 60)
        LOG("ФАЗЫ (среднее по %d сменам, с):" % len(idx))
        # модель: в порядке следования меток Machine.mark (before/cut/unload/
        # select/load/purge×N/after)
        agg = {}
        order = []
        for i in idx:
            if i - 1 >= len(phases):
                continue
            for label, sec in phases[i - 1]:
                if label not in agg:
                    order.append(label)
                agg.setdefault(label, []).append(sec)
        # факт: только фазы внутри окна смены (wbegin/wend), канонизированные
        # (PHASE_CANON) к меткам модели. label=None — простой вне смены, пропуск.
        real = {}
        for i in idx:
            t0 = wbegin.get(i)
            t1 = wend.get(i)
            if t0 is None or t1 is None:
                continue
            for label, sec in real_phase_segments(t0, t1, transitions):
                if label is None:
                    continue
                real.setdefault(label, []).append(sec)
        if real:
            LOG("  %-12s %9s %6s  %9s %6s  %9s"
                % ("фаза", "модель", "n", "факт", "n", "разница"))
            seen = set()
            for label in order:
                seen.add(label)
                mv = agg.get(label, [])
                rv = real.get(label, [])
                ma = sum(mv) / len(mv) if mv else 0.0
                ra = sum(rv) / len(rv) if rv else 0.0
                LOG("  %-12s %9.2f %6d  %9.2f %6d  %+9.2f"
                    % (label, ma, len(mv), ra, len(rv), ra - ma))
            for label in real:            # реальные фазы вне модели (если есть)
                if label in seen:
                    continue
                rv = real[label]
                LOG("  %-12s %9s %6s  %9.2f %6d  %9s"
                    % (label, "—", "—", sum(rv) / len(rv), len(rv), "—"))
            LOG("  (n — сколько смен дали эту фазу; модель может дробить раунд "
                "продувки на purge×N, факт показывает один 'purge')")
        else:
            LOG("  (реальные фазы не сняты: printer.ifs не опрашивался, "
                "смена уложилась в один опрос или шла операция load)")
    LOG("=" * 60)


# ---------------------------------------------------------------------------
# Главный поток
# ---------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("gcode", help="нарезанный G-код, который будете печатать")
    p.add_argument("--url", default=DEFAULT_URL,
                   help="Moonraker URL (по умолчанию localhost:7125)")
    p.add_argument("--ifs-py", default=DEFAULT_IFS_PY,
                   help="установленный ifs.py (формула и литералы)")
    p.add_argument("--swap", help="путь к ifs-swap-time.py")
    p.add_argument("--json", help="сохранённый дамп Moonraker для модели (офлайн)")
    p.add_argument("--limit", type=int, default=10,
                   help="сколько первых смен пометить и снять (5-10, по умолч. 10)")
    p.add_argument("--no-inject", action="store_true",
                   help="не править файл (метки в нём уже стоят)")
    p.add_argument("--any-file", action="store_true",
                   help="ловить печать любого файла, не только указанного")
    p.add_argument("--poll", type=float, default=1.0,
                   help="период опроса Moonraker, с (по умолчанию 1.0)")
    p.add_argument("--log", default=DEFAULT_LOG,
                   help="файл лога (по умолчанию swap_time_accuracy.log)")
    p.add_argument("--prime", action="store_true",
                   help="модель: смены без продувки")
    p.add_argument("--purge", action="store_true",
                   help="модель: все смены с продувкой")
    p.add_argument("--rounds", type=int, default=None,
                   help="модель: фиксированное число раундов продувки")
    p.add_argument("--flush", type=float, default=None,
                   help="модель: фиксированная длина продувки (мм)")
    a = p.parse_args(argv)

    global LOG
    LOG = Log(a.log)

    LOG("#" * 60)
    LOG("swap_time_accuracy: %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    LOG("Файл: %s" % a.gcode)
    LOG("Лог:  %s" % (a.log or "только stdout"))

    if not os.path.isfile(a.gcode):
        LOG("ОШИБКА: файл не найден: %s" % a.gcode)
        return 2
    target = os.path.basename(a.gcode)

    # 1) модель
    try:
        mod = load_swap(a.swap)
    except SystemExit as e:
        LOG("ОШИБКА: %s" % e)
        return 2
    LOG("Считаю модель (ifs-swap-time.py)...")
    try:
        cfg = build_cfg(mod, a)
    except Exception as e:  # noqa: BLE001
        LOG("ОШИБКА: не удалось получить состояние принтера: %s" % e)
        LOG("Проверьте Moonraker (%s) или задайте --json <дамп>." % a.url)
        return 2
    t0 = time.time()
    model, changes, phases, details = model_secs(mod, cfg, a.gcode, a)
    LOG("Смен в G-коде: %d. Модель посчитана за %.1f с."
        % (len(changes), time.time() - t0))
    if not changes:
        LOG("В файле нет смен инструмента T<n> — нечего мерить.")
        return 1
    n = min(a.limit, len(changes)) if a.limit > 0 else len(changes)
    for i in range(1, n + 1):
        LOG("  модель %2d) %.2f с" % (i, model[i - 1]))

    # 2) метки в файле
    # scan_changes возвращает ТОЛЬКО реальные смены: САМАЯ ПЕРВАЯ строка T<n>
    # (любой номер — T0, T1, T2 ...) задаёт стартовый филамент, а не смену,
    # поэтому в changes её нет и меткой она не оборачивается.
    if a.no_inject:
        LOG("Файл не правлю (--no-inject): считаю, что метки уже стоят.")
    else:
        points = {changes[i - 1][-1]: i for i in range(1, n + 1)}
        try:
            inject_file(a.gcode, points)
        except Exception as e:  # noqa: BLE001
            LOG("ОШИБКА записи меток в файл: %s" % e)
            return 2
        LOG("В файл вписаны метки M118 для первых %d смен "
            "(SWAP_BEGIN_/SWAP_END_). ПЕЧАТАЙТЕ ЭТОТ ФАЙЛ." % n)

    # 3) ждём печать
    LOG("Жду начала печати файла '%s' (Ctrl-C — выход)..." % target)
    seen_printing = False
    mark = 0.0
    begin, end, reported = {}, {}, set()
    # Реальные фазы: опрашиваем printer.ifs (operation/phase) и пишем переходы
    # (wall_clock, label) только во время операции swap. Смену привязываем к
    # окну по стенным часам (wbegin/wend), снятым в момент прихода меток
    # BEGIN/END.
    transitions = []
    last_iflabel = None
    wbegin, wend = {}, {}
    last_state = None
    last_beat = time.time()
    try:
        while True:
            try:
                st = get_print_stats(a.url)
            except Exception as e:  # noqa: BLE001
                LOG("Moonraker недоступен: %s" % e)
                time.sleep(a.poll)
                continue
            state = st.get("state")
            fname = st.get("filename") or ""
            if state != last_state:
                LOG("print_stats: %s -> %s (файл '%s')"
                    % (last_state, state, fname or "—"))
                last_state = state

            if not seen_printing:
                if state == "printing":
                    if not a.any_file and fname and fname != target:
                        LOG("Печатается другой файл ('%s'), жду '%s'."
                            % (fname, target))
                    else:
                        seen_printing = True
                        try:
                            entries = fetch_store(a.url)
                            mark = max([0.0] + [float(e.get("time", 0) or 0)
                                                for e in entries])
                        except Exception:  # noqa: BLE001
                            mark = time.time()
                        LOG("Печать НАЧАЛАСЬ. Фиксирую смены (с этого момента).")
                else:
                    if time.time() - last_beat > 30:
                        LOG("...жду печать (state=%s)" % state)
                        last_beat = time.time()
            else:
                # 4) снимаем метки в реальном времени
                try:
                    entries = fetch_store(a.url)
                except Exception as e:  # noqa: BLE001
                    LOG("не удалось прочитать gcode_store: %s" % e)
                    entries = []
                for e in entries:
                    if e.get("type") == "command":
                        continue
                    t = float(e.get("time", 0) or 0)
                    if t <= mark:
                        continue
                    if t > mark:
                        mark = t
                    msg = str(e.get("message", ""))
                    mb = BEGIN_RE.search(msg)
                    if mb:
                        i = int(mb.group(1))
                        begin.setdefault(i, t)
                        wbegin.setdefault(i, time.time())
                        LOG("  начало смены %d (t=%.2f)" % (i, t))
                        continue
                    me = END_RE.search(msg)
                    if me:
                        i = int(me.group(1))
                        end.setdefault(i, t)
                        wend.setdefault(i, time.time())
                        if i in begin and i not in reported:
                            sec = end[i] - begin[i]
                            reported.add(i)
                            mm = model[i - 1] if i <= len(model) else None
                            extra = ("  модель %.2f с, разница %+.2f с"
                                     % (mm, sec - mm)) if mm is not None else ""
                            LOG("СМЕНА %2d зафиксирована: %.2f с%s" % (i, sec, extra))

                # Реальные фазы IFS (operation/phase), в том же стенном
                # времени, что и wbegin/wend выше. Берём ТОЛЬКО operation=swap:
                # при load (первая загрузка, old=0) набор фаз другой. Имя фазы
                # канонизируем к меткам модели (PHASE_CANON), чтобы таблица
                # фаз в report() сопоставлялась построчно.
                try:
                    ifs = get_ifs(a.url)
                except Exception:  # noqa: BLE001
                    ifs = {}
                op = ifs.get("operation") or ""
                label = None
                if op == "swap":
                    ph = ifs.get("phase") or ""
                    label = PHASE_CANON.get(ph, ph or None)
                if label != last_iflabel:
                    transitions.append((time.time(), label))
                    last_iflabel = label

                if state in END_STATES:
                    LOG("Печать закончилась (state=%s)." % state)
                    break
            time.sleep(a.poll)
    except KeyboardInterrupt:
        LOG("Прервано пользователем (Ctrl-C).")

    # 5) итог
    facts = {}
    for i, tb in begin.items():
        te = end.get(i)
        if te is not None and te > tb:
            facts[i] = te - tb
    LOG("Зафиксировано смен: %d из %d помеченных." % (len(facts), n))
    missing = [i for i in range(1, n + 1) if i not in facts]
    if missing:
        LOG("ВНИМАНИЕ: не снято время смен %s. Проверьте, что печатался "
            "помеченный файл и что опрос не прерывался." % missing)
    if not facts:
        LOG("НЕ УДАЛОСЬ зафиксировать ни одной смены. "
            "Печатался ли файл '%s' с метками M118?" % target)
    else:
        report(model, facts, phases, transitions, wbegin, wend)
    LOG.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
