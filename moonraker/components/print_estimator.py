# print-estimator: the Moonraker part. Registers the remote method
# `print_estimator_calibrate`, which the Klipper macro
# PRINT_ESTIMATOR_CALIBRATE (plugin.cfg, a button in Fluidd's macro panel)
# calls, and which the wrapper's warning dialog triggers through the same
# macro. The method starts the calibration script in the background (it runs
# a real print and takes minutes) and answers in the G-code console.
#
# The calibration script is the one root/install.sh puts next to the estimator
# wrapper, so the command line and the button run exactly the same code.
#
# Moonraker loads this component because moonraker.conf has a
# [print_estimator] section (a component without its section is not loaded).
import asyncio
import logging
import os

NAME = 'print_estimator'
CALIBRATE_METHOD = 'print_estimator_calibrate'

# Installed by root/install.sh (the same folder the [analysis] wrapper uses).
CALIB_SCRIPT = os.environ.get(
    'KILN_IFS_CALIBRATION',
    '/data/ad5x/printer_data/tools/klipper_estimator/ifs_calibration.py')
CALIB_LOG = os.environ.get(
    'KILN_CALIB_LOG',
    '/data/ad5x/printer_data/logs/print_estimator_calibration.log')
PYTHON = os.environ.get('KILN_PYTHON', 'python3')


class PrintEstimator:
    def __init__(self, config):
        self.server = config.get_server()
        self.script = config.get('calibration_script', CALIB_SCRIPT)
        self.log = config.get('calibration_log', CALIB_LOG)
        self.server.register_remote_method(CALIBRATE_METHOD,
                                           self.cmd_calibrate)

    def _say(self, line):
        """One line into Klipper's console (Fluidd/Mainsail)."""
        self.server.send_event('server:gcode_response', '// ' + line)

    async def _print_state(self):
        kapis = self.server.lookup_component('klippy_apis', None)
        if kapis is None:
            return None
        try:
            res = await kapis.query_objects({'print_stats': ['state']}, None)
        except Exception:  # noqa: BLE001
            return None
        stats = (res or {}).get('print_stats') or {}
        return stats.get('state')

    async def cmd_calibrate(self, ftype='', **kwargs):
        """PRINT_ESTIMATOR_CALIBRATE: start the calibration in the background.
        `ftype` -- the filament type from the macro (params.TYPE); the answer
        is in the G-code console. Refused while printing."""
        ftype = (ftype or '').strip().upper()
        if not os.path.isfile(self.script):
            self._say('print-estimator: не найден %s' % self.script)
            return
        state = await self._print_state()
        if state == 'printing':
            self._say('print-estimator: идёт печать -- калибровка невозможна')
            return
        asyncio.ensure_future(self._run(ftype))

    async def _run(self, ftype=''):
        label = (' ' + ftype) if ftype else ''
        self._say('print-estimator: запускаю калибровку%s (лог: %s)...'
                  % (label, self.log))
        out = None
        try:
            out = open(self.log, 'ab')
        except OSError:
            out = asyncio.subprocess.DEVNULL
        cmd = [PYTHON, self.script, 'calibrate', '--type', ftype]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=out, stderr=asyncio.subprocess.STDOUT)
            rc = await proc.wait()
        except Exception as e:  # noqa: BLE001
            logging.exception('print-estimator: калибровка')
            self._say('print-estimator: не удалось запустить калибровку: %s' % e)
            return
        finally:
            if hasattr(out, 'close'):
                try:
                    out.close()
                except OSError:
                    pass
        if rc == 0:
            self._say('print-estimator: калибровка завершена, время сохранено.')
        else:
            self._say('print-estimator: калибровка завершилась с ошибкой '
                      '(код %d), подробности в %s' % (rc, self.log))


def load_component(config):
    return PrintEstimator(config)
