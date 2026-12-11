#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ifs-swap-time.py -- estimate the filament-change time of an AD5X G-code file.

It runs ON the printer. Nothing about the machine is baked into this file:
every value is read at start-up, from the two places the printer itself uses.

  1. Moonraker (default http://localhost:7125), the same live state Klipper
     serves:
       * [ifs] scalars and the *_gcode templates  -> configfile=settings
       * the tuned ifs_* values                   -> save_variables
       * colors, tool_map, tune, mode             -> printer.ifs
       * max_velocity/max_accel/max_z_*           -> printer + toolhead
       * axis_maximum (the print area)            -> toolhead
       * feeder/selector velocity and accel       -> manual_stepper settings
       * _PURGE_BOX_POS, _IFS_STATE, _AD5X_UNIT   -> their gcode_macro objects
  2. The installed module /usr/lib/klipper/klippy/extras/ifs.py (--ifs-py):
       * flush_volume()/stock_color_quirk()       -> the real formula, imported
       * MCU_FEED_STEP_TIME and the MANUAL_STEPPER literals inside
         _home_selector/_select/_release/_mcu_feed -> parsed from the source

So if push_length, a tuned distance, a colour, a stepper speed or the module
itself changes, the next run picks it up; there is no snapshot to go stale.

It counts the tool changes in the G-code, then replays what ifs.py actually
does in _swap()/_prime(): before_gcode, cut_gcode, unload, select, load, then
the purge rounds (or the prime), then after_gcode. Movement inside the
templates is timed with a trapezoidal profile (max_velocity/max_accel), the
IFS feeds at their configured mm/min.

Usage (on the printer):
    python3 ifs-swap-time.py FILE.gcode
    python3 ifs-swap-time.py FILE.gcode --verbose
    python3 ifs-swap-time.py FILE.gcode --url http://localhost:7125
    python3 ifs-swap-time.py FILE.gcode --ifs-py /path/to/ifs.py
    python3 ifs-swap-time.py FILE.gcode --json dump.json   # offline dump
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sys
import urllib.parse
import urllib.request

DEFAULT_URL = "http://localhost:7125"
DEFAULT_IFS_PY = "/usr/lib/klipper/klippy/extras/ifs.py"

# Версия нужна обёртке klipper_estimator_linux: она пишет в G-код маркер
# "; Processed by ifs_estimator <версия>", чтобы отличать уже пересчитанный
# этим плагином файл (и спрашивать, пересчитывать ли заново).
__version__ = "1.1"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

class NS(dict):
    """dict with attribute access, for template rendering."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            return None


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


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


def trap_time(distance, vmax, accel, vstart=0.0, vend=0.0):
    """Time for one axis move: trapezoid (or triangle) at |distance|, with
    the speed capped by vmax (mm/min) and the acceleration (mm/s^2). vstart
    and vend are the entry/exit speeds in mm/min. Returns seconds."""
    d = abs(distance)
    if d <= 1e-9:
        return 0.0
    v = max(0.0, vmax) / 60.0          # mm/s
    a = max(1e-6, accel)
    vs = max(0.0, vstart) / 60.0
    ve = max(0.0, vend) / 60.0
    if v <= vs:
        v = vs
    if v <= ve:
        v = ve
    d_acc = (v * v - vs * vs) / (2.0 * a)
    d_dec = (v * v - ve * ve) / (2.0 * a)
    if d_acc + d_dec > d:
        peak2 = (2.0 * a * d + vs * vs + ve * ve) / 2.0
        peak = math.sqrt(max(peak2, 0.0))
        return (peak - vs) / a + (peak - ve) / a
    t = (v - vs) / a + (d - d_acc - d_dec) / v + (v - ve) / a
    return t


# ---------------------------------------------------------------------------
# Tiny Jinja subset: {% set %} / {% if %} / {% else %} / {% endif %}, with
# the expressions the [ifs] templates use. Variables come from a context
# dict; anything unknown renders empty, as Jinja would for None.
# ---------------------------------------------------------------------------

class Renderer:
    """Renders the small Jinja subset the [ifs] templates use. Klipper
    templates interpolate with single braces ({expr}) and use the filters
    default/float/int/round/min/max; blocks are {% set %} and {% if %}."""

    def __init__(self, ctx):
        self.ctx = ctx

    def render(self, template):
        if not template:
            return []
        lines = template.splitlines()
        out, _ = self._block(lines, 0, {})
        return out

    def _eval(self, expr, local):
        parts = self._split_filters(expr.strip())
        val = self._eval_base(parts[0], local)
        for f in parts[1:]:
            val = self._filter(val, f.strip(), local)
        return val

    @staticmethod
    def _split_filters(expr):
        parts, depth, cur = [], 0, ""
        for ch in expr:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            if ch == "|" and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        parts.append(cur)
        return parts

    def _eval_base(self, expr, local):
        scope = dict(self.ctx)
        scope.update(local)
        try:
            return eval(expr, {"__builtins__": {}}, scope)  # noqa: S307
        except Exception:
            try:
                return eval(expr, {"__builtins__": {}},
                            dict(scope, **{n: None for n in self._names(expr)}))
            except Exception:
                return None

    @staticmethod
    def _names(expr):
        return set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr))

    def _filter(self, val, spec, local):
        m = re.match(r"(\w+)\s*(?:\((.*)\))?$", spec, re.S)
        if not m:
            return val
        name, arg = m.group(1), m.group(2)
        if name == "default":
            if val is None or val == "":
                return self._eval_base(arg or "None", local)
            return val
        try:
            if name == "float":
                return float(val)
            if name == "int":
                return int(float(val))
            if name == "round":
                return int(round(float(val)))
            if name == "abs":
                return abs(float(val))
            if name == "min":
                return min(val)
            if name == "max":
                return max(val)
        except (TypeError, ValueError):
            return 0
        return val

    def _interp(self, text, local):
        out, pos = [], 0
        for m in re.finditer(r"\{\{(.*?)\}\}|\{(.*?)\}", text):
            out.append(text[pos:m.start()])
            expr = m.group(1) if m.group(1) is not None else m.group(2)
            out.append(self._string(self._eval(expr, local)))
            pos = m.end()
        out.append(text[pos:])
        return "".join(out)

    @staticmethod
    def _string(val):
        if val is None:
            return ""
        if isinstance(val, bool):
            return "1" if val else "0"
        if isinstance(val, float):
            return "%g" % val
        return str(val)

    def _block(self, lines, i, local):
        out = []
        while i < len(lines):
            line = lines[i]
            s = line.strip()
            m = re.match(r"\{%-?\s*set\s+(\w+)\s*=\s*(.*?)\s*-?%\}", s)
            if m:
                local = dict(local)
                local[m.group(1)] = self._eval(m.group(2), local)
                i += 1
                continue
            m = re.match(r"\{%-?\s*if\s+(.*?)\s*-?%\}", s)
            if m:
                cond = self._eval(m.group(1), local)
                truthy = bool(cond) and cond not in (0, "", None, [], {})
                body, i = self._block(lines, i + 1, dict(local))
                else_body = []
                if i < len(lines) and re.match(r"\{%-?\s*else\s*-?%\}", lines[i].strip()):
                    else_body, i = self._block(lines, i + 1, dict(local))
                if i < len(lines) and re.match(r"\{%-?\s*endif\s*-?%\}", lines[i].strip()):
                    i += 1
                out.extend(body if truthy else else_body)
                continue
            if re.match(r"\{%-?\s*(else|endif)\s*-?%\}", s):
                return out, i
            if "{" in line:
                out.append(self._interp(line, local))
            else:
                out.append(line)
            i += 1
        return out, i


# ---------------------------------------------------------------------------
# Movement model
# ---------------------------------------------------------------------------

class Machine:
    """Tracks the toolhead as the templates move it, and adds up the time of
    every move. Only the axes the templates touch are modelled: X/Y/Z at the
    printer's own speed limits, E at the IFS/extruder feed speed."""

    def __init__(self, cfg):
        self.motion = cfg["motion"]
        self.x = self.y = self.z = 0.0
        self.e = 0.0
        self.absolute = True
        self.absolute_e = True
        self.time = 0.0
        self._last_f = None
        self._last_v = 0.0
        self.phases = []

    def set_pos(self, x=None, y=None, z=None):
        if x is not None:
            self.x = x
        if y is not None:
            self.y = y
        if z is not None:
            self.z = z

    def _cap(self, f):
        # Klipper's max_velocity is mm/s; G-code F is mm/min.
        f = num(f, None)
        vmax = self.motion["max_velocity"] * 60.0
        if f is None or f <= 0:
            return vmax
        return min(f, vmax)

    def gcode(self, line, feeds=None):
        """Feed one rendered G-code line. feeds: the mm/min speed to use for
        a bare 'G1 E...' that carries no F (the IFS feed speed)."""
        s = line.strip()
        if not s or s.startswith(";"):
            return
        parts = s.split()
        cmd = parts[0].upper()
        args = {}
        for p in parts[1:]:
            m = re.match(r"([A-Za-z])(-?[0-9.]+)", p)
            if m:
                args[m.group(1).upper()] = float(m.group(2))
        if cmd == "G90":
            self.absolute = True
        elif cmd == "G91":
            self.absolute = False
        elif cmd == "M82":
            self.absolute_e = True
        elif cmd == "M83":
            self.absolute_e = False
        elif cmd == "G4":
            ms = args.get("P", args.get("S", 0) * 1000.0)
            self.time += num(ms) / 1000.0
        elif cmd in ("G0", "G1"):
            self._move(args, feeds)
        elif cmd in ("M400", "M106", "M107", "M104", "M109", "M140", "M190",
                     "M204", "G92", "SAVE_GCODE_STATE", "RESTORE_GCODE_STATE",
                     "SET_GCODE_VARIABLE", "SET_FILAMENT_SENSOR"):
            pass  # waits are already modelled; heater waits are ~0 in a swap

    def _move(self, args, feeds):
        dx = dy = dz = de = 0.0
        if self.absolute:
            if "X" in args:
                dx = args["X"] - self.x
            if "Y" in args:
                dy = args["Y"] - self.y
            if "Z" in args:
                dz = args["Z"] - self.z
        else:
            dx, dy, dz = args.get("X", 0.0), args.get("Y", 0.0), args.get("Z", 0.0)
        if "E" in args:
            if self.absolute_e:
                de = args["E"] - self.e
            else:
                de = args["E"]
        f = args.get("F")
        if f is None and de and not (dx or dy or dz):
            f = feeds
        f = self._cap(f)
        dist = math.hypot(dx, dy)
        t = trap_time(dist, f, self.motion["max_accel"],
                      self._last_v, self._last_v)
        if abs(dz) > 1e-9:
            zf = min(f, self.motion["max_z_velocity"] * 60.0)
            tz = trap_time(dz, zf, self.motion["max_z_accel"], 0.0, 0.0)
            t = max(t, tz)
        if de and not dist and not dz:
            t = max(t, trap_time(de, f, self.motion["max_accel"], 0.0, 0.0))
        self.time += t
        self.x += dx
        self.y += dy
        self.z += dz
        self.e += de
        self._last_v = f if dist else 0.0
        self._last_f = f

    def wait(self, seconds):
        self.time += seconds

    def mark(self, label):
        self.phases.append((label, self.time))


# ---------------------------------------------------------------------------
# The swap simulator: mirrors IFS._swap / IFS._prime
# ---------------------------------------------------------------------------

class SwapSim:
    def __init__(self, cfg):
        self.cfg = cfg
        self.ifs = cfg["ifs"]
        self.sv = cfg["save_variables"]
        self.obj = cfg["ifs_object"]
        self.step = cfg["steppers"]
        self.alg = cfg["algorithm"]
        self.box = cfg["purge_box"]
        self.pos = cfg["print_pos"]
        self.selector_homed = False
        # Политика продувки — из живого [ifs] и save_variables. Значит:
        # purge_mode_variable задаётся только плагином nopoop; prime_at_print
        # тоже. Не заданы (nopoop выключен) — каждая смена продувает, как сток.
        self.purge_mode_var = self.ifs.get("purge_mode_variable")
        self.prime_at_print = bool(self.ifs.get("prime_at_print"))
        # Первая загрузка инструмента в печати продувает полностью
        # (ставится True при старте печати, как в ifs.py).
        self.first_swap_pending = True
        self.kind = "purge"          # purge | prime | prime_at_print
        # Цвета для flush_volume. По умолчанию — цвета слотов принтера
        # (obj["colors"], старое поведение). Если файл задал цвета инструментов
        # (tool_colors, см. apply_file_colors), берём ИХ и ищем цвет канала
        # через tool_map: цвет канала = цвет инструмента T<n>, отображённого на
        # этот канал. См. color_for_chan().
        self.tool_colors = self.obj.get("tool_colors") or []
        self.tool_map = {int(k): int(v) for k, v in
                         (self.obj.get("tool_map") or {}).items()}
        self._chan_tool = {}
        for _t, _ch in self.tool_map.items():
            self._chan_tool.setdefault(_ch, _t)

    # --- geometry / timing of the IFS motors -----------------------------
    def _feeder_move(self, length_mm, speed):
        """Seconds for the feeder (manual_stepper) to move length_mm at
        speed mm/min. _mcu_feed passes ACCEL explicitly and the stepper caps
        at its own velocity (both read from the printer)."""
        v = min(abs(speed) / 60.0, self.step["feeder_velocity"])
        return trap_time(abs(length_mm), v * 60.0, self.alg["mcu_accel"])

    def _selector_move(self, length_mm):
        return trap_time(abs(length_mm), self.alg["select_speed"] * 60.0,
                         self.alg["select_accel"])

    def home_selector(self, m):
        # MANUAL_STEPPER MOVE=-d1 SPEED=s ACCEL=a, then MOVE=d2 ... (the
        # literals come from _home_selector in ifs.py). IFS does this once
        # (selector_homed); later calls are free.
        if self.selector_homed:
            return
        m.wait(trap_time(self.alg["home_move1"], self.alg["home_speed"] * 60.0,
                         self.alg["home_accel"]))
        m.wait(trap_time(self.alg["home_move2"], self.alg["home_speed"] * 60.0,
                         self.alg["home_accel"]))
        self.selector_homed = True

    def select(self, m, chan):
        self.home_selector(m)
        target = (chan - 1) * self.ifs["selector_channel_dist"]
        m.wait(self._selector_move(target))

    def release(self, m, chan):
        self.home_selector(m)
        target = (chan - 1) * self.ifs["selector_channel_dist"] \
            + self.ifs["selector_release_offset"]
        m.wait(self._selector_move(target))

    # --- feed helpers ----------------------------------------------------
    def tuned(self, key):
        return (self.obj.get("tune") or {}).get(key)

    def load_dist(self, chan):
        """The lane's measured distance to the toolhead sensor. Tuned for a
        channel (ifs_load_dist_N / tune.load_dist); else the physical path is
        the same for every lane, so the largest known value stands in. Only
        if nothing is tuned does the stock load_length limit apply."""
        d = self.sv.get("ifs_load_dist_%d" % chan)
        if d is None:
            d = (self.tuned("load_dist") or {}).get(str(chan))
        if d is not None:
            return d
        known = [v for v in (self.tuned("load_dist") or {}).values() if v]
        known += [v for k, v in self.sv.items()
                  if k.startswith("ifs_load_dist_") and v]
        return max(known) if known else None

    def _feed_seconds(self, length, speed):
        return abs(length) / max(speed, 1e-6) * 60.0

    def load(self, m, chan):
        """_load: tuned fast load to (dist - margin) at the tuned speed, then
        the stock load at load_speed until the sensor (modelled as the full
        tuned distance)."""
        dist = self.load_dist(chan)
        speed = self.tuned("speed") or self.ifs["load_speed"]
        margin = max(self.ifs["tune_load_margin"], 0.15 * dist) if dist else 0
        if dist and speed > self.ifs["load_speed"]:
            fast = dist - margin
            m.wait(self._feed_seconds(fast, speed))
            rest = dist - fast
            m.wait(self._feed_seconds(rest, self.ifs["load_speed"]))
            return dist
        length = min(self.ifs["load_length"], dist or self.ifs["load_length"])
        m.wait(self._feed_seconds(length, self.ifs["load_speed"]))
        return length

    def unload(self, m, chan):
        """_unload: select, retract until the head sensor clears, then the
        tube length at the tube speed. unload_gcode RETRACT=0 in MCU mode."""
        self.select(m, chan)
        cleared = min(self.ifs["unload_length"],
                      self.tuned("unload_dist") or self.ifs["unload_length"])
        m.wait(self._feed_seconds(cleared, self.ifs["unload_speed"]))
        tube = self.tuned("tube_unload") or self.ifs["retract_length"]
        m.wait(self._feed_seconds(tube,
                                  self.tuned("speed") or self.ifs["retract_speed"]))

    def push(self, m, length, chan):
        """_push: feeder and extruder feed together at push_speed."""
        length = self.ifs["push_length"] if length is None else length
        m.wait(self._feed_seconds(length, self.ifs["push_speed"]))

    # --- flush volume / rounds ------------------------------------------
    def flush_volume(self, old, new):
        """The real ifs.py formula, applied to the colours of the lanes. The
        colours come from the FILE when it declares them (tool_colors), else
        from the printer's slots (see color_for_chan)."""
        a = parse_color(self.color_for_chan(old)) if old else None
        b = parse_color(self.color_for_chan(new))
        if a is None or b is None:
            return None
        if self.ifs.get("stock_color_quirk"):
            quirk = self.alg["stock_color_quirk"]
            if quirk:
                a = quirk(a)
                b = quirk(b)
        return self.alg["flush_volume"](a, b)

    def purge_rounds(self, old, new):
        vol = self.flush_volume(old, new)
        if self.ifs["purge_rounds"]:
            return self.ifs["purge_rounds"], vol
        if not old:
            return 1, vol
        if vol is None:
            return 2, vol
        return (2 if vol > self.ifs["purge_volume_threshold"] else 1), vol

    @property
    def colors(self):
        return self.obj["colors"]

    def color_for_chan(self, chan):
        """Цвет канала для flush_volume. Из ФАЙЛА (tool_colors, по номеру
        инструмента T<n> через tool_map), когда он задан; иначе — цвета слотов
        принтера (старое поведение). Возвращает '#RRGGBB' или None."""
        if chan is None:
            return None
        if self.tool_colors:
            t = self._chan_tool.get(chan)
            if t is not None and 0 <= t < len(self.tool_colors):
                c = self.tool_colors[t]
                if c:
                    return c
        try:
            return self.colors[chan - 1]
        except (IndexError, TypeError):
            return None

    # --- the swap --------------------------------------------------------
    def swap(self, old, new, pos=None, layer=1, verbose=False):
        """Моделирует `_tool_change`: `_swap_purges` решает, продувать ли;
        если нет — `_at_print_ok` решает, делать prime у башни (на позиции
        печати) или у коробки. Возвращает (seconds, phases, flush, rounds)."""
        if pos is not None:
            self.pos = list(pos)
        m = Machine(self.cfg)
        r = Renderer(self._context())
        pos = pos if pos is not None else self.cfg["print_pos"]
        purge = self._swap_purges()
        at_print = (not purge) and self._at_print_ok(pos[0], pos[1], layer)
        self.kind = "purge" if purge else ("prime_at_print" if at_print
                                           else "prime")
        self._apply_start_pos(m)

        for line in r.render(self.ifs["before_gcode"]):
            m.gcode(line)
        m.mark("before")
        # _swap cuts and unloads only when a strand is already in the head
        # (old truthy); a first load goes straight to select/load.
        if old:
            for line in r.render(self.ifs["cut_gcode"]):
                m.gcode(line)
            m.mark("cut")
            self.unload(m, old)
            m.mark("unload")
        self.select(m, new)
        m.mark("select")
        self.load(m, new)
        m.mark("load")

        if not purge:
            # _prime: у коробки — purge_start_gcode, push prime_length,
            # release, prime_gcode. У башни (at_print) — без purge_start и с
            # prime_at_print_gcode вместо prime_gcode.
            if not at_print:
                self._run_template(m, r, self.ifs["purge_start_gcode"])
            self.push(m, self.ifs["prime_length"], new)
            self.release(m, new)
            self._run_template(m, r, self.ifs["prime_at_print_gcode"]
                               if at_print else self.ifs["prime_gcode"])
            self._run_template(m, r, self.ifs["after_gcode"])
            m.mark("after")
            return m.time, m.phases, None, 0

        rounds, vol = self.purge_rounds(old, new)
        flush = self.tuned("flush") or self.ifs["flush_length"]
        for _ in range(rounds):
            self._run_template(m, r, self.ifs["purge_start_gcode"])
            self.push(m, None, new)
            self.release(m, new)
            self._run_template(m, r, self.ifs["purge_gcode"],
                               FLUSH=flush, FLUSH_SPEED=self.ifs["flush_speed"])
            m.mark("purge")
        self._run_template(m, r, self.ifs["after_gcode"])
        m.mark("after")
        if verbose:
            print("  swap %d->%d: flush vol=%s, rounds=%d, flush=%gmm"
                  % (old, new, vol, rounds, flush))
        return m.time, m.phases, flush, rounds

    def _purge_mode(self):
        """Значение save-переменной purge_mode_variable как int, иначе None."""
        if not self.purge_mode_var:
            return None
        try:
            return int(self.sv.get(self.purge_mode_var))
        except (TypeError, ValueError):
            return None

    def _purge_mode_says_slicer(self):
        """purge_mode_variable = 0 или 2 (продувает слайсер)."""
        return self._purge_mode() in (0, 2)

    def _swap_purges(self):
        """Логика реального _swap_purges: первая загрузка инструмента в печати
        продувает всегда; иначе PURGE= (в симуляции не задан); иначе при
        заданном purge_mode_variable и активной печати — по её save-переменной;
        иначе продувать."""
        if self.first_swap_pending:
            self.first_swap_pending = False
            if self._purge_mode_says_slicer():
                # Башня слайсера продувает сама: первая загрузка только prime
                return False
            return True
        if not self.purge_mode_var:
            return True
        return not self._purge_mode_says_slicer()

    def _at_print_ok(self, x, y, layer):
        """Логика реального _at_print_ok: prime у башни (prime_at_print)
        только в режиме 0, от слоя 2, вне объекта и вдали от меток объектов.
        Слой — из G-кода (SET_PRINT_STATS_INFO CURRENT_LAYER), метки — из
        EXCLUDE_OBJECT_DEFINE."""
        if not self.prime_at_print:
            return False
        if self._purge_mode() != 0:
            return False
        if layer < 2:
            return False
        obj = self.cfg.get("objects")
        if not obj:
            return False
        margin = self.cfg.get("prime_margin", 5.0)
        for poly in obj:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            if (min(xs) - margin <= x <= max(xs) + margin
                    and min(ys) - margin <= y <= max(ys) + margin):
                return False
        return True

    def _context(self):
        """The template context, built from the printer's own macros."""
        pb = self.cfg["macros"]["purge_box"]
        unit = self.cfg["macros"]["ad5x_unit"]
        st = self.cfg["macros"]["ifs_state"]
        box = NS({"x": pb["x"], "y": pb["y"], "z": 1.0})
        pos = NS({"x": self.pos[0], "y": self.pos[1], "z": self.pos[2]})
        return {
            "printer": NS({
                "gcode_move": NS({"gcode_position": NS(
                    {"x": pos.x, "y": pos.y, "z": pos.z})}),
                "toolhead": NS({
                    "axis_maximum": NS({"x": self.cfg["area"]["xmax"],
                                        "y": self.cfg["area"]["ymax"],
                                        "z": self.cfg["area"]["zmax"]}),
                    "position": NS({"x": pos.x, "y": pos.y, "z": pos.z})}),
                "gcode_macro _PURGE_BOX_POS": NS({"x": pb["x"], "y": pb["y"],
                                                  "dx": pb.get("dx", 0.0),
                                                  "dy": pb.get("dy", 0.0)}),
                "gcode_macro _IFS_STATE": NS({"pos": pos,
                                              "fan": st.get("fan", 0.0)}),
                "gcode_macro _AD5X_UNIT": NS(unit),
                "fan_generic fanM106": NS({"speed": 0.0}),
            }),
            "params": NS({}),
        }

    def _apply_start_pos(self, m):
        m.set_pos(self.box["x"], self.box["y"], 1.0)

    def _run_template(self, m, r, template, **params):
        ctx = self._context()
        ctx["params"] = NS(params)
        r2 = Renderer(ctx)
        for line in r2.render(template):
            m.gcode(line)


# ---------------------------------------------------------------------------
# Live data: Moonraker + the installed ifs.py
# ---------------------------------------------------------------------------

OBJECTS = [
    "configfile=settings", "save_variables", "ifs", "toolhead", "printer",
    "gcode_move", "manual_stepper ifs_feeder", "manual_stepper ifs_selector",
    "gcode_macro _purge_box_pos", "gcode_macro _ifs_state",
    "gcode_macro _ad5x_unit",
]


def _status_from_dump(dump):
    st = dump.get("result", {}).get("status", dump)
    return st


def collect_from_moonraker(url):
    """Read the printer's live state; build the simulator's config."""
    base = url.rstrip("/")
    q = "&".join(OBJECTS)
    path = "/printer/objects/query?" + urllib.parse.quote(q, safe="=&_")
    with urllib.request.urlopen(base + path, timeout=15) as r:
        dump = json.loads(r.read().decode())
    return build_config(_status_from_dump(dump))


def build_config(st):
    cfgset = st.get("configfile", {}).get("settings", {})
    ifs = dict(cfgset.get("ifs", {}))
    obj = st.get("ifs", {}) or {}
    sv = st.get("save_variables", {}).get("variables", {}) or {}
    th = st.get("toolhead", {}) or {}
    pr = cfgset.get("printer", {}) or {}
    feeder = cfgset.get("manual_stepper ifs_feeder", {}) or {}
    selector = cfgset.get("manual_stepper ifs_selector", {}) or {}
    pb = st.get("gcode_macro _purge_box_pos", {}) or {}
    stt = st.get("gcode_macro _ifs_state", {}) or {}
    unit = st.get("gcode_macro _ad5x_unit", {}) or {}

    axis_max = th.get("axis_maximum", [0, 0, 0, 0])

    cfg = {
        "ifs": ifs,
        "save_variables": sv,
        "ifs_object": {
            "tool_map": obj.get("tool_map", {}),
            "colors": obj.get("colors", []),
            "tune": obj.get("tune", {}),
            "mode": obj.get("mode", ifs.get("mode")),
        },
        "motion": {
            "max_velocity": num(th.get("max_velocity", pr.get("max_velocity"))),
            "max_accel": num(th.get("max_accel", pr.get("max_accel"))),
            "max_z_velocity": num(pr.get("max_z_velocity",
                                         th.get("max_z_velocity")), 25.0),
            "max_z_accel": num(pr.get("max_z_accel",
                                      th.get("max_z_accel")), 500.0),
        },
        "area": {"xmax": num(axis_max[0]), "ymax": num(axis_max[1]),
                 "zmax": num(axis_max[2])},
        "steppers": {
            "feeder_velocity": num(feeder.get("velocity"), 100.0),
            "selector_velocity": num(selector.get("velocity"), 100.0),
        },
        "macros": {
            "purge_box": {"x": num(pb.get("variable_x"), 52.5),
                          "y": num(pb.get("variable_y"), 229.0),
                          "dx": num(pb.get("variable_dx"), 0.0),
                          "dy": num(pb.get("variable_dy"), 0.0)},
            "ifs_state": {"fan": num(stt.get("variable_fan"), 0.0)},
            "ad5x_unit": {
                "cut_x_offset": num(unit.get("variable_cut_x_offset"), 0.0),
                "cut_y_offset": num(unit.get("variable_cut_y_offset"), 0.0),
                "x_offset": num(unit.get("variable_x_offset"), 0.0),
                "y_offset": num(unit.get("variable_y_offset"), 0.0),
                "z_offset": num(unit.get("variable_z_offset"), 0.0),
            },
        },
        "purge_box": {"x": num(pb.get("variable_x"), 52.5),
                      "y": num(pb.get("variable_y"), 229.0)},
        "print_pos": [100.0, 100.0, 1.0],   # see --pos (a swap mid-print)
    }
    return cfg


def load_ifs_module(path):
    """Import the installed ifs.py (stdlib imports only) and return it."""
    spec = importlib.util.spec_from_file_location("_ifs_live", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _method_body(src, name):
    i = src.find("def %s(" % name)
    if i < 0:
        return ""
    j = src.find("\n    def ", i + 1)
    return src[i:j if j >= 0 else len(src)]


def parse_ifs_literals(src):
    """The MANUAL_STEPPER literals and MCU_FEED_STEP_TIME, read from the
    installed source so a changed ifs.py is picked up."""
    def grab(pat, text, default):
        m = re.search(pat, text)
        return float(m.group(1)) if m else default

    home = _method_body(src, "_home_selector")
    home_moves = re.findall(r"MOVE=(-?[0-9.]+) SPEED=([0-9.]+) ACCEL=([0-9.]+)",
                            home)
    sel = _method_body(src, "_select")
    rel = _method_body(src, "_release")
    mcu = _method_body(src, "_mcu_feed") + _method_body(src, "_mcu_move")

    def first(moves, idx, default):
        try:
            return float(moves[0][idx])
        except (IndexError, ValueError):
            return default

    return {
        "mcu_feed_step_time": grab(r"MCU_FEED_STEP_TIME\s*=\s*([0-9.]+)", src, 0.5),
        "prime_at_print_margin": grab(r"PRIME_AT_PRINT_MARGIN\s*=\s*([0-9.]+)",
                                      src, 5.0),
        "mcu_accel": grab(r"ACCEL=([0-9.]+)", mcu, 500.0),
        "select_speed": grab(r"SPEED=([0-9.]+)\s+ACCEL=([0-9.]+)", sel, 10.0),
        "select_accel": grab(r"SPEED=[0-9.]+\s+ACCEL=([0-9.]+)", sel, 100.0),
        "release_speed": grab(r"SPEED=([0-9.]+)\s+ACCEL=([0-9.]+)", rel, 10.0),
        "release_accel": grab(r"SPEED=[0-9.]+\s+ACCEL=([0-9.]+)", rel, 100.0),
        "home_move1": first(home_moves, 0, 10.24),
        "home_move2": (float(home_moves[1][0]) if len(home_moves) > 1 else 45.0),
        "home_speed": first(home_moves, 1, 5.0),
        "home_accel": first(home_moves, 2, 100.0),
    }


def load_algorithm(ifs_py):
    """flush_volume + stock_color_quirk (imported) and the literals (parsed)
    from the installed ifs.py. Nothing here is baked into this script."""
    mod = load_ifs_module(ifs_py)
    with open(ifs_py, "r", encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    alg = parse_ifs_literals(src)
    alg["flush_volume"] = mod.flush_volume
    alg["stock_color_quirk"] = getattr(mod, "stock_color_quirk", None)
    return alg


# ---------------------------------------------------------------------------
# G-code scanning
# ---------------------------------------------------------------------------

# Форматы строк. Дорогие шаблоны (слой, полигон) вызываются только после
# дешёвого предфильтра по подстроке; разбор T/G0/G1 и координат — вручную,
# без регекспов: горячий цикл идёт по миллионам строк файла.
LAYER_CMD = re.compile(r"SET_PRINT_STATS_INFO\s+CURRENT_LAYER=(\d+)")
POLY_CMD = re.compile(r"EXCLUDE_OBJECT_DEFINE\b.*?\bPOLYGON=(\[\[.*?\]\])")

_LAYER_TAG = "CURRENT_LAYER="
_POLY_TAG = "POLYGON="
_OBJ_TAG = "EXCLUDE_OBJECT_DEFINE"
_DECL_TAG = "total filament change"


def _is_move(code):
    """True для 'G0'/'G1' со следующим несловесным символом (эквивалент
    ^G[01] с границей слова), без регекспа."""
    if len(code) < 2 or code[0] != "G" or code[1] not in "01":
        return False
    if len(code) == 2:
        return True
    c = code[2]
    return not (c.isalnum() or c == "_")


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


def _scan(iterable, coords=True):
    """Общий разбор строк G-кода. iterable выдаёт пары (lineno, raw).
    Возвращает (changes, declared, objects). Каждая смена — кортеж
    (old, new, x, y, z, layer, lineno): old/new — инструменты T, (x,y,z) —
    позиция печати в момент смены, layer — текущий слой, lineno — 1-индекс
    строки T<N> (для встраивания маркера после неё). Смена — это строка T<N>,
    отличная от активного инструмента; первая T-строка лишь задаёт
    инструмент. objects — полигоны из EXCLUDE_OBJECT_DEFINE (для _at_print_ok).
    Также читает 'total filament change = N'.

    coords=False — только смены T: не разбираем координаты/слои/полигоны и
    не читаем declared. analyze_file использует лишь old/new/lineno, а разбор
    G-строк (code.split() на каждой) -- главный расход на больших файлах;
    в этом режиме нет-T строки пропускаются сразу, без find/strip.

    Оптимизировано: без регекспов в горячем цикле (ручной разбор), а дорогие
    шаблоны слоя/полигона — только после дешёвого предфильтра по подстроке."""
    changes = []
    objects = []
    active = None
    declared = None
    x = y = z = 0.0
    rel = False
    layer = 1
    for lineno, raw in iterable:
        line = raw.rstrip("\r\n")
        if not line:
            continue
        c0 = line[0]
        if c0 == ";":
            if coords:
                i = line.find(_DECL_TAG)
                if i >= 0:
                    j = line.find("=", i)
                    if j >= 0:
                        n = len(line)
                        k = j + 1
                        while k < n and line[k] in " \t":
                            k += 1
                        d0 = k
                        while k < n and line[k].isdigit():
                            k += 1
                        if k > d0:
                            declared = int(line[d0:k])
            continue
        if not coords and c0 != "T" and c0 not in " \t":
            continue                   # нет-T строку не разбираем вовсе
        h = line.find(";")
        code = (line[:h] if h >= 0 else line).strip()
        if not code:
            continue
        if coords:
            if _LAYER_TAG in code:
                m = LAYER_CMD.search(code)
                if m:
                    layer = int(m.group(1))
            if _OBJ_TAG in code and _POLY_TAG in code:
                m = POLY_CMD.search(code)
                if m:
                    try:
                        objects.append(json.loads(m.group(1)))
                    except ValueError:
                        pass
        c0 = code[0]
        if c0 == "G":
            if not coords:
                continue
            if code == "G91":
                rel = True
            elif code == "G90":
                rel = False
            elif _is_move(code):
                # Оси — из токенов строки (быстрее, чем поиск подстрок):
                # токен 'X<число>' задаёт X и т.д. Лишние токены игнорируем.
                for tok in code.split():
                    c = tok[0]
                    if c == "X" or c == "Y" or c == "Z":
                        try:
                            v = float(tok[1:])
                        except ValueError:
                            continue
                        if c == "X":
                            x = x + v if rel else v
                        elif c == "Y":
                            y = y + v if rel else v
                        else:
                            z = z + v if rel else v
            continue
        if c0 == "T":
            tool = _tool_change(code)
            if tool is None:
                continue
            if active is None:
                active = tool          # the initial tool: nothing to swap
            elif tool != active:
                changes.append((active, tool, x, y, z, layer, lineno))
                active = tool
    return changes, declared, objects


def scan_changes(path, coords=True):
    """Разбор файла по пути; см. _scan. coords=False -- только смены T."""
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return _scan(enumerate(fh, 1), coords)


def scan_lines(lines, coords=True):
    """Разбор уже прочитанных строк (например, после strip_markers); см.
    _scan. Номера строк — по этому списку. coords=False -- только смены T."""
    return _scan(enumerate(lines, 1), coords)


# ---------------------------------------------------------------------------
# Colours from the file (section 4а)
# ---------------------------------------------------------------------------

# Только filament_colour: это ровно то поле, что читает сам Klipper
# (IFS._parse_file_filaments), в порядке инструментов T0, T1, ... Читаем
# ';'-разделитель и снимаем кавычки так же, как он.
_FILE_COLOUR_RE = re.compile(r"^\s*;\s*filament_colour\s*=\s*(.*)$")

# Метаданные слайсера лежат в ХВОСТЕ файла: OrcaSlicer 2.5 пишет CONFIG_BLOCK
# (filament_colour, filament_type, ...) в самый конец, после всего тела. В
# голове их нет, поэтому ищем только в последних _META_TAIL_BYTES байтах.
# Читаем ПОТОКОВО, блоками по _META_BLOCK байт: весь хвост в память не
# поднимается (память O(блок), а не O(размер хвоста)) -- важно на файлах в
# сотни МБ при 238 МБ RAM. Прежний вариант (fh.read()+splitlines()) строил
# список из сотен тысяч str и давал пик ~30 МБ на каждый вызов.
_META_TAIL_BYTES = int(os.environ.get("KILN_META_TAIL_BYTES", "8000000"))
_META_BLOCK = int(os.environ.get("KILN_META_BLOCK", "65536"))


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


def parse_file_colors(path, limit=200000):
    """Цвета инструментов из '; filament_colour = ...' в ХВОСТЕ файла.
    Возвращает (colors, src): colors — список '#RRGGBB' по номеру инструмента
    T<n> (T0 первый), src — 'filament_colour' либо None, если строки нет.
    Источник — тот же, что у Klipper (IFS._parse_file_filaments): только
    filament_colour, без extruder_colour. limit сохранён для совместимости
    вызовов и больше не используется."""
    fc = None
    for line in _iter_tail_lines(path):
        if "filament_colour" not in line:
            continue
        m = _FILE_COLOUR_RE.match(line)
        if m:
            fc = m.group(1).strip()
            break
    if fc:
        return [c.strip().strip('"') for c in fc.split(";")], "filament_colour"
    return [], None


def apply_file_colors(cfg, path, limit=200000):
    """Прочитать цвета инструментов из файла и положить их в конфиг
    симулятора (ifs_object.tool_colors), по номеру инструмента T<n>.
    Возвращает (colors, src), как parse_file_colors.

    Зачем: flush_volume() (и, значит, число раундов продувки) обязан
    считаться по цветам, которыми файл реально печатает, а не по тому, чем
    помечены слоты принтера. tool_map принтера по-прежнему задаёт каналы;
    цвета задаёт файл."""
    colors, src = parse_file_colors(path, limit)
    cfg.setdefault("ifs_object", {})["tool_colors"] = colors
    return colors, src


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def fmt_time(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    mnt, s = divmod(rem, 60)
    if h:
        return "%dч %02dм %02dс" % (h, mnt, s)
    if mnt:
        return "%dм %02dс" % (mnt, s)
    return "%dс" % s


# Маркер совместим с kiln-estimator-overhead.py: тег KILN_OVERHEAD, только
# верхний регистр ESTIMATOR_ADD_TIME, отдельной строкой. Повторный запуск не
# задваивает время: прежние маркеры с тем же тегом удаляются.
TAG = "KILN_OVERHEAD"
MARKER_RE = re.compile(r"^;\s*ESTIMATOR_ADD_TIME\s+[\d.]+\s+" + TAG + r"\s*$")
MARKER = "; ESTIMATOR_ADD_TIME {secs:.3f} " + TAG
# Байтовые версии: вставка маркеров идёт в бинарном режиме (без decode/encode
# на каждой из миллионов строк -- быстрее на больших файлах).
MARKER_RE_B = re.compile(rb"^;\s*ESTIMATOR_ADD_TIME\s+[\d.]+\s+"
                         + TAG.encode() + rb"\s*$")
MARKER_FMT_B = b"; ESTIMATOR_ADD_TIME %.3f " + TAG.encode()
MARKER_LINE_B = MARKER_FMT_B + b"\n"
# Блочное удаление прежних маркеров: re.MULTILINE по целому блоку (C), а не
# построчный `in`-тест + регексп на каждой из миллионов строк (замер на
# принтере: построчный обход 40 МБ ~19 с, блочный -- доли секунды).
MARKER_DROP_RE_M_B = re.compile(rb"^[ \t]*;[ \t]*ESTIMATOR_ADD_TIME[ \t]+"
                                rb"[\d.]+[ \t]+" + TAG.encode()
                                + rb"[ \t]*\r?\n", re.M)
_BLOCK_BYTES = 1 << 20


def strip_markers(lines):
    """Убирает прежние маркеры KILN_OVERHEAD. Дешёвый предфильтр по подстроке
    перед регекспом: маркер ищется по всему файлу, а строк миллионы."""
    out = []
    for ln in lines:
        if "ESTIMATOR_ADD_TIME" in ln and MARKER_RE.match(ln.strip()):
            continue
        out.append(ln)
    return out


def inject_markers(lines, changes, secs):
    """Встраивает маркер ESTIMATOR_ADD_TIME сразу после каждой строки T<N>
    (позиция смены). lines — список строк G-кода; changes — смены из
    scan_changes (кортежи, последний элемент — 1-индекс строки T<N>); secs —
    список секунд по сменам. Возвращает новый список строк."""
    ins = {}
    for ch, t in zip(changes, secs):
        ins[ch[-1] - 1] = t          # lineno-1 -> seconds
    out = []
    for i, line in enumerate(lines):
        out.append(line)
        if i in ins:
            out.append(MARKER.format(secs=ins[i]))
    return out


def write_atomic(path, lines):
    """Пишет файл через временный рядом, затем os.replace (атомарно)."""
    data = ("\n".join(lines) + "\n").encode("utf-8")
    tmp = "%s.kiln-ifs.%d.tmp" % (path, os.getpid())
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _is_drop_marker_b(raw):
    """Строка -- прежний маркер KILN_OVERHEAD (strip() + ^...$)."""
    return MARKER_RE_B.match(raw.strip()) is not None


def _rewrite_markers(src, dst, points, fmt, block=_BLOCK_BYTES):
    """Блочная перезапись: удаляет прежние маркеры KILN_OVERHEAD и вставляет
    fmt % seconds сразу после каждой строки из points (lineno -> seconds).
    Строки нормализуются к '\\n' (как прежний построчный rstrip+write).
    Побайтово эквивалентна построчной реализации (см. tests/proto_rewrite.py),
    но тяжёлую работу делает C (finditer по блоку для удаления, count/find для
    смещений). Память O(block). Возвращает число вставленных маркеров."""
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
            for m in MARKER_DROP_RE_M_B.finditer(data):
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

            rank = {1: 0, 2: 1, 0: 2}
            events.sort(key=lambda e: (e[0], rank[e[1]]))
            cur = 0
            in_drop = False
            for off, kind, val in events:
                if kind == 0:                 # начало удаляемого маркера
                    if not in_drop:
                        w.write(data[cur:off].replace(b"\r\n", b"\n"))
                        in_drop = True
                    cur = off
                elif kind == 1:               # конец удаляемого маркера
                    if in_drop:
                        in_drop = False
                        cur = off
                else:                         # вставка
                    ls = data.rfind(b"\n", 0, off - 1) + 1
                    if not _is_drop_marker_b(data[ls:off]):
                        if not in_drop:
                            w.write(data[cur:off].replace(b"\r\n", b"\n"))
                            w.write(fmt % val)
                            written += 1
                    cur = off
            if not in_drop:
                w.write(data[cur:].replace(b"\r\n", b"\n"))
            lineno = last
        if buf:
            lineno += 1
            raw = buf
            if not _is_drop_marker_b(raw):
                w.write(raw.rstrip(b"\r\n") + b"\n")
                if lineno in points:
                    w.write(fmt % points[lineno])
                    written += 1
    return written


def inject_to_file(src, dst, changes, secs):
    """Потоковая вставка маркеров ESTIMATOR_ADD_TIME: читает src блоками и
    пишет dst через временный рядом, затем os.replace (атомарно). В память
    попадает не файл целиком, а один блок, поэтому большие G-код (десятки МБ)
    больше не упираются в OOM: прежний вариант читал весь файл в список строк
    (fh.read().splitlines()) и падал по signal 9 на принтере с 238 МБ RAM.
    Прежние маркеры KILN_OVERHEAD по пути выбрасываются (идемпотентно),
    новый ставится сразу после строки T<N>. Номера строк берём из уже готового
    разбора (changes посчитаны по исходному файлу)."""
    sec_by_ln = {ch[-1]: t for ch, t in zip(changes, secs)}
    tmp = "%s.kiln-ifs.%d.tmp" % (dst, os.getpid())
    _rewrite_markers(src, tmp, sec_by_ln, MARKER_LINE_B)
    os.replace(tmp, dst)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("--version", action="version",
                   version="ifs-swap-time %s" % __version__)
    p.add_argument("gcode", help="the sliced G-code file")
    p.add_argument("--url", default=DEFAULT_URL,
                   help="Moonraker base URL (default: localhost:7125)")
    p.add_argument("--ifs-py", default=DEFAULT_IFS_PY,
                   help="the installed ifs.py (formula + literals)")
    p.add_argument("--json", help="read a saved Moonraker dump instead")
    p.add_argument("--pos", default="100,100,1",
                   help="print position X,Y,Z a mid-print swap starts at")
    p.add_argument("--rounds", type=int, default=None,
                   help="force this many purge rounds per swap")
    p.add_argument("--flush", type=float, default=None,
                   help="force this flush length (mm) per round")
    p.add_argument("--prime", action="store_true",
                   help="force swaps without purge (the nopoop model)")
    p.add_argument("--purge", action="store_true",
                   help="force every swap to purge")
    p.add_argument("--inject", action="store_true",
                   help="write ; ESTIMATOR_ADD_TIME after each T command")
    p.add_argument("--out",
                   help="write the injected G-code here (default: in place)")
    p.add_argument("--verbose", action="store_true")
    a = p.parse_args(argv)

    # 1) the printer's live state
    if a.json:
        with open(a.json, "r", encoding="utf-8") as fh:
            cfg = build_config(_status_from_dump(json.load(fh)))
    else:
        cfg = collect_from_moonraker(a.url)

    # 2) the algorithm: formula + literals, straight from ifs.py
    cfg["algorithm"] = load_algorithm(a.ifs_py)

    try:
        cfg["print_pos"] = [float(x) for x in a.pos.split(",")][:3]
        if len(cfg["print_pos"]) != 3:
            raise ValueError
    except ValueError:
        print("--pos must be X,Y,Z", file=sys.stderr)
        return 2

    if a.rounds is not None:
        cfg["ifs"]["purge_rounds"] = a.rounds
    if a.flush is not None:
        cfg["ifs"]["flush_length"] = a.flush

    changes, declared, objects = scan_changes(a.gcode)
    # Метки объектов и запас _at_print_ok (PRIME_AT_PRINT_MARGIN в ifs.py).
    cfg["objects"] = objects
    cfg["prime_margin"] = cfg["algorithm"].get("prime_at_print_margin", 5.0)
    # Цвета инструментов — из файла (пункт 4а): flush_volume и раунды продувки
    # считаем по тому, чем файл печатает, а не по цветам слотов принтера.
    file_colors, colour_src = apply_file_colors(cfg, a.gcode)

    sim = SwapSim(cfg)
    # --prime / --purge перекрывают автоопределение _swap_purges.
    if a.prime:
        sim._swap_purges = lambda: False  # noqa: SLF001
    elif a.purge:
        sim._swap_purges = lambda: True   # noqa: SLF001

    print("Файл:             %s" % os.path.basename(a.gcode))
    print("Источник данных:  %s"
          % ("dump " + a.json if a.json else a.url))
    print("Модуль IFS:       %s" % a.ifs_py)
    print("Смен инструмента: %d (в G-коде), %s (заявлено слайсером)"
          % (len(changes), declared if declared is not None else "—"))
    if declared is not None and declared != len(changes):
        print("ВНИМАНИЕ: слайсер заявил %d смен, а разобрано %d — проверьте "
              "формат файла." % (declared, len(changes)), file=sys.stderr)
    print("Режим IFS:        %s, purge_mode_variable=%s, prime_at_print=%s"
          % (cfg["ifs_object"]["mode"], sim.purge_mode_var or "—",
             "да" if sim.prime_at_print else "нет"))
    if file_colors:
        print("Цвета инструментов: из файла (%s): %s"
              % (colour_src, ";".join(file_colors)))
        print("  ВНИМАНИЕ: каналы берутся из tool_map принтера; точность зависит "
              "от того, что в слоты реально загружено то же, что объявляет файл.")
    else:
        print("Цвета инструментов: в файле нет filament_colour/extruder_colour — "
              "беру цвета слотов принтера (раунды могут быть неверны).",
              file=sys.stderr)
    print()

    tool_map = {int(k): int(v) for k, v in
                (cfg["ifs_object"]["tool_map"] or {}).items()}

    total = 0.0
    per = []
    for n, (told, tnew, x, y, z, layer, _lineno) in enumerate(changes, 1):
        old = tool_map.get(told, told) if told is not None else None
        new = tool_map.get(tnew, tnew)
        sec, phases, flush, rounds = sim.swap(old, new, pos=(x, y, z),
                                              layer=layer, verbose=a.verbose)
        total += sec
        per.append(sec)
        old_s = "—" if old is None else str(old)
        print("  %2d) T%s->T%d (канал %s->%d) @Z%.1f слой %d [%s]  %s"
              % (n, "—" if told is None else str(told), tnew, old_s, new,
                 z, layer, sim.kind, fmt_time(sec)))
        if a.verbose:
            prev = 0.0
            for label, t in phases:
                print("        %-8s %6.1f с" % (label, t - prev))
                prev = t
    print()
    if per:
        print("На одну смену:    %.1f с (среднее)" % (total / len(per)))
        print("Всего на смены:   %s (%.1f с)" % (fmt_time(total), total))
    else:
        print("Смен филамента нет.")

    if a.inject:
        # Потоковая запись: файл не читается в память целиком (см.
        # inject_to_file). Номера строк берём из уже готового разбора
        # (changes посчитаны по исходному файлу), поэтому второй полный разбор
        # файла (scan_lines) не нужен: удаление маркеров порядок исходных строк
        # не меняет, а сами T<N> маркерами не являются.
        out = a.out or a.gcode
        inject_to_file(a.gcode, out, changes, per)
        print("Маркеры ESTIMATOR_ADD_TIME (%s) записаны: %s" % (TAG, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
