"""Drive mqtt.on_message for the HA grow/schedule control topics (offline).

Verifies that commands published by Home Assistant mutate the persisted grow
state / schedule toggles and echo the new state back. crontab writes are stubbed
so nothing touches the host, and the state files live in a temp dir.
"""

import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch


class FakeClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload=None, **kwargs):
        self.published.append((topic, payload))


class FakeMsg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode() if isinstance(payload, str) else payload


class MqttControlTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import config
        import mqtt

        cls.mqtt = mqtt
        cls.config = config
        cls.base = mqtt.BASE_TOPIC

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.config.SCHEDULE_FILE = os.path.join(self.tmp, "sched.json")
        self.config.GROW_STATE_FILE = os.path.join(self.tmp, "grow.json")
        # Never touch the host crontab.
        self.mqtt.sched_lib._read_crontab = lambda: []
        self.mqtt.sched_lib._write_crontab = lambda lines: None
        self.client = FakeClient()
        p = patch.object(self.mqtt, "request_light")  # needs garden-api
        p.start()
        self.addCleanup(p.stop)

    def send(self, suffix, payload):
        self.mqtt.on_message(self.client, None, FakeMsg(f"{self.base}/{suffix}", payload))

    def published_for(self, suffix):
        topic = f"{self.base}/{suffix}"
        return [p for t, p in self.client.published if t == topic]

    # --- schedule toggles ---
    def test_lights_and_pump_and_vacation_toggle(self):
        self.send("schedule/lights/enabled/set", "ON")
        self.send("schedule/pump/enabled/set", "ON")
        self.send("schedule/vacation/enabled/set", "ON")

        sched = self.mqtt.sched_lib.load_schedule()
        self.assertTrue(sched["lights"]["enabled"])
        self.assertTrue(sched["pump"]["enabled"])
        self.assertTrue(sched["vacation"]["enabled"])
        self.assertIn("ON", self.published_for("schedule/lights/enabled"))
        self.assertIn("ON", self.published_for("schedule/vacation/enabled"))

    def test_lights_toggle_off(self):
        self.send("schedule/lights/enabled/set", "ON")
        self.send("schedule/lights/enabled/set", "OFF")
        self.assertFalse(self.mqtt.sched_lib.load_schedule()["lights"]["enabled"])
        self.assertIn("OFF", self.published_for("schedule/lights/enabled"))

    def test_toggle_preserves_per_day_windows(self):
        # A saved per-day schedule must survive an enable toggle from HA.
        self.mqtt.sched_lib.save_schedule(
            {
                "lights": {
                    "enabled": False,
                    "days": {"mon": [{"onTime": "23:00", "offTime": "07:00", "brightness": 80}]},
                },
                "pump": {"enabled": False, "days": {"mon": [{"time": "02:00", "duration": 5}]}},
            }
        )
        self.send("schedule/lights/enabled/set", "ON")
        sched = self.mqtt.sched_lib.load_schedule()
        self.assertTrue(sched["lights"]["enabled"])
        self.assertEqual(sched["lights"]["days"]["mon"][0]["onTime"], "23:00")
        self.assertEqual(sched["pump"]["days"]["mon"][0]["time"], "02:00")

    # --- everyday schedule setters (write one window/run to all 7 days) ---
    def test_set_everyday_light_window(self):
        self.send("schedule/lights/on/set", "23:00:00")
        self.send("schedule/lights/off/set", "07:00:00")
        self.send("schedule/lights/brightness/set", "80")

        days = self.mqtt.sched_lib.load_schedule()["lights"]["days"]
        for day in self.mqtt.sched_lib.DAYS:
            self.assertEqual(days[day][0]["onTime"], "23:00")
            self.assertEqual(days[day][0]["offTime"], "07:00")
            self.assertEqual(days[day][0]["brightness"], 80)
        self.assertIn("23:00:00", self.published_for("schedule/lights/on"))
        self.assertIn("80", self.published_for("schedule/lights/brightness"))

    def test_set_everyday_pump_run(self):
        self.send("schedule/pump/time/set", "02:30:00")
        self.send("schedule/pump/duration/set", "4")

        days = self.mqtt.sched_lib.load_schedule()["pump"]["days"]
        for day in self.mqtt.sched_lib.DAYS:
            self.assertEqual(days[day][0]["time"], "02:30")
            self.assertEqual(days[day][0]["duration"], 4)

    def test_pump_duration_clamped_to_safety_cap(self):
        self.send("schedule/pump/duration/set", "99")  # above the 15-min cap
        run = self.mqtt.sched_lib.load_schedule()["pump"]["days"]["mon"][0]
        self.assertEqual(run["duration"], 15)

    def test_setting_one_light_field_preserves_others(self):
        self.send("schedule/lights/on/set", "23:00:00")
        self.send("schedule/lights/brightness/set", "60")  # must keep onTime 23:00
        mon = self.mqtt.sched_lib.load_schedule()["lights"]["days"]["mon"][0]
        self.assertEqual(mon["onTime"], "23:00")
        self.assertEqual(mon["brightness"], 60)

    # --- grow cycle ---
    def test_grow_stage_set(self):
        self.send("grow/stage/set", "thinning")
        self.assertEqual(self.mqtt.grow_lib.load_state()["stage"], "thinning")
        self.assertIn("thinning", self.published_for("grow/stage"))

    def test_grow_stage_invalid_is_rejected(self):
        self.send("grow/stage/set", "thinning")
        self.send("grow/stage/set", "not_a_stage")  # ValueError -> ignored
        self.assertEqual(self.mqtt.grow_lib.load_state()["stage"], "thinning")

    def test_grow_start_resets(self):
        self.send("grow/stage/set", "harvest")
        self.send("grow/start/set", "PRESS")
        self.assertEqual(self.mqtt.grow_lib.load_state()["stage"], "germination")


class LightStateTestCase(unittest.TestCase):
    """The button and restarts must follow the real light and the schedule."""

    def setUp(self):
        import mqtt

        self.mqtt = mqtt
        self.light = MagicMock()
        self.pump = MagicMock()
        for name, value in (("light", self.light), ("pump", self.pump), ("client", FakeClient())):
            p = patch.object(mqtt, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(mqtt.state_lib, "save_state")
        p.start()
        self.addCleanup(p.stop)

    def api(self, **kwargs):
        p = patch.object(self.mqtt.urllib.request, "urlopen", **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def sent(self, urlopen):
        return [
            (c.args[0].full_url.split(":5000")[1], json.loads(c.args[0].data))
            for c in urlopen.call_args_list
        ]

    def test_button_asks_the_controller(self):
        urlopen = self.api()
        self.light.get_brightness.return_value = 70
        self.mqtt.toggle_light()
        self.assertEqual(self.sent(urlopen), [("/light/control", {"action": "toggle"})])
        self.light.set_duty_cycle.assert_not_called()

    def test_button_still_works_without_garden_api(self):
        self.api(side_effect=OSError("refused"))
        for lit, expected in ((70, 0), (0, self.mqtt.brightness)):
            self.light.reset_mock()
            self.light.get_brightness.return_value = lit
            self.mqtt.toggle_light()
            self.light.set_duty_cycle.assert_called_once_with(expected)

    def test_restart_leaves_the_light_and_pump_to_their_controllers(self):
        urlopen = self.api()
        self.light.get_brightness.return_value = 0
        saved = {"light_on": True, "brightness": 15, "pump_on": True, "speed": 100}
        with patch.object(self.mqtt.state_lib, "load_state", return_value=saved):
            self.mqtt.restore_actuator_state(FakeClient())
        self.assertEqual(self.sent(urlopen), [("/light/control", {"action": "sync"})])
        self.light.set_duty_cycle.assert_not_called()
        self.pump.set_speed.assert_not_called()

    def test_button_asks_for_the_pump_and_flashes_when_the_tank_is_empty(self):
        urlopen = self.api()
        self.pump.get_speed.return_value = 0
        with patch.object(self.mqtt, "flash_lights") as flash:
            self.mqtt.toggle_pump()
            flash.assert_not_called()
            path, body = self.sent(urlopen)[0]
            self.assertEqual((path, body["source"]), ("/pump/run", "button"))
            urlopen.side_effect = urllib.error.HTTPError("u", 409, "empty", {}, None)
            self.mqtt.toggle_pump()
            flash.assert_called_once()
            self.pump.set_speed.assert_not_called()
            self.pump.get_speed.return_value = 50
            urlopen.side_effect = None
            self.mqtt.toggle_pump()
            self.assertEqual(self.sent(urlopen)[-1][0], "/pump/off")

    def test_pump_without_garden_api_gets_its_own_shut_off(self):
        self.api(side_effect=OSError("refused"))
        self.pump.get_speed.return_value = 0
        with patch.object(self.mqtt, "_arm_pump_safety") as arm:
            self.mqtt.toggle_pump()
            self.pump.set_speed.assert_called_once()
            arm.assert_called_once()

    def test_broker_reconnect_does_not_override_manual_changes(self):
        with (
            patch.object(self.mqtt, "_restored", False),
            patch.object(self.mqtt.sched_lib, "refresh") as refresh,
            patch.object(self.mqtt, "restore_actuator_state") as restore,
        ):
            self.mqtt.restore_once(FakeClient())
            self.mqtt.restore_once(FakeClient())
            restore.assert_called_once()
            refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
