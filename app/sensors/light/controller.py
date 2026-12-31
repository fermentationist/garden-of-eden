"""The light's state machine. One controller, in the garden-api process, decides
what the light should be doing and keeps it that way; the app, the button, MQTT,
the ``light`` command and cron only make requests.

    SCHEDULED_ON / SCHEDULED_OFF   following the schedule
    TEMP_OVERRIDE                  held in the opposite state, for some minutes or
                                   until the next scheduled change
    SCHEDULE_PAUSED                manual only, until resumed
    UNSCHEDULED                    no light schedule: plain manual control

A different brightness while the schedule has the light on is not an override of
its state: that stays SCHEDULED_ON, marked ``adjusted``, until the next change.

What someone asked for is kept in config.LIGHT_CONTROL_FILE, so it survives
restarts and power cuts. Everything else is worked out from the schedule and the
clock each time, so there is no other state that could go stale.
"""

import datetime
import json
import logging
import threading

import config
from app.lib import state as state_lib
from app.lib.persist import write_json_atomic
from app.sensors.schedule import schedule as sched

logger = logging.getLogger(__name__)

SCHEDULED_ON = "SCHEDULED_ON"
SCHEDULED_OFF = "SCHEDULED_OFF"
TEMP_OVERRIDE = "TEMP_OVERRIDE"
SCHEDULE_PAUSED = "SCHEDULE_PAUSED"
UNSCHEDULED = "UNSCHEDULED"

TICK_SECONDS = 2
MAX_OVERRIDE_MINUTES = 24 * 60


class LightController:
    def __init__(self, light, path=None, load_schedule=None, now=None):
        self.light = light
        self.path = path or config.LIGHT_CONTROL_FILE
        self._load_schedule = load_schedule or sched.load_schedule
        self._now = now or datetime.datetime.now
        self._lock = threading.RLock()
        self._thread = None
        self._last_error = None
        self._control = self._read()

    # --- what was asked for ---
    def _read(self):
        control = {
            "mode": "schedule",  # schedule | override | paused
            "level": 0,  # held level, or the manual level when nothing is scheduled
            "bright": config.DEFAULT_BRIGHTNESS or 50,  # used when turned on by hand
            "until": None,  # epoch seconds; None: no fixed end
            "timer": False,  # a number of minutes, rather than the next change
            "opposite": False,  # on while scheduled off, or the reverse
            "schedule": None,  # the lighting the override was made against
            "scheduled": False,
            "vacation": False,
        }
        try:
            with open(self.path) as fh:
                saved = json.load(fh)
            control.update({k: saved[k] for k in control if k in saved})
        except (OSError, ValueError):
            old = state_lib.load_state()  # from before this controller existed
            control["level"] = old["brightness"] if old["light_on"] else 0
        return control

    def _update(self, **changes):
        new = {**self._control, **changes}
        if new != self._control:
            self._control = new
            try:
                write_json_atomic(self.path, new)
            except OSError as exc:
                logger.error("Could not save the light's state: %s", exc)

    def _follow_schedule(self):
        self._update(mode="schedule", until=None, timer=False, opposite=False)

    # --- the machine ---
    def _settle(self):
        """Apply everything that happens by itself: expiry, and schedule changes.
        Returns (schedule, now, scheduled level or None)."""
        schedule, now = self._load_schedule(), self._now()
        scheduled = sched.scheduled_light_level(schedule, now)
        vacation = sched.is_vacation_active(schedule, now.date())
        c = self._control
        if vacation and not c["vacation"] and c["mode"] != "schedule":
            self._follow_schedule()  # leaving on a trip: nothing may keep the plants dark
        if scheduled is None:
            if c["scheduled"]:  # the schedule was just switched off: end what it had started
                self._update(level=c["level"] if c["mode"] == "paused" else 0)
            self._follow_schedule()
        elif c["mode"] == "override":
            same = (c["level"] > 0) == (scheduled > 0)
            if (
                (c["until"] is not None and now.timestamp() >= c["until"])
                or same == c["opposite"]  # the schedule itself switched on or off
                or c["schedule"] != sched.light_fingerprint(schedule)
            ):
                logger.info("Light override ended; following the schedule")
                self._follow_schedule()
        self._update(scheduled=scheduled is not None, vacation=vacation)
        return schedule, now, scheduled

    def _state(self, scheduled):
        c = self._control
        if scheduled is None:
            return UNSCHEDULED
        if c["mode"] == "paused":
            return SCHEDULE_PAUSED
        if c["mode"] == "override" and c["opposite"]:
            return TEMP_OVERRIDE
        return SCHEDULED_ON if scheduled > 0 else SCHEDULED_OFF

    def _target(self, schedule, now, scheduled):
        if scheduled is None or self._control["mode"] != "schedule":
            return self._control["level"]
        return sched.faded_light_level(schedule, now)

    def _apply(self, schedule, now, scheduled):
        target = round(self._target(schedule, now, scheduled))
        try:
            actual = self.light.level()
        except Exception:  # another process released the pin
            actual = None
        if actual is None or abs(actual - target) > 0.5:
            self.light.set_brightness(target)

    def _status(self, schedule, now, scheduled):
        c = self._control
        state = self._state(scheduled)
        adjusted = c["mode"] == "override" and not c["opposite"]
        until = None
        if c["mode"] == "override" and c["until"] is not None:
            until = datetime.datetime.fromtimestamp(c["until"])
        change = sched.next_light_change(schedule, now) if scheduled is not None else None
        target = round(self._target(schedule, now, scheduled))
        return {
            "state": state,
            "on": (scheduled or 0) > 0 if state.startswith("SCHEDULED_") else target > 0,
            "level": target,
            "scheduled": scheduled,
            "adjusted": adjusted,
            "timer": c["timer"],
            # Local time on the Gardyn, without a zone: shown as it is.
            "until": until.strftime("%Y-%m-%dT%H:%M") if until else None,
            "remaining": max(0, round(c["until"] - now.timestamp())) if until else None,
            "next": change and {"at": change[0].strftime("%Y-%m-%dT%H:%M"), "level": change[1]},
        }

    def _run(self, change=None):
        with self._lock:
            settled = self._settle()
            if change:
                change(*settled)
                settled = self._settle()
            self._apply(*settled)
            return self._status(*settled)

    # --- requests ---
    def sync(self):
        return self._run()

    def _hold(self, level, schedule, now, scheduled, minutes=None):
        """Hold ``level`` instead of the schedule, for minutes or until the next change."""
        change = sched.next_light_change(schedule, now)
        if minutes:
            until = now.timestamp() + minutes * 60
        else:
            until = change[0].timestamp() if change else None
        self._update(
            mode="override",
            level=level,
            until=until,
            timer=bool(minutes),
            opposite=(level > 0) != (scheduled > 0),
            schedule=sched.light_fingerprint(schedule),
        )

    def _on_level(self, scheduled):
        return scheduled or self._control["bright"] or 50

    def override(self, on, minutes=None):
        """On or off against the schedule, for ``minutes`` or until its next change."""

        def change(schedule, now, scheduled):
            level = self._on_level(scheduled) if on else 0
            if scheduled is None:
                self._update(level=level)
            elif on == (scheduled > 0):
                self._follow_schedule()  # it changed meanwhile: already as asked
            else:
                self._hold(level, schedule, now, scheduled, minutes)

        return self._run(change)

    def pause(self, on, level=None):
        def change(_schedule, _now, scheduled):
            held = (level or self._on_level(scheduled)) if on else 0
            if scheduled is None:
                self._update(level=held)
            else:
                self._follow_schedule()
                self._update(mode="paused", level=held)

        return self._run(change)

    def resume(self):
        return self._run(lambda *_: self._follow_schedule())

    def set_level(self, level):
        """A brightness (0 = off) from someone who wasn't asked for how long."""

        def change(schedule, now, scheduled):
            c = self._control
            if level:
                self._update(bright=level)
            if scheduled is None or c["mode"] == "paused":
                self._update(level=level)
            elif c["mode"] == "override" and c["opposite"] and (level > 0) == (c["level"] > 0):
                self._update(level=level)  # dimmer or brighter, for the same time
            elif level == scheduled:
                self._follow_schedule()
            else:
                self._hold(level, schedule, now, scheduled)

        return self._run(change)

    def turn_on(self):
        with self._lock:
            _, _, scheduled = self._settle()
            if self._control["mode"] == "paused" or scheduled is None:
                return self.set_level(self._control["level"] or self._on_level(scheduled))
            return self.override(True)

    def toggle(self):
        """The Gardyn's button. It can't ask for how long, so it holds until the
        next scheduled change; pressing again resumes the schedule."""
        with self._lock:
            _, _, scheduled = self._settle()
            state = self._state(scheduled)
            if state == TEMP_OVERRIDE:
                return self.resume()
            if state in (SCHEDULED_ON, SCHEDULED_OFF):
                return self.override(state == SCHEDULED_OFF)
            return self.set_level(0 if self._control["level"] else self._on_level(scheduled))

    # --- keeping it that way ---
    def tick(self):
        try:
            self._run()
            self._last_error = None
        except Exception as exc:  # must never stop the loop
            if str(exc) != self._last_error:
                logger.error("Light controller: %s", exc)
            self._last_error = str(exc)

    def start(self):
        """Start correcting the light continuously. Only garden-api does this."""
        if self._thread:
            return

        def loop():
            wait = threading.Event()
            while True:
                self.tick()
                wait.wait(TICK_SECONDS)

        self._thread = threading.Thread(target=loop, name="light-controller", daemon=True)
        self._thread.start()
        logger.info("Light controller started")
