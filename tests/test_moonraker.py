#!/usr/bin/env python3
"""print-estimator: the Moonraker component
(moonraker/components/print_estimator.py) with a stand-in server. It
registers the remote method the macro calls and refuses to calibrate while
printing or when the calibration script is missing.

usage: python3 tests/test_moonraker.py
"""
import asyncio
import importlib.util
import os
import sys
import types

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
fails = 0


def check(name, cond):
    global fails
    print("%s %s" % ("ok  " if cond else "FAIL", name))
    fails += not cond


# Moonraker imports a component as moonraker.components.<name>
pkg = types.ModuleType("moonraker")
pkg.__path__ = []
common = types.ModuleType("moonraker.common")
common.RequestType = None
sys.modules.update({"moonraker": pkg, "moonraker.common": common})
comps = types.ModuleType("moonraker.components")
comps.__path__ = []
sys.modules["moonraker.components"] = comps
spec = importlib.util.spec_from_file_location(
    "moonraker.components.print_estimator",
    os.path.join(PLUGIN, "moonraker", "components", "print_estimator.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class Server:
    def __init__(self, state="standby"):
        self.remote = {}
        self.events = []
        self.state = state

    def register_remote_method(self, name, cb, **kw):
        self.remote[name] = cb

    def send_event(self, event, payload):
        self.events.append((event, payload))

    def lookup_component(self, name, default=None):
        return self

    async def query_objects(self, objs, default=None):
        return {"print_stats": {"state": self.state}}


class Config:
    def __init__(self, options):
        self.server, self.options = Server(), options

    def get_server(self):
        return self.server

    def get(self, option, default=None):
        return self.options.get(option, default)


config = Config({})
comp = mod.load_component(config)
check("remote method registered",
      "print_estimator_calibrate" in config.server.remote)

# The script is missing (the default path is not installed here): report it
# in the console, do not crash.
comp.script = "/nonexistent/ifs_calibration.py"
asyncio.run(config.server.remote["print_estimator_calibrate"]())
check("missing script reported",
      any("не найден" in p for _e, p in config.server.events))

# While printing: refused.
config.server.state = "printing"
comp.script = __file__
asyncio.run(config.server.remote["print_estimator_calibrate"]())
check("printing refused",
      any("идёт печать" in p for _e, p in config.server.events))

print("%d failed" % fails if fails else "all passed")
sys.exit(1 if fails else 0)
