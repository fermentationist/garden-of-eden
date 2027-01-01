"""Test package bootstrap.

Installs hardware stubs before any ``app`` modules import real GPIO/I2C
libraries, so the suite runs off-Pi. Also ensures the repo root is importable.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# The humidity/temperature drivers refuse to construct without a sensor type;
# default to one so the routes build under the stubs.
os.environ.setdefault("SENSOR_TYPE", "DHT20")

# Never the real state of a Gardyn (or of this computer's home directory).
os.environ["WATER_CALIBRATION_FILE"] = os.path.join(tempfile.mkdtemp(), "water.json")
os.environ["PUMP_RUNS_FILE"] = os.path.join(tempfile.mkdtemp(), "pump_runs.json")
os.environ["LIGHT_CONTROL_FILE"] = os.path.join(tempfile.mkdtemp(), "light_control.json")

from . import _hwstub  # noqa: E402

_hwstub.install()
