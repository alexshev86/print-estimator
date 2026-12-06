#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mem_by_cut.py -- smooth picture: cut big_src.gcode (41.8 MB, no markers)
to N MB on a line boundary; for each size, a clean variant and one with a
marker after every T<> inside the cut. Peak memory via /proc/<pid>/status.

    python3 mem_by_cut.py
"""
import os
import subprocess
import time

DIR = "/data/ad5x/printer_data/tools/klipper_estimator"
REAL = DIR + "/klipper_estimator_linux.real"
CFG = DIR + "/default_estimator_cfg.json"
SRC = "/data/ad5x/tmp-bench/big_src.gcode"   # 41.8 MB, WITHOUT markers
WORK = "/data/ad5x/tmp-bench/cutmon.gcode"
MARK = b"; ESTIMATOR_ADD_TIME 10.000 KILN_OVERHEAD\n"

TARGETS_MB = [5, 10, 20, 30, 41.8]


def is_tool(line):
    s = line.strip()
    if not s.startswith(b"T") or len(s) < 2:
        return False
    h = s[1:].split()
    return bool(h) and h[0].isdigit()


def build(target_mb, with_markers):
    """Cut SRC to ~target_mb (line boundary). with_markers: a marker after
    every T<> in the cut. Returns (bytes, n_tools)."""
    limit = int(target_mb * 1024 * 1024)
    total = 0
    n = 0
    with open(SRC, "rb") as f, open(WORK, "wb") as o:
        for raw in f:
            if total >= limit:
                break
            o.write(raw)
            total += len(raw)
            if with_markers and is_tool(raw):
                o.write(MARK)
                total += len(MARK)
                n += 1
    return total, n


def read_status(pid):
    v = {}
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmHWM:", "VmSwap:")):
                    k, val = line.split(":", 1)
                    v[k] = val.strip().split()[0]
    except (IOError, OSError):
        return None
    return v


def run(path):
    p = subprocess.Popen([REAL, "--config_file", CFG, "post-process", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    peak = {"VmRSS": 0, "VmSwap": 0}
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


def probe(target_mb, with_markers):
    size, n = build(target_mb, with_markers)
    rc, dt, peak = run(WORK)
    print("  %-14s size=%9d b  T<>=%-4d rc=%-4d %6.1fs  RSS=%4.0fMB swap=%4.0fMB"
          % ("with markers" if with_markers else "clean", size, n, rc, dt,
             peak["VmRSS"] / 1024.0, peak["VmSwap"] / 1024.0), flush=True)


def main():
    for mb in TARGETS_MB:
        print("=== cut to ~%s MB ===" % mb, flush=True)
        probe(mb, False)
        probe(mb, True)
    if os.path.isfile(WORK):
        os.remove(WORK)


if __name__ == "__main__":
    main()
