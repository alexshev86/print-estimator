#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""print_estimator.py -- a drop-in wrapper for klipper_estimator.

Зачем. klipper_estimator считает только движения, которые видит в файле: он
не раскрывает макросы Klipper, поэтому смена филамента IFS стоит для него 0
секунд. Время смены умеет считать ifs-swap-time.py (по живому ifs.py и
состоянию Moonraker). Эстиматор понимает ровно один способ добавить это время:

    ; ESTIMATOR_ADD_TIME <секунды> <описание>

Этот файл ставится *вместо* реального бинарника: настоящий переименован в
klipper_estimator_linux.real рядом, а Moonraker продолжает вызывать обычный
путь. Все аргументы передаются как есть, поэтому estimate, post-process,
dump-config и --version работают как раньше.

Как запускается пересчёт. enable_auto_analysis выключен, так что на загрузку
файла ничего не происходит. Владелец запускает оценку сам -- в Fluidd это
правый клик по файлу во вкладке "Jobs" -> "Perform Time Analysis" (то же
делает POST /server/analysis/process). Moonraker вызывает post-process:

    klipper_estimator_linux --config_file <cfg> post-process <файл>

Он перезаписывает M73 P<процент> R<минуты> по бегущему времени. Поэтому
маркеры должны стоять в файле ДО его запуска -- это и делает обёртка:

  1. ifs-swap-time.py --inject <файл>  -> маркер ESTIMATOR_ADD_TIME сразу
     после каждой строки T<N> (время смены в этой точке);
  2. реальный post-process <файл>      -> пересчитывает M73.

Маркер после каждой T<> (а не один агрегатный в начале) нужен, чтобы
прогресс не скакал: время растёт по мере печати, M73 стартует с P0.

Окно в Fluidd. Пока идёт работа, обёртка шлёт в Moonraker

    RESPOND TYPE=command MSG="action:prompt_..."

и Fluidd рисует по этому диалог action:prompt. TYPE=command обязателен:
Klipper ставит тогда префикс "// " (а не "echo: "), и только его Fluidd
распознаёт как команду окна. Окно закрывает сам пользователь; если
Moonraker недоступен, индикатор молча пропускается -- пересчёт важнее окна.

Этапы (plugin-analiz-faila-spec.md).

  1. Чтение файла. Окно "Чтение файла -- <имя>..." [Отмена]; проверка конца
     файла на метки klipper_estimator/ifs_estimator. Метки есть -> окно
     "Оценка времени в этом файле уже произведена." [Повторить/Отмена].
     Повторить = пересчитать заново; Отмена = выйти, файл не менять. Затем
     анализ начала: сколько филаментов и одного ли они типа.
       - один филамент            -> этап 3;
       - разные типы              -> окно "...разные типы..." -> выход;
       - один тип, нет калибровки -> окно "Калибровка ... отсутствует!"
                                     [Продолжить/Отмена];
       - один тип, есть калибровка-> этап 2.
  2. Анализ работы IFS. Окно "Анализ работы IFS..." [Отмена]; расчёт времени
     смены и вставка/обновление меток ESTIMATOR_ADD_TIME после T<>. Файл
     пишется атомарно (temp + os.replace), поэтому отмена безопасна --
     файл остаётся как был. Отмена -> выход, файл не менять.
  3. Подсчёт времени печати. Окно "Подсчёт времени печати..." (без кнопок);
     запуск настоящего post-process, затем окно "Время печати: <время>" и
     маркер "; Processed by ifs_estimator <версия>" в конец файла.

Кнопки окна.

  * Отмена -- на этапах 1 и 2 (файл ещё не изменён или пишется атомарно,
    прерывать безопасно). Кнопка шлёт G-код RESPOND MSG=PRINT_ESTIMATOR_CANCEL;
    обёртка видит его в /server/gcode_store. На этапе 3 кнопки отмены НЕТ:
    бинарник переписывает файл на месте, прерывание оставило бы его битым.

  * "Уже пересчитан". После успешного пересчёта обёртка дописывает в конец
    файла маркер "; Processed by ifs_estimator <версия>". Перед работой она
    читает хвост файла (64 КБ): если там маркер klipper_estimator или
    ifs_estimator, спрашивает "Оценка времени в этом файле уже произведена."
    кнопками Повторить (RESPOND MSG=PRINT_ESTIMATOR_REDO) и Отмена. Ответа
    нет за REDO_TIMEOUT секунд (или окно закрыли) -- файл оставляем как есть.
    Ответ на нажатие читается из /server/gcode_store по полю time, поэтому
    старые нажатия не засчитываются.

Идемпотентность: ifs-swap-time.py --inject сначала удаляет прежние маркеры с
тем же тегом KILN_OVERHEAD, так что повторный запуск не задваивает время.

Лицензия: MIT.

Установка (на принтере):
    cd /data/ad5x/printer_data/tools/klipper_estimator
    cp klipper_estimator_linux klipper_estimator_linux.real
    cp print_estimator.py    klipper_estimator_linux
    cp ifs-swap-time.py      ifs-swap-time.py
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

REAL_SUFFIX = ".real"
SUBCOMMANDS = ("estimate", "post-process")

# Скрипт анализа файла: рядом с обёрткой, либо через окружение.
# Это ifs_analyze_file.py: он классифицирует смены по формуле из ifs.py и
# берёт время из калибровки (ifs_calibration.py), а не из симуляции.
SWAP_SCRIPT_ENV = "KILN_IFS_ANALYZE"
SWAP_SCRIPT_NAME = "ifs_analyze_file.py"

# Как вызывать расчёт: тот же интерпретатор, что и у обёртки.
PYTHON = os.environ.get("KILN_PYTHON", sys.executable or "python3")

# Дополнительные аргументы ifs-swap-time.py (URL Moonraker и путь к ifs.py
# берутся из его собственных дефолтов). Задаются через окружение.
SWAP_EXTRA = os.environ.get("KILN_IFS_SWAP_ARGS", "").split()

# Окно в Fluidd: рисуется по action:prompt_* из API Moonraker.
MOONRAKER_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
PROMPT_TITLE = "print-estimator"
HTTP_TIMEOUT = 5.0          # один POST/GET; сбой индикатора не критичен
INJECT_TIMEOUT = 300        # потолок на ifs-swap-time.py (как раньше)

# Кнопки окна: команды, которые шлёт Fluidd при нажатии (G-код через
# RESPOND MSG=...). Обёртка ищет их в /server/gcode_store.
CANCEL_TOKEN = "PRINT_ESTIMATOR_CANCEL"
REDO_TOKEN = "PRINT_ESTIMATOR_REDO"
# Кнопка "Продолжить" в окне "калибровка отсутствует": анализ продолжается
# со значениями по умолчанию.
CONTINUE_TOKEN = "PRINT_ESTIMATOR_CONTINUE"

# Сколько ждать ответа в диалоге "уже пересчитан". Нет ответа (или закрыли
# окно) -- ничего не делаем. Задаётся окружением, чтобы менять без правки.
REDO_TIMEOUT = float(os.environ.get("KILN_ESTIMATOR_REDO_TIMEOUT", "60"))
# Как часто опрашивать gcode_store на нажатие кнопки.
POLL_INTERVAL = float(os.environ.get("KILN_ESTIMATOR_POLL", "1.0"))

# Маркер "файл уже пересчитан print-estimator". Лежит в хвосте файла.
TAIL_BYTES = 65536
DONE_MARKER_RE = re.compile(r"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
# Байтовая версия: маркер пишем/ищем в бинарном режиме (без decode/encode на
# каждой из миллионов строк).
DONE_MARKER_RE_B = re.compile(rb"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
# Метка настоящего эстиматора (её пишет .real в конце post-process). По ней
# (или по DONE_MARKER) видно, что файл уже оценивался -- этап 1.2 ТЗ.
KLIPPER_DONE_RE = re.compile(r"^;\s*Processed by klipper_estimator\b")
DONE_MARKER = "; Processed by ifs_estimator %s"
# Блоковое удаление прежних DONE-маркеров: re.MULTILINE по целому блоку (C),
# а не построчный `in`-тест + регексп на каждой из миллионов строк. Замер на
# принтере: построчный обход 40 МБ ~19 с, блочный -- доли секунды.
DONE_MARKER_DROP_RE_M = re.compile(
    rb"^[ \t]*;[ \t]*Processed by ifs_estimator[ \t]+\S+[ \t]*\r?\n", re.M)
_BLOCK_BYTES = 1 << 20
VERSION_RE = re.compile(r'^\s*__version__\s*=\s*["\']([^"\']+)["\']')

# Строка слайсера "estimated printing time (normal mode) = ..." -- её
# переписывает .real при post-process в полный формат (2h 13m 45s). Отсюда
# берём время для окна "Время печати: <...>" (в M73 секунд нет).
EST_TIME_RE = re.compile(
    r"^\s*;\s*estimated printing time\b.*=\s*(.+?)\s*$")
_UNIT_RE = re.compile(r"(\d+)\s*([dhms])")


def log(msg):
    """Диагностика идёт только в stderr: Moonraker парсит stdout 'estimate'
    как JSON."""
    sys.stderr.write("kiln-ifs-overhead: %s\n" % msg)


def real_binary(argv0):
    """Настоящий эстиматор, переименованный в .real рядом с этим файлом."""
    here = os.path.abspath(argv0)
    for cand in (here + REAL_SUFFIX,
                 os.path.join(os.path.dirname(here),
                              os.path.basename(here) + REAL_SUFFIX)):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def swap_script(argv0):
    """Путь к ifs-swap-time.py: из окружения, затем рядом с обёрткой."""
    env = os.environ.get(SWAP_SCRIPT_ENV)
    if env and os.path.isfile(env):
        return env
    here = os.path.abspath(argv0)
    cand = os.path.join(os.path.dirname(here), SWAP_SCRIPT_NAME)
    if os.path.isfile(cand):
        return cand
    return None


def swap_version(script):
    """Версия из __version__ в скрипте анализа (ifs_analyze_file.py), иначе
    None. Читаем файл, не запуская скрипт: нужна одна строка."""
    if not script:
        return None
    try:
        with open(script, "r", errors="replace") as f:
            for line in f:
                m = VERSION_RE.match(line)
                if m:
                    return m.group(1)
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать версию ifs-swap-time.py: %s" % e)
    return None


def _clean(text):
    """Одна строка без кавычек и переводов строк: она попадает внутрь
    MSG=\"...\" одной команды RESPOND."""
    return text.replace('"', "'").replace("\r", " ").replace("\n", " ")


def _post_script(script):
    body = json.dumps({"script": script}).encode("utf-8")
    req = urllib.request.Request(
        MOONRAKER_URL + "/printer/gcode/script",
        data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        resp.read()


def _gcode_store(count=100):
    """Записи консоли Moonraker: список dict с 'message', 'time', 'type'.
    Команды (то, что шлёт кнопка окна) имеют type == 'command'."""
    req = urllib.request.Request(
        MOONRAKER_URL + "/server/gcode_store?count=%d" % count)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return data.get("result", {}).get("gcode_store", [])


def prompt_show(text, buttons=()):
    """Показать/обновить окно action:prompt в Fluidd. begin сбрасывает прежнее
    содержимое, поэтому обновление -- это те же команды заново. buttons --
    список (текст, команда, цвет). Сбой индикатора не должен ломать пересчёт,
    поэтому всё в try."""
    parts = ['RESPOND TYPE=command MSG="action:prompt_begin %s"' % PROMPT_TITLE,
             'RESPOND TYPE=command MSG="action:prompt_text %s"' % _clean(text)]
    for label, command, color in buttons:
        parts.append('RESPOND TYPE=command MSG="action:prompt_button %s|%s|%s"'
                     % (_clean(label), _clean(command), color))
    parts.append('RESPOND TYPE=command MSG="action:prompt_show"')
    try:
        _post_script("\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log("не удалось обновить окно в Fluidd: %s" % e)


class PressWatcher:
    """Ищет в /server/gcode_store свежее нажатие кнопки окна. При создании
    запоминает самое позднее время уже имеющихся команд (mark); дальше
    принимает только записи новее него -- так прежние нажатия (и прежний
    prompt_end) не засчитываются, и не важны часы/таймауты. closed=True, если
    окно закрыли крестиком (Fluidd шлёт action:prompt_end)."""

    def __init__(self, tokens, store=None):
        self.tokens = tuple(tokens)
        self.closed = False
        self.mark = time.time()
        try:
            entries = _gcode_store() if store is None else store
            self.mark = max([self.mark] + [e.get("time", 0) for e in entries
                                           if e.get("type") == "command"])
        except Exception as e:  # noqa: BLE001
            log("не удалось прочитать gcode_store: %s" % e)

    def poll(self):
        """Нажатый токен или None. Никогда не бросает: сбой сети -- это просто
        'нажатия не было'."""
        try:
            entries = _gcode_store()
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
            # Свои же окна (prompt_begin/text/button/show) тоже лежат в
            # gcode_store и в тексте кнопок содержат токены -- их нельзя
            # принимать за нажатие. Настоящее нажатие -- это голый
            # RESPOND MSG=<TOKEN> без "action:prompt".
            if "action:prompt" in msg:
                continue
            for tok in self.tokens:
                if tok in msg:
                    return tok
        return None


def wait_for_choice(watcher, timeout):
    """Ждёт токен из watcher не дольше timeout секунд. None -- ответа не было
    (таймаут или окно закрыли)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tok = watcher.poll()
        if tok:
            return tok
        if watcher.closed:
            return None
        time.sleep(POLL_INTERVAL)
    return None


def total_minutes(gcode):
    """Минуты из первого M73 ... R<минуты> после пересчёта, иначе None."""
    try:
        with open(gcode, "r", errors="replace") as f:
            for line in f:
                m = re.match(r"\s*M73\b.*\bR([0-9]+)\b", line)
                if m:
                    return int(m.group(1))
    except Exception:  # noqa: BLE001
        return None
    return None


def processed_version(gcode):
    """Версия из маркера '; Processed by ifs_estimator <v>' в хвосте файла,
    иначе None. Только хвост (как Moonraker для своего маркера)."""
    try:
        size = os.path.getsize(gcode)
        with open(gcode, "rb") as f:
            if size > TAIL_BYTES:
                f.seek(size - TAIL_BYTES)
            tail = f.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать хвост файла: %s" % e)
        return None
    for line in tail.splitlines():
        m = DONE_MARKER_RE.match(line.strip())
        if m:
            return m.group(1)
    return None


def _tail(gcode):
    """Текст хвоста файла (до TAIL_BYTES), иначе None."""
    try:
        size = os.path.getsize(gcode)
        with open(gcode, "rb") as f:
            if size > TAIL_BYTES:
                f.seek(size - TAIL_BYTES)
            return f.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать хвост файла: %s" % e)
        return None


def already_processed(gcode):
    """True, если в хвосте файла есть метка klipper_estimator ИЛИ
    ifs_estimator -- файл уже оценивался (этап 1.2 ТЗ)."""
    tail = _tail(gcode)
    if tail is None:
        return False
    for line in tail.splitlines():
        s = line.strip()
        if DONE_MARKER_RE.match(s) or KLIPPER_DONE_RE.match(s):
            return True
    return False


def _fmt_duration(seconds):
    """Секунды -> '2ч 13м 45с' без ведущих нулевых единиц (решение Q3)."""
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append("%dч" % h)
    if m:
        parts.append("%dм" % m)
    if s or not parts:
        parts.append("%dс" % s)
    return " ".join(parts)


def _parse_est_time(text):
    """'2h 13m 45s' -> '2ч 13м 45с'. Без единиц -- текст как есть."""
    secs = 0
    found = False
    for num, unit in _UNIT_RE.findall(text):
        found = True
        secs += int(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    if not found:
        return text.strip()
    return _fmt_duration(secs)


def print_time_text(gcode):
    """Время печати из строки 'estimated printing time ... = ...' (её пишет
    .real при post-process в формате 'Xh Ym Zs'). Возвращает '2ч 13м 45с'
    или None. В M73 секунд нет, поэтому берём именно эту строку (этап 3.3)."""
    try:
        with open(gcode, "r", errors="replace") as f:
            for line in f:
                m = EST_TIME_RE.match(line)
                if m:
                    return _parse_est_time(m.group(1))
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать время печати: %s" % e)
    return None


def _drop_marker_blocks(src, dst, drop_re_m, block=_BLOCK_BYTES):
    """Копирует src в dst, вырезая целые блоки-совпадения drop_re_m
    (re.MULTILINE). Тяжёлую работу делает C (finditer по блоку), память
    O(block): не поднимает файл в память и не обходит миллионы строк Python.
    Возвращает число вырезанных маркеров."""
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
            # хвост без завершающего '\n': маркер в нём может быть последней
            # строкой -- тогда вырезаем его (как делал построчный strip());
            # иначе дописываем строку, добавив недостающий '\n' (как построчный
            # код), чтобы следующий за ней маркер не склеился.
            if DONE_MARKER_RE_B.match(buf.strip()):
                removed += 1
            else:
                w.write(buf if buf.endswith(b"\n") else buf + b"\n")
    return removed


def write_done_marker(gcode, version):
    """Дописывает маркер '; Processed by ifs_estimator <v>' в конец, убрав
    прежние такие же. Блочно: старые маркеры вырезаются регекспом по целому
    блоку (C), файл не поднимается в память -- прежний read().splitlines()
    строил список из миллионов str и падал по OOM (баг 2). Пишем атомарно
    (временный + os.replace), чтобы обрыв не оставил файл битым."""
    tmp = "%s.kiln-est.%d.tmp" % (gcode, os.getpid())
    try:
        _drop_marker_blocks(gcode, tmp, DONE_MARKER_DROP_RE_M)
        with open(tmp, "ab") as w:
            w.write((DONE_MARKER % version).encode("utf-8") + b"\n")
        os.replace(tmp, gcode)
    except Exception as e:  # noqa: BLE001
        log("не удалось записать маркер: %s" % e)
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass


def _kill(proc):
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def load_analyze_mod(script):
    """Загружает ifs_analyze_file.py как модуль (обёртка сама -- не модуль,
    её имя без .py)."""
    spec = importlib.util.spec_from_file_location("ifs_analyze_file", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run(real, args):
    return subprocess.run([real] + args).returncode


def run_estimate(real, args, gcode, version):
    """Этап 3: настоящий post-process -> окно 'Время печати: <...>' ->
    маркер '; Processed by ifs_estimator <v>' в конец файла."""
    prompt_show("Подсчёт времени печати...")
    rc = run(real, args)
    if rc != 0:
        prompt_show("Пересчёт завершился с ошибкой (код %d)." % rc)
        return rc
    if version:
        write_done_marker(gcode, version)
    text = print_time_text(gcode)
    if text:
        prompt_show("Время печати: %s" % text)
    else:
        prompt_show("Готово.")
    return rc


def main(argv):
    argv0 = argv[0]
    args = argv[1:]

    real = real_binary(argv0)
    if real is None:
        log("настоящий эстиматор не найден рядом с %s" % argv0)
        return 127

    # Ищем подкоманду; всё прочее (--version, dump-config, help) пропускаем.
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

    # Маркеры времени смены нужны ТОЛЬКО перед post-process: он переписывает
    # M73 по бегущему времени. estimate -f json считает минуты иначе, и
    # распределённые маркеры там разбили бы файл на Runs (analysis читает
    # sequences[0]); поэтому estimate пропускаем как есть.
    if sub != "post-process":
        return run(real, args)

    script = swap_script(argv0)
    version = swap_version(script)
    name = os.path.basename(gcode)

    # --- Этап 1.1: окно чтения ---------------------------------------------
    prompt_show("Чтение файла — %s..." % name,
                buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    watcher = PressWatcher((CANCEL_TOKEN,))

    # --- Этап 1.2: проверка конца файла на метки ---------------------------
    if already_processed(gcode):
        prompt_show(
            "Оценка времени в этом файле уже произведена.",
            buttons=[("Повторить", "RESPOND MSG=%s" % REDO_TOKEN, "primary"),
                     ("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
        choice = wait_for_choice(PressWatcher((REDO_TOKEN, CANCEL_TOKEN)),
                                 REDO_TIMEOUT)
        if choice != REDO_TOKEN:
            prompt_show("Отменено: файл не изменён.")
            return 0
        # Повторить = пересчитать заново: продолжаем (inject идемпотентен).
    elif watcher.poll():
        prompt_show("Отменено: файл не изменён.")
        return 0

    # --- Этап 1.3: анализ начала файла (филаменты и их типы) ---------------
    if script is None:
        log("ifs_analyze_file.py не найден, работаю без времени смены")
        return run_estimate(real, args, gcode, version)
    # Окно прогресса ПЕРЕД длительным разбором файла: без него на экране
    # остаётся прежнее окно ("Чтение файла" или "уже произведена"), пока идёт
    # полный проход файла, и это выглядит как зависание (баг 1).
    prompt_show("Анализ файла — %s..." % name,
                buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    try:
        mod = load_analyze_mod(script)
        res = mod.analyze_file(gcode, log=log)
    except Exception as e:  # noqa: BLE001
        log("анализ не удался: %s" % e)
        prompt_show("Не удалось прочитать файл; пересчитываю без времени "
                    "смены.")
        return run_estimate(real, args, gcode, version)

    if watcher.poll():
        prompt_show("Отменено: файл не изменён.")
        return 0

    n_fil = res.get("n_filaments", 1)
    distinct = res.get("distinct_types") or []
    ftype = res.get("type") or ""

    # Вариант В: в файле филаменты разных типов -- работа не продолжается.
    if len(distinct) > 1:
        prompt_show("В файле обнаружены разные типы филамента: %s. "
                    "Оценка времени невозможна." % ", ".join(distinct))
        return 0

    # Вариант А: один филамент (одноцветная печать) -> сразу этап 3.
    if n_fil <= 1 or res.get("swaps", 0) == 0:
        return run_estimate(real, args, gcode, version)

    # Вариант Б: несколько филаментов одного типа. Нет калибровки -- окно с
    # предупреждением [Продолжить/Отмена]; есть -- сразу этап 2.
    if not res.get("calibrated"):
        ft = ftype or "?"
        prompt_show(
            "Калибровка для %s отсутствует! Оценка времени будет "
            "произведена со значениями по умолчанию." % ft,
            buttons=[("Продолжить", "RESPOND MSG=%s" % CONTINUE_TOKEN,
                      "primary"),
                     ("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
        choice = wait_for_choice(
            PressWatcher((CONTINUE_TOKEN, CANCEL_TOKEN)), REDO_TIMEOUT)
        if choice != CONTINUE_TOKEN:
            prompt_show("Отменено: файл не изменён.")
            return 0

    # --- Этап 2: расчёт времени смены и вставка/обновление меток -----------
    prompt_show("Анализ работы IFS...",
                buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    if watcher.poll():
        prompt_show("Отменено: файл не изменён.")
        return 0
    try:
        n = mod.inject_markers(gcode, res["per_swap"])
        log("вставлено маркеров: %d" % n)
    except Exception as e:  # noqa: BLE001
        log("не удалось вставить маркеры: %s" % e)
        prompt_show("Не удалось посчитать время смены; пересчитываю без него.")

    # --- Этап 3: подсчёт времени печати ------------------------------------
    return run_estimate(real, args, gcode, version)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
