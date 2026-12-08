#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe_marker_cause.py -- what triggers the estimator's memory growth?

The hypothesis: the marker `; ESTIMATOR_ADD_TIME` makes the planner insert a
Delay BETWEEN MoveSequences (planner.rs: OperationSequence::add_delay always
push_backs a Delay; add_move merges into the open MoveSequence). Then
OperationSequence::next_operation returns None at the head MoveSequence when
its flush_count == 0, so EstimateRunner::flush() stops draining the buffer and
the whole file accumulates.

If that is the cause, a marker placed at an ordinary comment line (no `T<>`)
must blow memory up exactly like a marker placed after a `T<>`. If instead the
tool change matters, only the after-`T<>` variant grows.

Variants on SRC (big_src.gcode, 41.8 MB, no markers):
  A  none                      baseline
  B  N markers at comment lines (no tool change nearby)
  C  N markers after the first N `T<>` lines
  D  N markers as a DIFFERENT comment (control: not ESTIMATOR_ADD_TIME)

Memory is sampled from /proc/<pid>/status (VmRSS / VmHWM / VmSwap) every 50 ms.
Binary in/out, no byte distortion.
"""
import os
import subprocess
import time

DIR = "/data/ad5x/printer_data/tools/klipper_estimator"
REAL = DIR + "/klipper_estimator_linux.real"
CFG = DIR + "/default_estimator_cfg.json"
SRC = "/data/ad5x/tmp-bench/big_src.gcode"
WORK = "/data/ad5x/tmp-bench/probe.gcode"

N = 50
MARK = b"; ESTIMATOR_ADD_TIME 10.000 KILN_OVERHEAD\n"
CTRL = b"; SOME OTHER COMMENT 10.000 KILN_OVERHEAD\n"


def is_tool(s):
    return s[:1] == b"T" and len(s) > 1 and s[1:2].isdigit()


def is_comment(s):
    return s[:1] == b";"


STEP = 8000  # insert a spread marker every STEP input lines


def build(path, mode):
    """Write SRC to path inserting N markers per mode. Returns (n_mark, n_tool).

    A  none (baseline)
    B  N markers SPREAD across the whole file (every STEP lines) -- comments,
       so the Delay lands mid-stream, far from the file head
    C  N markers after the first N `T<>` lines (tool changes)
    D  control: a DIFFERENT comment, spread like B
    E  N markers stacked at the very END of the file (after all printing)
    """
    n_mark = 0
    n_tool = 0
    n_line = 0
    mark = CTRL if mode == "D" else MARK
    with open(SRC, "rb") as f, open(path, "wb") as o:
        for raw in f:
            s = raw.strip()
            n_line += 1
            o.write(raw)
            if mode == "B":
                if n_mark < N and n_line % STEP == 0:
                    o.write(MARK)
                    n_mark += 1
            elif mode == "C":
                if is_tool(s):
                    n_tool += 1
                    if n_mark < N:
                        o.write(MARK)
                        n_mark += 1
            elif mode == "D":
                if n_mark < N and n_line % STEP == 0:
                    o.write(CTRL)
                    n_mark += 1
        if mode == "E":
            for _ in range(N):
                o.write(MARK)
                n_mark += 1
    return n_mark, n_tool


def read_status(pid):
    vals = {}
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmHWM:", "VmSwap:")):
                    k, v = line.split(":", 1)
                    vals[k] = v.strip().split()[0]
    except (IOError, OSError):
        return None
    return vals


def run(path):
    p = subprocess.Popen([REAL, "--config_file", CFG, "post-process", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    peak = {"VmRSS": 0, "VmHWM": 0, "VmSwap": 0}
    t0 = time.time()
    while p.poll() is None:
        st = read_status(p.pid)
        if st:
            for k in peak:
                try:
                    peak[k] = max(peak[k], int(st.get(k, "0")))
                except ValueError:
                    pass
        time.sleep(0.05)
    return p.returncode, time.time() - t0, peak


def main():
    size = os.path.getsize(SRC)
    print("SRC %s  %d bytes  (%.1f MB)" % (SRC, size, size / 1048576.0), flush=True)
    print("%-4s %-7s %-6s %-8s %-10s %-10s %-10s"
          % ("var", "markers", "rc", "time", "VmRSS", "VmHWM", "VmSwap"), flush=True)
    print("-" * 68, flush=True)
    for mode in ("A", "B", "C", "D", "E"):
        if mode == "A":
            os.system("cp '%s' '%s'" % (SRC, WORK))
            nm, nt = 0, 0
        else:
            nm, nt = build(WORK, mode)
        rc, dt, peak = run(WORK)
        print("%-4s %-7d %-6d %-7.1fs %-9.0fM %-9.0fM %-9.0fM"
              % (mode, nm, rc, dt,
                 peak["VmRSS"] / 1024.0, peak["VmHWM"] / 1024.0,
                 peak["VmSwap"] / 1024.0), flush=True)
        if os.path.isfile(WORK):
            os.remove(WORK)


if __name__ == "__main__":
    main()
