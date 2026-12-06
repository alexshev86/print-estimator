#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mem_by_size.py -- memory of the real estimator vs FILE SIZE, with and
without markers, across the G-code files present on the printer.

For each source file: binary copy to tmp-bench, optionally a marker after
each T<> (up to N), then peak memory via /proc/<pid>/status.

    python3 mem_by_size.py
"""
import os
import subprocess
import time

DIR = "/data/ad5x/printer_data/tools/klipper_estimator"
REAL = DIR + "/klipper_estimator_linux.real"
CFG = DIR + "/default_estimator_cfg.json"
G = "/data/ad5x/printer_data/gcodes"
WORK = "/data/ad5x/tmp-bench/szmon.gcode"
MARK = b"; ESTIMATOR_ADD_TIME 10.000 KILN_OVERHEAD\n"

FILES = [
    "TEST_COLOR_2_PLA_8m2s.gcode",       # ~120 KB
    "Test3_46m5s.gcode",                 # ~610 KB
    "hot-dog-stand_PLA_57m37s.gcode",    # ~1.86 MB
    "2hot-dog-stand_PLA_54m26s.gcode",   # ~4.4 MB
    "pig_correct_PLA_2h2m.gcode",        # ~17.8 MB
]


def is_tool(line):
    s = line.strip()
    if not s.startswith(b"T") or len(s) < 2:
        return False
    h = s[1:].split()
    return bool(h) and h[0].isdigit()


def build(src, dst, limit):
    """Copy src to dst with a marker after each of the first `limit` T<>."""
    n = 0
    with open(src, "rb") as f, open(dst, "wb") as o:
        for raw in f:
            o.write(raw)
            if limit and n < limit and is_tool(raw):
                o.write(MARK)
                n += 1
    return n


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


def probe(src, limit, tag):
    built = build(src, WORK, limit)
    size = os.path.getsize(WORK)
    rc, dt, peak = run(WORK)
    print("%-34s %-10s mk=%-4d rc=%-4d %6.1fs  RSS=%4.0fMB swap=%4.0fMB"
          % (os.path.basename(src)[:34], tag, built, rc, dt,
             peak["VmRSS"] / 1024.0, peak["VmSwap"] / 1024.0), flush=True)


def main():
    for name in FILES:
        src = os.path.join(G, name)
        if not os.path.isfile(src):
            print("no file: %s" % name, flush=True)
            continue
        print("--- %s (%d bytes) ---" % (name, os.path.getsize(src)), flush=True)
        probe(src, 0, "no markers")
        probe(src, 2, "2 markers")
        probe(src, 50, "50 markers")
    if os.path.isfile(WORK):
        os.remove(WORK)


if __name__ == "__main__":
    main()
