"""The light/pump command-line scripts (run by cron for the schedule) must leave
the pin driven when they exit. gpiozero releases its pins when objects are
garbage-collected at interpreter exit, which switched scheduled lights and
watering off the moment the command finished.

Runs the real scripts in a subprocess against small stand-ins for gpiozero and
pigpio that model that release and record the pin's level in a file.
"""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STUB_GPIOZERO = """
import os
_FD = os.open(os.environ["PIN_LOG"], os.O_WRONLY | os.O_CREAT | os.O_APPEND)
def _log(event, value, write=os.write, fd=_FD):  # bound early: used during interpreter exit
    write(fd, f"{event} {value:.2f}\\n".encode())
class PWMLED:
    def __init__(self, pin, pin_factory=None, initial_value=0):
        self._v = None
        self.value = initial_value
    @property
    def value(self):
        return self._v
    @value.setter
    def value(self, v):
        self._v = v
        _log("set", v)
    def close(self, log=_log):
        if self._v is not None:
            self._v = None
            log("released", 0)
    def __del__(self):
        self.close()
"""

STUB_PIGPIO = """
import os
class error(Exception):
    pass
class pi:
    connected = True
    def __init__(self, *a): pass
    def set_PWM_frequency(self, *a): return 0
    def get_PWM_range(self, pin): return 10000
    def get_PWM_dutycycle(self, pin):
        v = os.environ.get("PIN_NOW")
        if v is None:
            raise error("GPIO is not in use for PWM")
        return int(float(v) * 10000)
    def stop(self): pass
"""


class CliPinTestCase(unittest.TestCase):
    def run_cli(self, script, *args, now=None):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "gpiozero", "pins"))
            files = {
                "gpiozero/__init__.py": STUB_GPIOZERO,
                "gpiozero/pins/__init__.py": "",
                "gpiozero/pins/pigpio.py": "class PiGPIOFactory:\n    def __init__(self, **k): pass\n",
                "pigpio.py": STUB_PIGPIO,
            }
            for name, body in files.items():
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write(textwrap.dedent(body))
            log = os.path.join(tmp, "pin.log")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([tmp, ROOT]), PIN_LOG=log)
            env.pop("PIN_NOW", None)
            if now is not None:
                env["PIN_NOW"] = str(now)
            result = subprocess.run(
                [sys.executable, os.path.join(ROOT, script), *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            with open(log) as fh:
                return fh.read().split("\n")[:-1]

    def test_pump_keeps_running_after_the_command_exits(self):
        events = self.run_cli("app/sensors/pump/pump.py", "--on", "--speed", "50")
        self.assertEqual(events[-1], "set 0.50")

    def test_light_stays_on_after_the_command_exits(self):
        events = self.run_cli("app/sensors/light/light.py", "--on", "--brightness", "70")
        self.assertEqual(events[-1], "set 0.70")

    def test_off_commands_end_at_zero(self):
        for script in ("app/sensors/pump/pump.py", "app/sensors/light/light.py"):
            self.assertEqual(self.run_cli(script, "--off")[-1].split()[1], "0.00", script)

    def test_light_command_starts_from_the_current_level(self):
        """Otherwise a sunset fade (80% -> 0) snaps to dark at once."""
        events = self.run_cli("app/sensors/light/light.py", "--brightness", "60", now=0.8)
        self.assertEqual(events[0], "set 0.80")
        self.assertNotIn("set 0.00", events)


if __name__ == "__main__":
    unittest.main()
