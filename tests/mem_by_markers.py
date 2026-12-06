#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mem_by_markers.py -- memory of the real estimator vs marker COUNT.

Builds copies of big_src.gcode (the 41.8 MB source WITHOUT markers) with N
markers after the first N `T<>` lines, then measures peak VmRSS / VmHWM /
VmSwap via /proc/<pid>/status. Binary in/out (no distortion).

    python3 mem_by_markers.py
"""
import os
import subprocess
import time

DIR = "/data/ad5x/printer_data/tools/klipper_estimator"
REAL = DIR + "/klipper_estimator_linux.real"
CFG = DIR + "/default_estimator_cfg.json"
SRC = "/data/ad5x/tmp-bench/big_src.gcode"
WORK = "/data/ad5x/tmp-bench/mkmon.gcode"

MARK = b"; ESTIMATOR_ADD_TIME 10.000 KILN_OVERHEAD\n"


def is_tool(line):
    s = line.strip()
    if not s.startswith(b"T") or len(s) < 2:
        return False
    head = s[1:].split()
    return bool(head) and head[0].isdigit()


def build(path, limit):
    """Copy SRC to path with a marker after each of the first `limit` T<>."""
    n = 0
    with open(SRC, "rb") as f, open(path, "wb") as o:
        for raw in f:
            o.write(raw)
            if limit and n < limit and is_tool(raw):
                o.write(MARK)
                n += 1
    return n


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
    print("%-8s %-6s %-10s %-12s %-12s %-12s" %
          ("markers", "rc", "time", "VmRSS", "VmHWM", "VmSwap"), flush=True)
    print("-" * 64, flush=True)
    for limit in (0, 1, 2, 5, 10, 50, 100, 412):
        built = build(WORK, limit)
        size = os.path.getsize(WORK)
        rc, dt, peak = run(WORK)
        print("%-8d %-6d %-8.1fs %-10.0fMB %-10.0fMB %-10.0fMB  (file %d b)"
              % (built, rc, dt,
                 peak["VmRSS"] / 1024.0, peak["VmHWM"] / 1024.0,
                 peak["VmSwap"] / 1024.0, size), flush=True)
    if os.path.isfile(WORK):
        os.remove(WORK)


if __name__ == "__main__":
    main()
