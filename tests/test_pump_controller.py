"""The pump's state machine: every run ends, empty tanks are refused, and all of it is recorded."""

import os
import tempfile
import time
import unittest
from unittest import mock

import config
from app import create_app
from app.lib import water
from app.sensors.pump import routes
from app.sensors.pump.controller import PumpController, TankEmpty


class FakePump:
    def __init__(self):
        self.value = 0

    def set_speed(self, value):
        self.value = value

    def off(self):
        self.value = 0

    def level(self):
        return self.value


class PumpControllerTestCase(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "runs.json")
        self.pump, self.cm, self.ma = FakePump(), 10.0, 430.0
        self.offset = 0
        self.c = self.make()
        self.addCleanup(lambda: self.c.stop())
        water.clear_calibration()
        self.addCleanup(water.clear_calibration)

    def make(self):
        return PumpController(
            self.pump,
            lambda: self.cm,
            current=lambda: self.ma,
            path=self.path,
            clock=lambda: time.time() + self.offset,
            tick=0.02,
        )

    def wait(self, check):
        for _ in range(200):
            if check():
                return
            time.sleep(0.02)
        self.fail("timed out")

    def test_a_run_ends_by_itself_and_is_recorded(self):
        status = self.c.start("schedule", 300, 50)
        self.assertEqual((status["state"], status["source"]), ("WATERING", "schedule"))
        self.assertEqual(self.pump.value, 50)
        self.offset = 10
        self.wait(lambda: self.c._run["_ma"] and len(self.c._run["_ma"]) > 3)
        self.offset = 301
        self.wait(lambda: self.c.status()["state"] == "IDLE")
        self.assertEqual(self.pump.value, 0)
        run = self.c.status()["last_scheduled"]
        self.assertEqual((run["result"], run["seconds"], run["ma"]), ("done", 300, 430))
        self.assertEqual((run["cm"], run["gallons"], run["cv"]), (10.0, 3.33, 0))

    def test_an_empty_tank_is_refused_and_recorded(self):
        self.cm = 21
        with self.assertRaises(TankEmpty):
            self.c.start("schedule", 300, 50)
        self.assertEqual(self.pump.value, 0)
        self.assertEqual(self.c.status()["last_scheduled"]["result"], "skipped")
        self.c.start("manual", 60, 100, force=True)
        self.assertEqual(self.pump.value, 100)

    def test_a_measured_tank_keeps_a_reserve_and_an_estimated_one_does_not(self):
        water.save_calibration([{"cm": 18, "gallons": 0}, {"cm": 3, "gallons": 5}], 1)
        self.cm = 17.4  # 0.2 gallons
        self.assertTrue(self.c.tank()["empty"])
        self.cm = 16
        self.assertFalse(self.c.tank()["empty"])
        water.save_calibration([{"cm": 10, "gallons": 3}], 1)  # one point: 19 cm would be empty
        self.cm = 18.5
        self.assertFalse(self.c.tank()["empty"])
        self.cm = 19.5
        self.assertTrue(self.c.tank()["empty"])

    def test_waters_when_the_sensor_cannot_say(self):
        for cm in (100.0, 0, None):  # no echo; nonsense; an error
            self.cm = cm
            self.assertIsNone(self.c.tank()["empty"], cm)
            self.c.start("schedule", 60, 50)
            self.assertEqual(self.pump.value, 50)
            self.c.stop()

    def test_stopping_early(self):
        self.c.start("manual", 300, 100)
        self.offset = 42
        self.c.stop()
        run = self.c.runs()[-1]
        self.assertEqual((run["result"], self.pump.value), ("stopped", 0))
        self.assertAlmostEqual(run["seconds"], 42, delta=1)
        self.assertEqual(self.c.stop()["state"], "IDLE")
        self.assertEqual(len(self.c.runs()), 1, "stopping an idle pump records nothing")

    def test_a_second_request_extends_the_run_and_never_shortens_it(self):
        self.c.start("manual", 300, 100)
        self.assertEqual(self.c.start("schedule", 60, 50)["remaining"], 300)
        self.assertEqual(self.c.start("schedule", 420, 50)["remaining"], 420)
        self.assertEqual(self.pump.value, 50)
        self.c.stop()
        self.assertEqual(len(self.c.runs()), 1)

    def test_no_run_exceeds_the_safety_limit(self):
        status = self.c.start("manual", 99999, 100)
        self.assertEqual(status["remaining"], config.MAX_PUMP_RUN_SECONDS)

    def test_keeps_pumping_when_another_process_lets_go_of_the_pin(self):
        self.c.start("schedule", 300, 50)
        self.pump.value = 0
        self.wait(lambda: self.pump.value == 50)

    def test_after_a_power_cut_nothing_runs_and_the_run_is_marked(self):
        self.c.start("schedule", 300, 50)
        other = self.make()  # the service starts again and reads the same file
        other.reset()
        self.assertEqual(self.pump.value, 0)
        self.assertEqual(other.runs()[-1]["result"], "interrupted")
        again = self.make()
        self.assertEqual(len(again.runs()), 1)

    def test_a_pump_that_draws_nothing_shows_in_the_record(self):
        self.ma = 0.4
        self.c.start("schedule", 300, 50)
        self.offset = 10
        self.wait(lambda: self.c._run["_ma"])
        self.c.stop()
        run = self.c.runs()[-1]
        self.assertEqual((run["ma"], run["cv"]), (0, None))

    def test_a_damaged_record_is_replaced(self):
        for text in ("{", "[]", '{"runs": 3}'):
            with open(self.path, "w") as fh:
                fh.write(text)
            self.assertEqual(self.make().runs(), [])

    # --- a pump that won't stop ---
    def stuck(self, direct_works=False):
        """A controller whose pump can't be switched off the normal way."""
        self.direct = mock.Mock(side_effect=None if direct_works else OSError("no pigpiod"))
        self.restarted = mock.Mock()
        self.c = PumpController(
            self.pump,
            lambda: self.cm,
            current=lambda: self.ma,
            path=self.path,
            clock=lambda: time.time() + self.offset,
            tick=0.02,
            last_resorts=(self.direct, self.restarted),
        )
        self.c.start("schedule", 300, 50)
        broken = mock.patch.object(self.pump, "off", side_effect=OSError("connection lost"))
        broken.start()
        return broken

    def test_a_run_is_not_over_until_the_pump_is_off(self):
        broken = self.stuck()
        self.offset = 301
        self.wait(lambda: self.c.status()["state"] == "STUCK")
        self.assertEqual(self.c.runs(), [], "not recorded as done while it runs")
        broken.stop()
        self.wait(lambda: self.c.status()["state"] == "IDLE")
        self.assertEqual((self.pump.value, self.c.runs()[-1]["result"]), (0, "done"))
        self.restarted.assert_not_called()

    def test_uses_a_new_connection_when_ours_is_broken(self):
        self.addCleanup(self.stuck(direct_works=True).stop)
        self.offset = 301
        self.wait(lambda: self.c.status()["state"] == "IDLE")
        self.direct.assert_called_once()

    def test_restarts_the_service_when_nothing_else_works(self):
        self.addCleanup(self.stuck().stop)
        self.offset = 301
        self.wait(lambda: self.c.status()["state"] == "STUCK")
        self.restarted.assert_not_called()
        self.offset = 340
        self.wait(lambda: self.restarted.called)

    def test_a_stop_that_fails_is_kept_up_too(self):
        broken = self.stuck()
        self.assertEqual(self.c.stop()["state"], "STUCK")
        broken.stop()
        self.wait(lambda: self.c.status()["state"] == "IDLE")
        self.assertEqual((self.pump.value, self.c.runs()[-1]["result"]), (0, "stopped"))

    def test_also_when_no_run_was_known(self):
        broken = self.stuck()
        self.c._run = None
        self.assertEqual(self.c.stop()["state"], "STUCK")
        broken.stop()
        self.wait(lambda: self.c.status()["state"] == "IDLE")


class PumpRoutesTestCase(unittest.TestCase):
    def setUp(self):
        self.client = create_app("default").test_client()
        self.controller = mock.MagicMock()
        p = mock.patch.object(routes, "controller", self.controller)
        p.start()
        self.addCleanup(p.stop)

    def post(self, path, body=None):
        return self.client.post(f"/pump/{path}", json=body or {})

    def test_requests(self):
        cap = config.MAX_PUMP_RUN_SECONDS
        for path, body, call in (
            ("run", {"seconds": 120}, ("manual", 120, 100)),
            ("run", {"seconds": 9, "speed": 50, "source": "schedule"}, ("schedule", 9, 50)),
            ("run", {"seconds": 9, "source": "nonsense"}, ("manual", 9, 100)),
            ("on", {}, ("manual", cap, 100)),
            ("speed", {"value": 30}, ("manual", cap, 30)),
        ):
            self.assertEqual(self.post(path, body).status_code, 200)
            self.controller.start.assert_called_with(*call, force=False)
        self.post("run", {"seconds": 9, "force": True})
        self.assertTrue(self.controller.start.call_args.kwargs["force"])
        self.post("speed", {"value": 0})
        self.post("off")
        self.assertEqual(self.controller.stop.call_count, 2)

    def test_refusals(self):
        for body in (
            {"seconds": 0},
            {"seconds": 99999},
            {"seconds": "x"},
            {"seconds": 5, "speed": 0},
        ):
            self.assertEqual(self.post("run", body).status_code, 400, body)
        self.controller.start.assert_not_called()
        self.controller.start.side_effect = TankEmpty("The tank is empty.")
        for path in ("run", "on"):
            r = self.post(path, {"seconds": 5})
            self.assertEqual((r.status_code, r.get_json()["reason"]), (409, "tank_empty"))


if __name__ == "__main__":
    unittest.main()
