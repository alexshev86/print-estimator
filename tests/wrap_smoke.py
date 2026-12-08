#!/usr/bin/env python3
"""Wrapper smoke-test: load klipper_estimator_linux as a module and run its
inject_swap_time on a COPY of a G-code (the original is never touched)."""
import importlib.machinery
import importlib.util
import os
import shutil
import sys

DEST = "/data/ad5x/printer_data/tools/klipper_estimator"
SRC = "/data/ad5x/printer_data/gcodes/swap_time_accuracy_PLA_28m5s.gcode"
WORK = "/tmp/calib_wrap_test.gcode"


def load(path):
    loader = importlib.machinery.SourceFileLoader("wrapper", path)
    spec = importlib.util.spec_from_loader("wrapper", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def main():
    wrapper = load(os.path.join(DEST, "klipper_estimator_linux"))
    shutil.copyfile(SRC, WORK)
    res = wrapper.inject_swap_time(os.path.join(DEST, "ifs_calibration.py"),
                                   WORK)
    print("inject_swap_time ->", res)
    n = 0
    with open(WORK, "r", errors="replace") as fh:
        for line in fh:
            if "ESTIMATOR_ADD_TIME" in line:
                n += 1
    print("markers in copy:", n)
    os.unlink(WORK)
    print("copy removed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
