#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""print_estimator.py -- a drop-in wrapper for klipper_estimator.

Зачем. klipper_estimator считает только движения, которые видит в файле: он
не раскрывает макросы Klipper, поэтому смена филамента IFS стоит для него 0
секунд. Время смены считает этап 2 (ifs-swap-time.py) по формуле из живого
ifs.py и по калибровке (ifs_calibration.py). Эстиматор понимает ровно один
способ добавить это время:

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
маркеры должны стоять в файле ДО его запуска -- это и делает обёртка.

Структура «файл = этап» (spec plugin-analiz-faila-spec.md).

  1. analyze_file.py    -- этап 1: ХВОСТ файла за ОДИН проход (типы/цвета
     филамента, метка "уже обработан", заявленное слайсером число смен) +
     мост к калибровке. Драйвер по этому хвосту решает вариант A/B/C, не
     поднимая файл целиком.
  2. ifs-swap-time.py   -- этап 2: скан тела на T<n>, классификация по
     flush_volume и цена из калибровки; вставка маркеров
     ESTIMATOR_ADD_TIME после T<>.
  3. Этот файл          -- драйвер + окна Fluidd, этапы 3-4 внутри:
     этап 3 = запуск настоящего post-process, этап 4 = окно "Время печати" и
     маркер "; Processed by ifs_estimator <версия>" в конец файла.

Этапы (plugin-analiz-faila-spec.md).

  1. Чтение файла. БЕЗ окна читается хвост (типы/цвета/число смен/метка);
     сбой (нет analyze_file.py или не удалось прочитать) -> выход, эстиматор
     не запускается: без данных хвоста оценка недостоверна. Затем проверка
     хвоста на метки klipper_estimator/ifs_estimator. Метки есть -> окно
     "Оценка времени в этом файле уже произведена." [Повторить/Отмена].
     Повторить = пересчитать заново; Отмена = выйти, файл не менять. Затем
     по хвосту: сколько филаментов и одного ли они типа.
       - один филамент            -> этап 3;
       - разные типы              -> окно "...разные типы..." -> выход;
       - один тип, нет калибровки -> окно "Калибровка ... отсутствует!"
                                     [Продолжить/Отмена];
       - один тип, есть калибровка-> этап 2.
  2. Анализ работы IFS. Окно "Анализ работы IFS..." [Отмена]; расчёт времени
     смены и вставка/обновление меток ESTIMATOR_ADD_TIME после T<>. Файл
     пишется атомарно (temp + os.replace), поэтому отмена безопасна --
     файл остаётся как был. Отмена или сбой расчёта -> выход, файл не менять.
  3. Подсчёт времени печати. Окно "Подсчёт времени печати..." (без кнопок);
     запуск настоящего post-process.
  4. Результат. Окно "Время печати: <время>" и маркер
     "; Processed by ifs_estimator <версия>" в конец файла.

Кнопки окна.

  * Отмена -- на этапах 1 и 2 (файл ещё не изменён или пишется атомарно,
    прерывать безопасно). Кнопка шлёт G-код RESPOND MSG=PRINT_ESTIMATOR_CANCEL;
    обёртка видит его в /server/gcode_store. На этапах 3-4 кнопки отмены НЕТ:
    бинарник переписывает файл на месте, прерывание оставило бы его битым.

  * "Уже пересчитан". После успешного пересчёта обёртка дописывает в конец
    файла маркер "; Processed by ifs_estimator <версия>". Перед работой этап 1
    читает хвост: если там метка klipper_estimator или ifs_estimator,
    спрашивает "Оценка времени в этом файле уже произведена." кнопками
    Повторить (RESPOND MSG=PRINT_ESTIMATOR_REDO) и Отмена. Ответа нет за
    REDO_TIMEOUT секунд (или окно закрыли) -- файл оставляем как есть.

Идемпотентность: ifs-swap-time.py --inject сначала удаляет прежние маркеры с
тем же тегом KILN_OVERHEAD, так что повторный запуск не задваивает время.

Приоритет. Пересчёт 42 МБ файла -- тяжёлая работа для 2 ядер принтера.
Живой запуск через Fluidd идёт без nice/ionice, поэтому его фазы (чтение
хвоста, скан смен, вставка маркеров, запись метки и дочерний .real) поднимали
loadavg до ~2.3, конкурируя с Klipper/Moonraker. Теперь на пути post-process
обёртка понижает приоритет себе (os.nice) и запускает .real через nice/ionice.
Уровни: KILN_ESTIMATOR_NICE (по умолчанию 19), KILN_ESTIMATOR_IONICE
(по умолчанию 3). Нет nice/ionice -- работаем как раньше (best-effort).

Лицензия: MIT.

Установка (на принтере):
    cd /data/ad5x/printer_data/tools/klipper_estimator
    cp klipper_estimator_linux klipper_estimator_linux.real
    cp print_estimator.py    klipper_estimator_linux
    cp analyze_file.py       analyze_file.py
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

# Скрипты этапов: рядом с обёрткой, либо через окружение.
# Этап 1 (analyze_file.py) -- хвост/метка/типы; этап 2 (ifs-swap-time.py) --
# скан/классификация/маркеры.
STAGE1_ENV = "KILN_IFS_ANALYZE"
STAGE1_NAME = "analyze_file.py"
STAGE2_ENV = "KILN_IFS_SWAP"
STAGE2_NAME = "ifs-swap-time.py"

# Как вызывать расчёт: тот же интерпретатор, что и у обёртки.
PYTHON = os.environ.get("KILN_PYTHON", sys.executable or "python3")

# Понижение приоритета тяжёлых фаз. Живой пересчёт 42 МБ файла через Fluidd
# идёт без nice/ionice (в отличие от изолированного теста) и на 2 ядрах
# поднимает loadavg до ~2.3, мешая Klipper/Moonraker. Понижаем приоритет и
# самого процесса-обёртки (in-process фазы: чтение хвоста, скан смен, вставка
# маркеров, запись метки), и дочернего .real. Best-effort: нет nice/ionice --
# запускаем как есть. Уровни настраиваются окружением без правки файла.
NICE_LEVEL = int(os.environ.get("KILN_ESTIMATOR_NICE", "19"))
IONICE_CLASS = os.environ.get("KILN_ESTIMATOR_IONICE", "3")

# Окно в Fluidd: рисуется по action:prompt_* из API Moonraker.
MOONRAKER_URL = os.environ.get("KILN_MOONRAKER", "http://localhost:7125")
PROMPT_TITLE = "print-estimator"
HTTP_TIMEOUT = 5.0          # один POST/GET; сбой индикатора не критичен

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
DONE_MARKER = "; Processed by ifs_estimator %s"
# Байтовая версия: маркер пишем/ищем в бинарном режиме (без decode/encode на
# каждой из миллионов строк).
DONE_MARKER_RE_B = re.compile(rb"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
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


def stage_script(argv0, env, name):
    """Путь к скрипту этапа: из окружения, затем рядом с обёрткой."""
    path = os.environ.get(env)
    if path and os.path.isfile(path):
        return path
    here = os.path.abspath(argv0)
    cand = os.path.join(os.path.dirname(here), name)
    if os.path.isfile(cand):
        return cand
    return None


def script_version(script):
    """Версия из __version__ в скрипте этапа, иначе None. Читаем файл, не
    запуская скрипт: нужна одна строка."""
    if not script:
        return None
    try:
        with open(script, "r", errors="replace") as f:
            for line in f:
                m = VERSION_RE.match(line)
                if m:
                    return m.group(1)
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать версию скрипта: %s" % e)
    return None


def load_module(name, script):
    """Загружает скрипт этапа как модуль (обёртка сама -- не модуль, её имя
    без .py; имена скриптов через дефис)."""
    spec = importlib.util.spec_from_file_location(name, script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    """Этап 4: дописывает маркер '; Processed by ifs_estimator <v>' в конец,
    убрав прежние такие же. Блочно: старые маркеры вырезаются регекспом по
    целому блоку (C), файл не поднимается в память -- прежний
    read().splitlines() строил список из миллионов str и падал по OOM
    (баг 2). Пишем атомарно (временный + os.replace), чтобы обрыв не оставил
    файл битым."""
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


def _nice_prefix():
    """Префикс nice/ionice для дочернего процесса. [] если их нет рядом
    (best-effort: приоритет не критичен для корректности)."""
    pre = []
    if os.path.exists("/bin/nice") or os.path.exists("/usr/bin/nice"):
        pre += ["nice", "-n", str(NICE_LEVEL)]
    if os.path.exists("/bin/ionice") or os.path.exists("/usr/bin/ionice"):
        pre += ["ionice", "-c", IONICE_CLASS]
    return pre


def _low_priority_self():
    """Понизить приоритет самого процесса-обёртки: тяжёлые in-process фазы
    (чтение хвоста, скан смен, вставка маркеров, запись метки) не должны
    конкурировать с Klipper/Moonraker за 2 ядра. Best-effort."""
    try:
        os.nice(NICE_LEVEL)
    except Exception:  # noqa: BLE001
        pass


def run(real, args):
    return subprocess.run(_nice_prefix() + [real] + args).returncode


def run_estimate(real, args, gcode, version):
    """Этап 3: настоящий post-process (окно 'Подсчёт времени печати...').
    Этап 4: маркер '; Processed by ifs_estimator <v>' в конец файла и окно
    'Время печати: <...>'."""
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

    # Тяжёлый путь (пересчёт 42 МБ): понижаем приоритет обёртки, чтобы её
    # in-process фазы не поднимали нагрузку на 2 ядрах.
    _low_priority_self()

    stage1_script = stage_script(argv0, STAGE1_ENV, STAGE1_NAME)
    stage2_script = stage_script(argv0, STAGE2_ENV, STAGE2_NAME)
    # Версия для маркера: из модуля анализа (этап 2), иначе этап 1.
    version = script_version(stage2_script) or script_version(stage1_script)
    name = os.path.basename(gcode)

    # --- Этап 1: хвост за один проход (метка, типы, цвета, число смен) -----
    watcher = PressWatcher((CANCEL_TOKEN,))
    if stage1_script is None:
        log("analyze_file.py не найден")
        prompt_show("analyze_file.py не найден — оценка времени невозможна.")
        return 0
    #prompt_show("Анализ файла — %s..." % name,
                #buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    try:
        s1 = load_module("analyze_file", stage1_script)
        meta = s1.read_meta(gcode)
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать хвост файла: %s" % e)
        prompt_show("Не удалось прочитать файл — оценка времени невозможна.")
        return 0

    if watcher.poll():
        prompt_show("Отменено: файл не изменён.")
        return 0

    # --- Этап 1.2: проверка хвоста на метки --------------------------------
    if meta["processed"]:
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

    # --- Этап 1.3: вариант A/B/C по хвосту (без полного прохода) -----------
    types = meta["types"] or []
    ftype = s1.norm_type(types[0]) if types else ""
    distinct = sorted({t for t in (s1.norm_type(x) for x in types) if t})
    declared = meta["swaps"]

    # Вариант В: в файле филаменты разных типов -- работа не продолжается.
    if len(distinct) > 1:
        prompt_show("В файле обнаружены разные типы филамента: %s. "
                    "Оценка времени невозможна." % ", ".join(distinct))
        return 0

    # Вариант А: один филамент (одноцветная печать; слайсер не заявил смен) ->
    # сразу этап 3.
    if not declared:
        return run_estimate(real, args, gcode, version)

    # Вариант Б: несколько филаментов одного типа. Нет калибровки -- окно с
    # предупреждением [Продолжить/Отмена]; есть -- сразу этап 2.
    times_map, calibrated = s1.get_times(ftype)
    if not calibrated:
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

    if stage2_script is None:
        log("ifs-swap-time.py не найден")
        prompt_show("ifs-swap-time.py не найден — оценка времени невозможна.")
        return 0

    # --- Этап 2: расчёт времени смены и вставка/обновление меток -----------
    prompt_show("Анализ работы IFS...",
                buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    if watcher.poll():
        prompt_show("Отменено: файл не изменён.")
        return 0
    try:
        s2 = load_module("ifs_swap_time", stage2_script)
        res = s2.analyze_file(gcode, meta=meta, log=log)
        n = s2.inject_markers(gcode, res["per_swap"])
        log("вставлено маркеров: %d" % n)
    except Exception as e:  # noqa: BLE001
        log("не удалось посчитать время смены: %s" % e)
        prompt_show("Не удалось посчитать время смены — оценка времени "
                    "невозможна.")
        return 0

    # --- Этапы 3-4: подсчёт времени печати и результат ---------------------
    return run_estimate(real, args, gcode, version)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
