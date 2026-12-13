#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""i18n.py -- the language of the Fluidd prompt windows.

The plugin speaks two languages: Russian and English. The language comes from
the HelixScreen UI setting, so the plugin's windows match what the owner sees
on the printer's screen. HelixScreen keeps it in
/data/ad5x/helixscreen/config/settings.json under the "language" key: "ru" ->
Russian; anything else (or an unreadable file) -> English.

The language is frozen at install time: root/install.sh reads HelixScreen's
setting once and writes it to the i18n_lang file next to this module; the
runtime only reads that file (never settings.json), so the windows keep the
language until the plugin is installed or updated again. No i18n_lang file
(never installed, or removed) means English.

The language is read once per process and cached. The catalog is a
gettext-style dict, KEY -> {"ru": ..., "en": ...}; T(key, **kw) returns the
string for the active language, formatted with kw (named placeholders, e.g.
%(type)s). Keys are stable and shared by print_estimator.py (the wrapper) and
ifs_calibration.py -- both import this module from the same directory, where
root/install.sh copies it next to them.

Only the user-facing window text lives here. The button tokens the wrapper
watches for in /server/gcode_store (PRINT_ESTIMATOR_*) are protocol, never
translated.
"""
import json
import os

# HelixScreen's UI settings; the "language" key holds the selected language.
# KILN_HELIX_SETTINGS overrides the path (tests, a moved install).
SETTINGS_PATHS = (
    os.environ.get("KILN_HELIX_SETTINGS"),
    "/data/ad5x/helixscreen/config/settings.json",
)

# The frozen language: written by install.sh at install/update time, read by
# the runtime (never settings.json again). KILN_I18N_LANG_FILE moves it;
# KILN_I18N_LANG forces the value (tests, a dev run from the repo).
LANG_FILE = os.environ.get("KILN_I18N_LANG_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "i18n_lang")

# Window strings, key -> {language: text}. Named placeholders in the text.
CATALOG = {
    # --- Shared buttons ----------------------------------------------------
    "btn_cancel": {"ru": "Отмена", "en": "Cancel"},
    "btn_continue": {"ru": "Продолжить", "en": "Continue"},
    "btn_repeat": {"ru": "Повторить", "en": "Repeat"},

    # --- print_estimator.py (the wrapper) ---------------------------------
    "pe_estimating": {"ru": "Подсчёт времени печати...",
                      "en": "Estimating print time..."},
    "pe_failed": {"ru": "Пересчёт завершился с ошибкой (код %(code)d).",
                  "en": "Re-estimation failed (code %(code)d)."},
    "pe_print_time": {"ru": "Время печати: %(time)s",
                      "en": "Print time: %(time)s"},
    "pe_done": {"ru": "Готово.", "en": "Done."},
    "pe_analysing_file": {"ru": "Анализ файла — %(name)s...",
                          "en": "Analysing the file — %(name)s..."},
    "pe_no_stage1": {
        "ru": "analyze_file.py не найден — оценка времени невозможна.",
        "en": "analyze_file.py not found — time estimation impossible."},
    "pe_read_failed": {
        "ru": "Не удалось прочитать файл — оценка времени невозможна.",
        "en": "Failed to read the file — time estimation impossible."},
    "pe_cancelled": {"ru": "Отменено: файл не изменён.",
                     "en": "Cancelled: the file is unchanged."},
    "pe_already": {"ru": "Оценка времени в этом файле уже произведена.",
                   "en": "This file has already been time-estimated."},
    "pe_mixed_types": {
        "ru": "В файле обнаружены разные типы филамента: %(types)s. "
              "Оценка времени невозможна.",
        "en": "The file contains different filament types: %(types)s. "
              "Time estimation impossible."},
    "pe_no_calibration": {
        "ru": "Калибровка для %(type)s отсутствует! Оценка времени будет "
              "произведена со значениями по умолчанию.",
        "en": "No calibration for %(type)s! The estimate will use the "
              "default values."},
    "pe_no_stage2": {
        "ru": "ifs-swap-time.py не найден — оценка времени невозможна.",
        "en": "ifs-swap-time.py not found — time estimation impossible."},
    "pe_analysing_ifs": {"ru": "Анализ работы IFS...",
                         "en": "Analysing IFS work..."},
    "pe_swap_failed": {
        "ru": "Не удалось посчитать время смены — оценка времени невозможна.",
        "en": "Failed to compute the swap time — time estimation "
              "impossible."},

    # --- ifs_calibration.py (window text) ---------------------------------
    "cal_moonraker_failed": {"ru": "Не удалось связаться с Moonraker: %(err)s",
                             "en": "Failed to reach Moonraker: %(err)s"},
    "cal_printing": {
        "ru": "Идёт печать -- калибровка невозможна.",
        "en": "A print is in progress — calibration impossible."},
    "cal_confirm": {
        "ru": "Калибровка для %(type)s\nВо время калибровки будет запущена "
              "тестовая смена филамента, убедитесь что платформа свободна!",
        "en": "Calibration for %(type)s\nA test filament change will run "
              "during calibration; make sure the bed is clear!"},
    "cal_cancelled": {"ru": "Калибровка отменена.",
                      "en": "Calibration cancelled."},
    "cal_running": {
        "ru": "Калибровка %(type)s: идёт тестовая смена филамента...",
        "en": "Calibration %(type)s: the test filament change is running..."},
    "cal_error": {"ru": "Ошибка калибровки: %(err)s",
                  "en": "Calibration error: %(err)s"},
    "cal_done": {
        "ru": "Калибровка %(type)s завершена: светл.→тёмн. %(l2d).1f с, "
              "тёмн.→светл. %(d2l).1f с, без продувки %(nopurge).1f с.",
        "en": "Calibration %(type)s finished: light→dark %(l2d).1f s, "
              "dark→light %(d2l).1f s, no purge %(nopurge).1f s."},

    # --- ifs_calibration.py (prerequisites messages) ----------------------
    "cal_cant": {
        "ru": "Калибровка невозможна! Убедитесь что в принтер загружено "
              "минимум 2 филамента %(type)s. Сейчас: %(now)s",
        "en": "Calibration impossible! Make sure at least 2 filaments of "
              "%(type)s are loaded. Now: %(now)s"},
    "cal_need_one_type": {
        "ru": "Для калибровки нужно минимум 2 филамента ОДНОГО типа "
              "(физически вставленных). Сейчас: %(now)s",
        "en": "Calibration needs at least 2 filaments of ONE type "
              "(physically inserted). Now: %(now)s"},
    "cal_untyped": {
        "ru": ". Во вставленных слотах %(slots)s тип не указан -- задайте "
              "материал",
        "en": ". Inserted slots %(slots)s have no type — set the material"},
    "cal_type_slots": {
        "ru": "Калибровка типа %(type)s по слотам %(a)d и %(b)d "
              "(температура %(temp)s).",
        "en": "Calibrating type %(type)s using slots %(a)d and %(b)d "
              "(temperature %(temp)s)."},
    "cal_slot": {"ru": "slot %(c)d: %(state)s",
                 "en": "slot %(c)d: %(state)s"},
    "cal_slot_empty": {"ru": "пусто", "en": "empty"},
    "cal_slot_untyped": {"ru": "тип не задан", "en": "type not set"},
    "cal_slot_no_filament": {"ru": "%(type)s (нет филамента)",
                             "en": "%(type)s (no filament)"},
}

_lang = None


def detect_language(paths=SETTINGS_PATHS):
    """'ru' when HelixScreen's UI language is Russian, else 'en'.

    Reads the first readable settings file (json) and takes its "language"
    key. Anything not starting with "ru" -- and a missing/corrupt file -- is
    English. Never raises.
    """
    for path in paths:
        if not path:
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (IOError, OSError, ValueError):
            continue
        lang = data.get("language") if isinstance(data, dict) else None
        if isinstance(lang, str) and lang.strip():
            return "ru" if lang.strip().lower().startswith("ru") else "en"
    return "en"


def _read_lang_file():
    """'ru' or 'en' from the frozen i18n_lang file; 'en' when it is absent.

    install.sh writes the file at install/update time. KILN_I18N_LANG forces
    the value (tests, a dev run from the repo).
    """
    forced = os.environ.get("KILN_I18N_LANG")
    if forced:
        return "ru" if forced.strip().lower().startswith("ru") else "en"
    try:
        with open(LANG_FILE, "r", encoding="utf-8") as fh:
            val = fh.read().strip().lower()
    except (IOError, OSError):
        return "en"
    return "ru" if val.startswith("ru") else "en"


def language():
    """The frozen language, read once per process and cached.

    The i18n_lang file is written by install.sh at install/update time; it is
    NOT re-detected per run. No file -> English.
    """
    global _lang
    if _lang is None:
        _lang = _read_lang_file()
    return _lang


def T(key, **kw):
    """The string for key in the active language, formatted with kw.

    A missing key falls back to the English text, then to the key itself, so
    a typo shows up instead of raising.
    """
    entry = CATALOG.get(key) or {}
    text = entry.get(language()) or entry.get("en") or key
    return text % kw if kw else text
