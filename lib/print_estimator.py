#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kiln-ifs-overhead.py -- a drop-in wrapper for klipper_estimator.

Зачем. klipper_estimator считает только движения, которые видит в файле: он
не раскрывает макросы Klipper, поэтому смена филамента IFS стоит для него 0
секунд. Время смены умеет считать ifs-swap-time.py (по живому ifs.py и
состоянию Moonraker). Эстиматор понимает ровно один способ добавить это время:

    ; ESTIMATOR_ADD_TIME <секунды> <описание>

Этот файл ставится *вместо* реального бинарника: настоящий переименован в
klipper_estimator_linux.real рядом, а Moonraker продолжает вызывать обычный
путь. Все аргументы передаются как есть, поэтому estimate, post-process,
dump-config и --version работают как раньше.

Когда срабатывает авто-пересчёт при загрузке файла из слайсера. Moonraker
регистрирует gcode processor (analysis.py -> proc_config):

    klipper_estimator_linux --config_file <cfg> post-process <файл>

то есть при загрузке вызывается именно post-process. Он перезаписывает
M73 P<процент> R<минуты> по бегущему времени. Поэтому маркеры должны стоять
в файле ДО его запуска -- это и делает обёртка:

  1. ifs-swap-time.py --inject <файл>  -> маркер ESTIMATOR_ADD_TIME сразу
     после каждой строки T<N> (время смены в этой точке);
  2. реальный post-process <файл>      -> пересчитывает M73.

Маркер после каждой T<> (а не один агрегатный в начале) нужен, чтобы
прогресс не скакал: время растёт по мере печати, M73 стартует с P0.

Почему не один маркер в начале. klipper_estimator разбивает файл на
несколько "Runs", когда встречает маркер после уже посчитанных движений, а
Moonraker [analysis] читает только sequences[0]. Один маркер в начале дал бы
скачок M73 в момент старта печати. Распределённые маркеры этого не дают.

Идемпотентность: ifs-swap-time.py --inject сначала удаляет прежние маркеры с
тем же тегом KILN_OVERHEAD, так что повторный запуск не задваивает время.

Лицензия: MIT.

Установка (на принтере):
    cd /data/ad5x/printer_data/tools/klipper_estimator
    cp klipper_estimator_linux klipper_estimator_linux.real
    cp kiln-ifs-overhead.py  klipper_estimator_linux
    cp ifs-swap-time.py      ifs-swap-time.py
    chmod +x klipper_estimator_linux klipper_estimator_linux.real
"""

import os
import subprocess
import sys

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


def inject_swap_time(script, gcode):
    """Вставляет маркеры ESTIMATOR_ADD_TIME после каждой T<> через
    ifs-swap-time.py --inject (правка файла на месте). Возвращает True при
    успехе. Любая ошибка -> False (файл не портим, идём дальше как есть)."""
    cmd = [PYTHON, script, gcode, "--inject"] + SWAP_EXTRA
    try:
        ret = subprocess.run(cmd, capture_output=True, timeout=300)
    except Exception as e:  # noqa: BLE001
        log("не удалось запустить расчёт времени смены: %s" % e)
        return False
    out = ret.stdout.decode("utf-8", "replace").strip()
    err = ret.stderr.decode("utf-8", "replace").strip()
    if err:
        log(err)
    if ret.returncode != 0:
        log("ifs-swap-time.py завершился с кодом %d" % ret.returncode)
        return False
    # Последняя строка отчёта -- про записанные маркеры; показываем её.
    if out:
        last = out.splitlines()[-1]
        log(last)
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
    if sub == "post-process":
        script = swap_script(argv0)
        if script is None:
            log("ifs-swap-time.py не найден, работаю без времени смены")
        else:
            inject_swap_time(script, gcode)

    return run(real, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
