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
распознаёт как команду окна. Текст обновляется по фазам, а во время расчёта
времени смены -- ещё и по секундам. Окно закрывает сам пользователь; если
Moonraker недоступен, индикатор молча пропускается -- пересчёт важнее окна.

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
HTTP_TIMEOUT = 5.0          # один POST; сбой индикатора не критичен
INJECT_TIMEOUT = 300        # потолок на ifs-swap-time.py (как раньше)
PROGRESS_INTERVAL = 5       # как часто обновлять секунды в окне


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


def prompt_show(lines):
    """Показать/обновить окно action:prompt в Fluidd. begin сбрасывает
    прежнее содержимое, поэтому обновление -- это те же команды заново.
    Сбой индикатора не должен ломать пересчёт, поэтому всё в try."""
    if isinstance(lines, str):
        lines = [lines]
    parts = ['RESPOND TYPE=command MSG="action:prompt_begin %s"' % PROMPT_TITLE]
    for line in lines:
        parts.append('RESPOND TYPE=command MSG="action:prompt_text %s"'
                     % _clean(line))
    parts.append('RESPOND TYPE=command MSG="action:prompt_show"')
    try:
        _post_script("\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log("не удалось обновить окно в Fluidd: %s" % e)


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


def inject_swap_time(script, gcode, on_progress=None):
    """Вставляет маркеры ESTIMATOR_ADD_TIME после каждой T<> через
    ifs-swap-time.py --inject (правка файла на месте). on_progress(elapsed)
    зовётся примерно раз в PROGRESS_INTERVAL секунд. Возвращает True при
    успехе. Любая ошибка -> False (файл не портим, идём дальше как есть)."""
    cmd = [PYTHON, script, gcode, "--inject"] + SWAP_EXTRA
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except Exception as e:  # noqa: BLE001
        log("не удалось запустить расчёт времени смены: %s" % e)
        return False
    start = time.monotonic()
    next_tick = PROGRESS_INTERVAL
    while proc.poll() is None:
        elapsed = time.monotonic() - start
        if elapsed > INJECT_TIMEOUT:
            proc.kill()
            proc.wait()
            log("ifs-swap-time.py не успел за %d с" % INJECT_TIMEOUT)
            return False
        if on_progress is not None and elapsed >= next_tick:
            next_tick += PROGRESS_INTERVAL
            try:
                on_progress(int(elapsed))
            except Exception as e:  # noqa: BLE001
                log("индикатор сбоил: %s" % e)
        time.sleep(1)
    out, err = proc.communicate()
    out = out.decode("utf-8", "replace").strip()
    err = err.decode("utf-8", "replace").strip()
    if err:
        log(err)
    if proc.returncode != 0:
        log("ifs-swap-time.py завершился с кодом %d" % proc.returncode)
        return False
    # Последняя строка отчёта -- про записанные маркеры; показываем её.
    if out:
        log(out.splitlines()[-1])
    return True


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

    name = os.path.basename(gcode)
    script = swap_script(argv0)
    if script is None:
        log("ifs-swap-time.py не найден, работаю без времени смены")
        prompt_show(["Файл: %s" % name,
                     "Расчёт времени смены филамента недоступен, "
                     "считаю как есть..."])
    else:
        prompt_show(["Файл: %s" % name,
                     "Считаю время смены филамента (IFS)..."])
        inject_swap_time(
            script, gcode,
            on_progress=lambda s: prompt_show(
                ["Файл: %s" % name,
                 "Считаю время смены филамента (IFS)... %d с" % s]))

    prompt_show(["Файл: %s" % name, "Пересчитываю время печати..."])
    rc = run(real, args)

    if rc == 0:
        mins = total_minutes(gcode)
        if mins is not None:
            prompt_show(["Файл: %s" % name,
                         "Готово: время печати ~%d мин (%.1f ч)."
                         % (mins, mins / 60.0)])
        else:
            prompt_show(["Файл: %s" % name, "Готово."])
    else:
        prompt_show(["Файл: %s" % name,
                     "Пересчёт завершился с ошибкой (код %d)." % rc])
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
