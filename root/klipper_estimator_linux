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
распознаёт как команду окна. Обновлений ровно три, по фазам: считаю время
смены филамента -> пересчитываю время печати -> готово. Окно закрывает сам
пользователь; если Moonraker недоступен, индикатор молча пропускается --
пересчёт важнее окна.

Кнопки окна.

  * Отмена -- только на фазе ifs-swap-time.py. Эта фаза пишет файл атомарно
    (write_atomic: временный файл + os.replace), поэтому её безопасно
    прервать. Кнопка шлёт G-код RESPOND MSG=PRINT_ESTIMATOR_CANCEL; обёртка
    видит его в /server/gcode_store и убивает расчёт. На фазе реального
    post-process кнопки отмены НЕТ: бинарник переписывает файл на месте, и
    прерывание оставило бы его битым.

  * "Уже пересчитан". После успешного пересчёта обёртка дописывает в конец
    файла маркер "; Processed by ifs_estimator <версия>". Перед работой она
    читает хвост файла (64 КБ): если маркер там, спрашивает "пересчитать
    заново?" кнопками Пересчитать (RESPOND MSG=PRINT_ESTIMATOR_REDO) и
    Отмена. Ответа нет за REDO_TIMEOUT секунд (или окно закрыли) -- файл
    оставляем как есть. Ответ на нажатие читается из /server/gcode_store по
    полю time, поэтому старые нажатия не засчитываются.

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

import json
import os
import re
import subprocess
import sys
import time
import urllib.request

REAL_SUFFIX = ".real"
SUBCOMMANDS = ("estimate", "post-process")

# Скрипт расчёта времени смены: рядом с обёрткой, либо через окружение.
SWAP_SCRIPT_ENV = "KILN_IFS_SWAP"
SWAP_SCRIPT_NAME = "ifs-swap-time.py"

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

# Сколько ждать ответа в диалоге "уже пересчитан". Нет ответа (или закрыли
# окно) -- ничего не делаем. Задаётся окружением, чтобы менять без правки.
REDO_TIMEOUT = float(os.environ.get("KILN_ESTIMATOR_REDO_TIMEOUT", "60"))
# Как часто опрашивать gcode_store на нажатие кнопки.
POLL_INTERVAL = float(os.environ.get("KILN_ESTIMATOR_POLL", "1.0"))

# Маркер "файл уже пересчитан print-estimator". Лежит в хвосте файла.
TAIL_BYTES = 65536
DONE_MARKER_RE = re.compile(r"^;\s*Processed by ifs_estimator\s+(\S+)\s*$")
DONE_MARKER = "; Processed by ifs_estimator %s"
VERSION_RE = re.compile(r'^\s*__version__\s*=\s*["\']([^"\']+)["\']')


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
    """Версия из __version__ в ifs-swap-time.py, иначе None. Читаем файл, не
    запуская скрипт: он тяжёлый, а нужна одна строка."""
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


def write_done_marker(gcode, version):
    """Дописывает маркер '; Processed by ifs_estimator <v>' в конец, убрав
    прежние такие же. Пишем атомарно (временный + os.replace), чтобы обрыв не
    оставил файл битым."""
    try:
        with open(gcode, "r", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception as e:  # noqa: BLE001
        log("не удалось прочитать файл для маркера: %s" % e)
        return
    lines = [ln for ln in lines if not DONE_MARKER_RE.match(ln.strip())]
    lines.append(DONE_MARKER % version)
    tmp = "%s.kiln-est.%d.tmp" % (gcode, os.getpid())
    try:
        with open(tmp, "wb") as f:
            f.write(("\n".join(lines) + "\n").encode("utf-8"))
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


def inject_swap_time(script, gcode, watcher=None):
    """Вставляет маркеры ESTIMATOR_ADD_TIME после каждой T<> через
    ifs-swap-time.py --inject (правка файла на месте, атомарно). Возвращает:
    'ok', 'cancelled' (нажата Отмена), 'timeout' (лимит INJECT_TIMEOUT) или
    'error'. Любая ошибка -- файл не портим, идём дальше как есть."""
    cmd = [PYTHON, script, gcode, "--inject"] + SWAP_EXTRA
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except Exception as e:  # noqa: BLE001
        log("не удалось запустить расчёт времени смены: %s" % e)
        return "error"
    start = time.time()
    while proc.poll() is None:
        if time.time() - start > INJECT_TIMEOUT:
            _kill(proc)
            log("ifs-swap-time.py не уложился в %d с" % INJECT_TIMEOUT)
            return "timeout"
        if watcher is not None and watcher.poll():
            _kill(proc)
            log("расчёт времени смены отменён пользователем")
            return "cancelled"
        time.sleep(POLL_INTERVAL)
    out, err = proc.communicate()
    out = out.decode("utf-8", "replace").strip()
    err = err.decode("utf-8", "replace").strip()
    if err:
        log(err)
    if proc.returncode != 0:
        log("ifs-swap-time.py завершился с кодом %d" % proc.returncode)
        return "error"
    # Последняя строка отчёта -- про записанные маркеры; показываем её.
    if out:
        log(out.splitlines()[-1])
    return "ok"


def run(real, args):
    return subprocess.run([real] + args).returncode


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

    # Уже пересчитано этим плагином? Спрашиваем, пересчитывать ли заново.
    prev = processed_version(gcode)
    if prev is not None:
        prompt_show(
            "Этот файл уже пересчитан print-estimator (v%s).\n"
            "Пересчитать заново?" % prev,
            buttons=[("Пересчитать", "RESPOND MSG=%s" % REDO_TOKEN, "primary"),
                     ("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
        choice = wait_for_choice(PressWatcher((REDO_TOKEN, CANCEL_TOKEN)),
                                 REDO_TIMEOUT)
        if choice != REDO_TOKEN:
            prompt_show("Пропущено: файл оставлен как есть.")
            return 0

    # Фаза 1: время смены. Кнопка Отмена -- эта фаза пишет файл атомарно,
    # прервать безопасно. На реальном post-process кнопки отмены нет.
    prompt_show("Считаю время смены филамента (IFS)...",
                buttons=[("Отмена", "RESPOND MSG=%s" % CANCEL_TOKEN, "error")])
    if script is None:
        log("ifs-swap-time.py не найден, работаю без времени смены")
    else:
        res = inject_swap_time(script, gcode, PressWatcher((CANCEL_TOKEN,)))
        if res == "cancelled":
            prompt_show("Отменено: файл не изменён.")
            return 0
        if res == "timeout":
            prompt_show("Расчёт времени смены не уложился в лимит; "
                        "пересчитываю без него.")

    # Фаза 2: реальный пересчёт M73.
    prompt_show("Пересчитываю время печати...")
    rc = run(real, args)

    if rc == 0:
        if version:
            write_done_marker(gcode, version)
        mins = total_minutes(gcode)
        if mins is not None:
            prompt_show("Готово: время печати ~%d мин (%.1f ч)."
                        % (mins, mins / 60.0))
        else:
            prompt_show("Готово.")
    else:
        prompt_show("Пересчёт завершился с ошибкой (код %d)." % rc)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
