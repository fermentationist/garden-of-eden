"""The light's state machine: every transition, and what must survive or end it."""

import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from app.sensors.light.controller import LightController
from app.sensors.schedule import schedule as sched

DAY = [  # 80% from 6, 100% from 8, 80% from 19, off at 21
    {"onTime": "06:00", "offTime": "08:00", "brightness": 80},
    {"onTime": "08:00", "offTime": "19:00", "brightness": 100},
    {"onTime": "19:00", "offTime": "21:00", "brightness": 80},
]


class FakeLight:
    def __init__(self):
        self.value, self.sets = 0, []

    def level(self):
        if self.value is None:
            raise RuntimeError("GPIO is not in use for PWM")
        return self.value

    def set_brightness(self, value):
        self.value = value
        self.sets.append(value)


class LightControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "control.json")
        self.schedule = {"lights": {"enabled": True, "days": {d: DAY for d in sched.DAYS}}}
        self.light = FakeLight()
        self.at(12, 0)
        p = patch(
            "app.sensors.light.controller.state_lib.load_state",
            return_value={"light_on": False, "brightness": 50},
        )
        p.start()
        self.addCleanup(p.stop)
        self.c = self.restart()

    def restart(self):
        return LightController(
            self.light,
            self.path,
            load_schedule=lambda: sched.normalize_schedule(self.schedule),
            now=lambda: self.now,
        )

    def at(self, hour, minute=0, second=0, day=31):
        self.now = datetime.datetime(2026, 12, day, hour, minute, second)

    def see(self):
        """(state, brightness the light is really at), after the controller has looked."""
        status = self.c.sync()
        return status["state"], self.light.value

    # --- following the schedule ---
    def test_follows_the_schedule_through_the_day(self):
        for hour, expected in (
            (5, ("SCHEDULED_OFF", 0)),
            (7, ("SCHEDULED_ON", 80)),
            (12, ("SCHEDULED_ON", 100)),
            (20, ("SCHEDULED_ON", 80)),
            (21, ("SCHEDULED_OFF", 0)),
        ):
            self.at(hour)
            self.assertEqual(self.see(), expected)

    def test_corrects_drift_and_otherwise_leaves_the_pin_alone(self):
        self.see()
        self.see()
        self.assertEqual(self.light.sets, [100])
        for wrong in (0, 40, None):  # None: another process released the pin
            self.light.value = wrong
            self.assertEqual(self.see(), ("SCHEDULED_ON", 100))

    # --- SCHEDULED_ON / SCHEDULED_OFF -> TEMP_OVERRIDE ---
    def test_off_for_some_minutes(self):
        status = self.c.override(False, 15)
        self.assertEqual(status["state"], "TEMP_OVERRIDE")
        self.assertEqual((status["until"], status["remaining"]), ("2026-12-31T12:15", 900))
        self.assertTrue(status["timer"])
        self.at(12, 14, 59)
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        self.at(12, 15)
        self.assertEqual(self.see(), ("SCHEDULED_ON", 100))

    def test_on_for_some_minutes_at_the_last_brightness_used(self):
        self.at(22)
        self.c.set_level(35)
        self.c.resume()
        self.assertEqual(self.see(), ("SCHEDULED_OFF", 0))
        self.c.override(True, 5)
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 35))
        self.at(22, 5)
        self.assertEqual(self.see(), ("SCHEDULED_OFF", 0))

    def test_until_the_next_scheduled_change(self):
        status = self.c.override(False)
        self.assertEqual((status["until"], status["timer"]), ("2026-12-31T19:00", False))
        self.at(18, 59, 59)
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        self.at(19, 0, 0)
        self.assertEqual(self.c.sync()["state"], "SCHEDULED_ON")
        self.at(19, 1)
        self.assertEqual(self.see(), ("SCHEDULED_ON", 80))

    def test_on_until_tomorrow_morning(self):
        self.at(22, day=30)
        self.assertEqual(self.c.override(True)["until"], "2026-12-31T06:00")
        self.at(5, 59)
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 50))
        self.at(6, 0)
        self.assertEqual(self.see(), ("SCHEDULED_ON", 80))

    def test_a_timer_outlasts_a_mere_brightness_change_but_not_the_off_time(self):
        self.at(18, 45)
        self.c.override(False, 30)
        self.at(19, 5)  # 100% became 80%: still asked to be off
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        self.at(19, 15)
        self.assertEqual(self.see(), ("SCHEDULED_ON", 80))
        self.at(20, 50)
        self.c.override(False, 30)
        self.at(21, 0)
        self.assertEqual(self.see(), ("SCHEDULED_OFF", 0))
        self.at(21, 10)
        self.assertIsNone(self.c.sync()["until"], "nothing left over")

    def test_asking_for_what_the_schedule_already_does_just_follows_it(self):
        # A dialog left open while the scheduled time passed.
        self.at(21, 1)
        self.assertEqual(self.c.override(False, 60)["state"], "SCHEDULED_OFF")

    # --- TEMP_OVERRIDE -> schedule ---
    def test_resume(self):
        self.c.override(False, 60)
        self.assertEqual(self.c.resume()["state"], "SCHEDULED_ON")
        self.assertEqual(self.light.value, 100)

    def test_changing_the_lighting_ends_an_override_and_changing_the_watering_does_not(self):
        self.c.override(False, 60)
        self.schedule = {**self.schedule, "pump": {"enabled": True, "days": {}}}
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        brighter = [{"onTime": "06:00", "offTime": "21:00", "brightness": 90}]
        self.schedule = {"lights": {"enabled": True, "days": {d: brighter for d in sched.DAYS}}}
        self.assertEqual(self.see(), ("SCHEDULED_ON", 90))

    # --- SCHEDULE_PAUSED ---
    def test_paused_is_manual_until_resumed(self):
        self.c.pause(False)
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 0))
        self.at(20)
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 0))
        self.c.set_level(60)
        self.at(23)
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 60))
        self.c.toggle()
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 0))
        self.c.toggle()
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 60))
        self.assertEqual(self.c.resume()["state"], "SCHEDULED_OFF")
        self.assertEqual(self.light.value, 0)

    def test_vacation_mode_ends_a_pause(self):
        self.c.pause(False)
        self.schedule = {**self.schedule, "vacation": {"enabled": True, "until": None}}
        self.assertEqual(self.see(), ("SCHEDULED_ON", 50))
        self.c.pause(False)  # but it can be paused during vacation mode
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 0))

    # --- brightness while scheduled on ---
    def test_dimming_keeps_the_state_and_lasts_until_the_next_change(self):
        status = self.c.set_level(40)
        self.assertEqual((status["state"], status["adjusted"]), ("SCHEDULED_ON", True))
        self.assertEqual(status["until"], "2026-12-31T19:00")
        self.at(19, 1)
        self.assertEqual(self.see(), ("SCHEDULED_ON", 80))
        self.c.set_level(40)
        self.assertFalse(self.c.set_level(80)["adjusted"], "back at the scheduled level")

    def test_brightness_during_an_override_keeps_its_time(self):
        self.at(22)
        self.c.override(True, 30)
        self.assertEqual(self.c.set_level(20)["until"], "2026-12-31T22:30")
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 20))
        self.assertEqual(self.c.set_level(0)["state"], "SCHEDULED_OFF")

    def test_asking_twice_for_off_keeps_the_timer(self):
        self.c.override(False, 15)
        self.assertEqual(self.c.set_level(0)["until"], "2026-12-31T12:15")

    # --- the button ---
    def test_button(self):
        self.c.toggle()
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        self.c.toggle()
        self.assertEqual(self.see(), ("SCHEDULED_ON", 100))
        self.at(22)
        self.c.toggle()
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 50))

    # --- no light schedule ---
    def test_without_a_schedule_it_is_plain_manual(self):
        self.schedule = {}
        self.c = self.restart()
        self.assertEqual(self.see(), ("UNSCHEDULED", 0))
        self.c.toggle()
        self.at(3)
        self.assertEqual(self.see(), ("UNSCHEDULED", 50))
        self.c.override(False, 5)
        self.at(4)
        self.assertEqual(self.see(), ("UNSCHEDULED", 0))
        self.c.turn_on()
        self.assertEqual(self.see(), ("UNSCHEDULED", 50))

    def test_switching_the_light_schedule_off_ends_what_it_started(self):
        self.see()
        self.schedule = {"lights": {**self.schedule["lights"], "enabled": False}}
        self.assertEqual(self.see(), ("UNSCHEDULED", 0))

    # --- restarts ---
    def test_everything_survives_a_restart(self):
        self.c.override(False, 15)
        self.light.value = 0
        self.at(12, 10)
        self.c = self.restart()
        self.assertEqual(self.see(), ("TEMP_OVERRIDE", 0))
        self.at(12, 20)  # it expired while the Gardyn was unplugged
        self.c = self.restart()
        self.assertEqual(self.see(), ("SCHEDULED_ON", 100))
        self.c.pause(False)
        self.at(9, day=31)
        self.c = self.restart()
        self.assertEqual(self.see(), ("SCHEDULE_PAUSED", 0))

    def test_a_damaged_file_means_following_the_schedule(self):
        with open(self.path, "w") as fh:
            fh.write("{oops")
        self.c = self.restart()
        self.assertEqual(self.see(), ("SCHEDULED_ON", 100))

    def test_writes_only_when_something_was_asked(self):
        self.see()
        with patch("app.sensors.light.controller.write_json_atomic") as write:
            for minute in range(60):
                self.at(13, minute)
                self.see()
            write.assert_not_called()  # spares the memory card

    def test_the_loop_survives_errors(self):
        with patch.object(self.c, "_run", side_effect=RuntimeError("no pigpiod")):
            with self.assertLogs("app.sensors.light.controller", "ERROR") as logs:
                for _ in range(3):
                    self.c.tick()
        self.assertEqual(len(logs.output), 1, "the same error isn't repeated every 2 seconds")

    def test_saved_file_is_readable_by_the_light_command(self):
        self.c.pause(False)
        with open(self.path) as fh:
            text = fh.read()
        self.assertRegex(text, r'"mode": *"paused"')
        self.assertEqual(json.loads(text)["mode"], "paused")


if __name__ == "__main__":
    unittest.main()
