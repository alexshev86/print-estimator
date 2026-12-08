import configparser
import os
import shutil
import sys
import tempfile

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "print-estimator"

fails = 0


def check(name, cond):
    global fails
    print("%s %s" % ("ok  " if cond else "FAIL", name))
    fails += not cond


# plugin.cfg declares the Fluidd macro button that starts a calibration. The
# macro calls the Moonraker remote method print_estimator_calibrate.
with open(os.path.join(PLUGIN, "plugin.cfg")) as f:
    text = "\n".join(l.split("#", 1)[0] for l in f.read().split("\n"))
cfg = configparser.RawConfigParser(strict=False)
cfg.read_string(text)
check("plugin.cfg has PRINT_ESTIMATOR_CALIBRATE macro",
      cfg.has_section("gcode_macro PRINT_ESTIMATOR_CALIBRATE"))
if cfg.has_section("gcode_macro PRINT_ESTIMATOR_CALIBRATE"):
    check("macro calls the remote method",
          "print_estimator_calibrate"
          in cfg.get("gcode_macro PRINT_ESTIMATOR_CALIBRATE", "gcode",
                     fallback=""))

# The plugin has no Klipper module: the button lives in plugin.cfg, the work
# in a Moonraker component (module name uses underscores, not the dashes of
# the plugin name).
MOD = NAME.replace("-", "_")
check("no extras/ module",
      not os.path.isfile(os.path.join(PLUGIN, "extras", MOD + ".py")))
check("moonraker component",
      os.path.isfile(
          os.path.join(PLUGIN, "moonraker", "components", MOD + ".py")))

# root/ ships the files [analysis] needs and the hooks that copy them.
check("root/install.sh", os.path.isfile(os.path.join(PLUGIN, "root", "install.sh")))
check("root/update.sh", os.path.isfile(os.path.join(PLUGIN, "root", "update.sh")))
check("root/uninstall.sh",
      os.path.isfile(os.path.join(PLUGIN, "root", "uninstall.sh")))
check("root/klipper_estimator_linux",
      os.path.isfile(os.path.join(PLUGIN, "root", "klipper_estimator_linux")))
check("root/klipper_estimator_linux.real",
      os.path.isfile(os.path.join(PLUGIN, "root", "klipper_estimator_linux.real")))
check("root/ifs-swap-time.py",
      os.path.isfile(os.path.join(PLUGIN, "root", "ifs-swap-time.py")))

# moonraker.conf declares [analysis], with auto analysis off: nothing
# happens on upload, the owner runs "Perform Time Analysis" on demand.
mr = configparser.RawConfigParser(strict=False)
with open(os.path.join(PLUGIN, "moonraker.conf")) as f:
    mr.read_string("\n".join(l.split("#", 1)[0] for l in f.read().split("\n")))
check("moonraker.conf has [analysis]", mr.has_section("analysis"))
if mr.has_section("analysis"):
    check("[analysis] platform is linux",
          mr.get("analysis", "platform", fallback="") == "linux")
    check("[analysis] auto analysis off",
          mr.getboolean("analysis", "enable_auto_analysis", fallback=True) is False)
# The Moonraker component is only loaded when its section is present.
check("moonraker.conf has [print_estimator]", mr.has_section("print_estimator"))

tools = os.environ.get("KILN_TOOLS")
if tools:
    sys.path.insert(0, tools)
    import plugin_harness as kiln
    tmp = tempfile.mkdtemp()
    try:
        sections = {s: dict(cfg.items(s)) for s in cfg.sections()}
        rig = kiln.Rig(tmp, sections=sections)
        shutil.copytree(PLUGIN, os.path.join(rig.user, NAME),
                        ignore=shutil.ignore_patterns("__pycache__", ".git"))
        rig.start()
        root = any(os.path.isfile(os.path.join(PLUGIN, "root", h))
                   for h in ("install.sh", "update.sh", "uninstall.sh"))
        params = {"NAME": NAME, "RESTART": "0"}
        if root:
            params["ROOT"] = "1"
        res = rig.gc("ENABLE_PLUGIN", **params)
        if root and res == "ok":
            rig.root_answer("ok")
        check("ENABLE_PLUGIN", res == "ok" and NAME in rig.enabled())
        rig.start()
        check("loaded, not skipped", NAME in rig.mod.active and not rig.mod.warnings)
    finally:
        shutil.rmtree(tmp)
else:
    print("skip Kiln's plugin manager (KILN_TOOLS not set)")

print("%d failed" % fails if fails else "all passed")
sys.exit(1 if fails else 0)
