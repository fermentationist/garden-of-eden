"""The pump's state machine. One controller, in the garden-api process, runs the pump;
the schedule, the app, the button, MQTT and the ``water`` command only make requests.

    IDLE -> WATERING -> IDLE
                WATERING -> STUCK -> IDLE    it can't be switched off; keeps trying

Every run has an end, and isn't over until the pump is really off. Before starting, the
tank is checked: an empty one is refused (the pump would run dry), unless the caller
insists. If the sensor can't say, watering goes ahead, because dry roots are worse than
a dry pump.

Each run is recorded with its outcome and the current the pump drew, which shows
whether it really pumped, and over time whether it's wearing out or clogging up.
"""

import json
import logging
import os
import statistics
import threading
import time

import config
from app.lib import water
from app.lib.persist import write_json_atomic

logger = logging.getLogger(__name__)

KEEP_RUNS = 200
TICK_SECONDS = 2
SETTLE_SECONDS = 4  # the starting surge says nothing about the pump's health
# After failing to stop the pump for this long, restart the service: that makes new
# connections, and the first thing it does is switch the pump off (see reset).
GIVE_UP_SECONDS = 30
# Readings beyond this aren't a water surface: no echo, or a broken sensor.
MAX_PLAUSIBLE_CM = 60


class TankEmpty(Exception):
    """Refused: the pump would run dry."""


class CurrentMeter:
    """Pump current in mA from the INA219; None when it can't be read."""

    def __init__(self):
        self._ina = None

    def __call__(self):
        try:
            if self._ina is None:
                from ina219 import INA219

                self._ina = INA219(0.08, address=config.INA219_ADDRESS)
            # 32 V, +-320 mV, 128-sample averaging: each reading spans about three pulses
            # of the 50 Hz drive, where a single sample would hit a random spot. Set every
            # time, because /pump/stats uses other settings.
            self._ina.configure(1, 3, 15, 15)
            time.sleep(0.2)
            return float(self._ina.current())
        except Exception as exc:
            logger.debug("Pump current not available: %s", exc)
            self._ina = None
            return None


def direct_off():
    """Switch the pin off over a new connection to pigpiod, in case ours is broken."""
    import pigpio

    pi = pigpio.pi(*([config.PIGPIO_HOST, config.PIGPIO_PORT] if config.PIGPIO_HOST else []))
    try:
        if not pi.connected:
            raise OSError("pigpiod can't be reached")
        pi.write(config.PUMP_PIN, 0)
    finally:
        pi.stop()


def restart_service():
    logger.critical("The pump can't be switched off: restarting the service")
    logging.shutdown()
    os._exit(1)  # systemd starts it again


class PumpController:
    def __init__(
        self,
        pump,
        read_cm,
        current=None,
        path=None,
        clock=time.time,
        tick=TICK_SECONDS,
        last_resorts=(direct_off, restart_service),
    ):
        self.pump = pump
        self._read_cm = read_cm
        self._current = current or CurrentMeter()
        self.path = path or config.PUMP_RUNS_FILE
        self._clock = clock
        self._tick = tick
        self._direct_off, self._restart = last_resorts
        self._stuck_since = None
        self._lock = threading.RLock()
        self._run = None  # the run in progress
        self._wake = threading.Event()
        self._runs = self._load()

    # --- records ---
    def _load(self):
        try:
            with open(self.path) as fh:
                saved = json.load(fh)
            runs = [r for r in saved["runs"] if isinstance(r, dict)]
            if saved.get("active"):  # the power or the service went while watering
                runs.append({**saved["active"], "result": "interrupted"})
            return runs[-KEEP_RUNS:]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.error("Starting a new record of pump runs: %s", exc)
            return []

    def _save(self):
        active = {k: v for k, v in self._run.items() if k[0] != "_"} if self._run else None
        try:
            write_json_atomic(self.path, {"active": active, "runs": self._runs})
        except OSError as exc:
            logger.error("Could not save the pump's record: %s", exc)

    def runs(self):
        with self._lock:
            return list(self._runs)

    # --- the tank ---
    def tank(self):
        """{"cm", "gallons", "empty"}; empty is None when the sensor can't say."""
        readings = []
        for _ in range(5):
            try:
                readings.append(float(self._read_cm()))
            except Exception:
                logger.debug("Distance reading failed", exc_info=True)
        cm = round(statistics.median(readings), 2) if readings else None
        if cm is None or not 0 < cm <= MAX_PLAUSIBLE_CM:
            return {"cm": cm, "gallons": None, "empty": None}
        calibration = water.load_calibration()
        return {
            "cm": cm,
            "gallons": water.tank_gallons(cm, calibration, digits=2),
            "empty": water.is_empty(cm, calibration),
        }

    # --- requests ---
    def start(self, source, seconds, speed, force=False):
        """Water for ``seconds``. Raises TankEmpty when there's nothing to pump."""
        seconds = max(1, min(int(seconds), config.MAX_PUMP_RUN_SECONDS))
        with self._lock:
            if self._run:  # already running: until the later of the two ends
                run = self._run
                run.pop("_result", None)
                self._stuck_since = None  # it's meant to run now; stopping starts afresh
                run["_until"] = max(run["_until"], self._clock() + seconds)
                run["asked"] = round(run["_until"] - run["_start"])
                run["speed"] = speed
                self.pump.set_speed(speed)
                return self.status()
            tank = self.tank()
            now = self._clock()
            run = {
                "at": int(now),
                "source": source,
                "asked": seconds,
                "speed": speed,
                "cm": tank["cm"],
                "gallons": tank["gallons"],
            }
            if tank["empty"] and not force:
                logger.warning("Not watering (%s): the tank is empty (%s)", source, tank)
                self._runs = [*self._runs, {**run, "seconds": 0, "result": "skipped"}][-KEEP_RUNS:]
                self._save()
                raise TankEmpty("The tank is empty.")
            self.pump.set_speed(speed)
            logger.info("Watering for %ss at %s%% (%s)", seconds, speed, source)
            self._begin(run, now + seconds)
            return self.status()

    def _begin(self, run, until):
        self._run = {**run, "_start": self._clock(), "_until": until, "_ma": []}
        self._save()
        self._wake = threading.Event()
        args = (self._run, self._wake)
        threading.Thread(target=self._watch, args=args, name="pump", daemon=True).start()

    def stop(self):
        with self._lock:
            # Always, whatever we think it's doing.
            if not self._off():
                if not self._run:  # so that someone keeps trying
                    now = self._clock()
                    run = {"at": int(now), "source": "stop", "asked": 0, "speed": 0}
                    self._begin({**run, "cm": None, "gallons": None}, now)
                self._run["_result"] = "stopped"
                self._run["_until"] = min(self._run["_until"], self._clock())
            elif self._run:
                self._finish("stopped")
            return self.status()

    def status(self):
        with self._lock:
            run = self._run
            scheduled = [r for r in self._runs if r.get("source") == "schedule"]
            return {
                "state": "STUCK" if self._stuck_since else "WATERING" if run else "IDLE",
                "source": run and run["source"],
                "speed": run["speed"] if run else 0,
                "remaining": max(0, round(run["_until"] - self._clock())) if run else None,
                "last": self._runs[-1] if self._runs else None,
                "last_scheduled": scheduled[-1] if scheduled else None,
            }

    def reset(self):
        """When the service starts: nothing may be left running without an end."""
        with self._lock:
            self._run = None
            self.pump.off()
            self._save()

    # --- the run ---
    def _finish(self, result):
        run = self._run
        self._run = None
        self._wake.set()
        ma = run["_ma"]
        record = {k: v for k, v in run.items() if k[0] != "_"}
        record["seconds"] = max(0, round(min(self._clock(), run["_until"]) - run["_start"]))
        record["result"] = result
        if ma:
            mean = statistics.fmean(ma)
            record["ma"] = round(mean)
            record["cv"] = round(statistics.pstdev(ma) / mean, 3) if mean > 1 else None
            record["samples"] = len(ma)
        self._runs = [*self._runs, record][-KEEP_RUNS:]
        self._save()
        logger.info("Watering %s: %s", result, record)

    def _watch(self, run, wake):
        """Ends the run on time, keeps the pump going meanwhile, and measures it."""
        while True:
            with self._lock:
                if self._run is not run:
                    return  # stopped
                left = run["_until"] - self._clock()
                if left <= 0:
                    if self._off():
                        self._finish(run.get("_result", "done"))
                        return
                    wait = self._tick  # not over until it's off
                else:
                    wait = max(0.02, min(self._tick, left))
                    self._keep_running(run)
            if left > 0 and self._clock() - run["at"] >= SETTLE_SECONDS:
                ma = self._current()  # outside the lock: takes a moment
                if ma is not None:
                    run["_ma"].append(ma)
            wake.wait(wait)

    def _keep_running(self, run):
        try:
            if abs(self.pump.level() - run["speed"]) > 0.5:
                self.pump.set_speed(run["speed"])  # another process let go of the pin
        except Exception as exc:
            logger.error("Pump: %s", exc)

    def _off(self):
        """Switch the pump off; False if that didn't work."""
        try:
            self.pump.off()
            self._stuck_since = None
            return True
        except Exception as exc:
            now = self._clock()
            if self._stuck_since is None:
                self._stuck_since = now
                logger.critical("Could not switch the pump off: %s", exc)
            try:
                self._direct_off()
                self._stuck_since = None
                logger.warning("Switched the pump off over a new connection")
                return True
            except Exception as other:
                logger.error("Nor over a new connection: %s", other)
            if now - self._stuck_since >= GIVE_UP_SECONDS:
                self._restart()
            return False
