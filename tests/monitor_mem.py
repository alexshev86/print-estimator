#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""monitor_mem.py -- peak memory of the real estimator on one G-code file.

Runs klipper_estimator_linux.real post-process and samples /proc/<pid>/status
(VmRSS / VmHWM / VmSwap) every 50 ms. The file is copied with
shutil.copyfile (binary) so no byte is altered.

    python3 monitor_mem.py <src.gcode> [label]
"""
import os
import shutil
import subprocess
import sys
import time

DIR = "/data/ad5x/printer_data/tools/klipper_estimator"
REAL = DIR + "/klipper_estimator_linux.real"
CFG = DIR + "/default_estimator_cfg.json"
WORK = "/data/ad5x/tmp-bench/mon.gcode"


def read_status(pid):
    vals = {}
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmHWM:", "VmSwap:", "VmPeak:")):
                    k, v = line.split(":", 1)
                    vals[k] = v.strip()
    except (IOError, OSError):
        return None
    return vals


def measure(src, label):
    shutil.copyfile(src, WORK)  # binary, no distortion
    size = os.path.getsize(WORK)

    p = subprocess.Popen([REAL, "--config_file", CFG, "post-process", WORK],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    peak = {"VmRSS": 0, "VmHWM": 0, "VmSwap": 0}
    t0 = time.time()
    samples = 0
    while p.poll() is None:
        st = read_status(p.pid)
        if st:
            for k in peak:
                raw = st.get(k, "0 kB").split()[0]
                try:
                    peak[k] = max(peak[k], int(raw))
                except ValueError:
                    pass
        samples += 1
        time.sleep(0.05)
    rc = p.returncode
    dt = time.time() - t0

    print("=== %s ===" % label, flush=True)
    print("  file size      : %d bytes" % size, flush=True)
    print("  rc             : %d" % rc, flush=True)
    print("  elapsed        : %.1f s" % dt, flush=True)
    print("  peak VmRSS     : %d kB (%.0f MB)" % (peak["VmRSS"], peak["VmRSS"] / 1024.0), flush=True)
    print("  peak VmHWM     : %d kB (%.0f MB)" % (peak["VmHWM"], peak["VmHWM"] / 1024.0), flush=True)
    print("  peak VmSwap    : %d kB (%.0f MB)" % (peak["VmSwap"], peak["VmSwap"] / 1024.0), flush=True)
    print("  samples        : %d" % samples, flush=True)
    if os.path.isfile(WORK):
        os.remove(WORK)
    return rc


def main():
    src = sys.argv[1]
    label = sys.argv[2] if len(sys.argv) > 2 else src
    measure(src, label)


if __name__ == "__main__":
    main()
