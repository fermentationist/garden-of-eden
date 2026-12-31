import json
import os
import unittest
from unittest.mock import MagicMock, patch

import config
from app import create_app
from app.lib import water
from app.lib.water import gallons_remaining, is_water_low
from app.sensors.distance import routes
from app.sensors.distance.distance import Distance, MeasurementError


class WaterLowTestCase(unittest.TestCase):
    def test_low_when_distance_exceeds_threshold(self):
        # 15cm gap to the surface, alert above 11cm -> low.
        self.assertTrue(is_water_low(15.0, 11.0))

    def test_not_low_when_distance_within_threshold(self):
        self.assertFalse(is_water_low(8.0, 11.0))

    def test_equal_is_not_low(self):
        self.assertFalse(is_water_low(11.0, 11.0))

    def test_disabled_threshold_never_low(self):
        self.assertFalse(is_water_low(99.0, 0))
        self.assertFalse(is_water_low(99.0, None))

    def test_failed_reading_not_low(self):
        self.assertFalse(is_water_low(None, 11.0))


class GallonsRemainingTestCase(unittest.TestCase):
    def test_linear_map(self):
        # full=5cm -> capacity, empty=20cm -> 0, midpoint -> half.
        self.assertEqual(gallons_remaining(5, 5, 20, 5), 5.0)
        self.assertEqual(gallons_remaining(20, 5, 20, 5), 0.0)
        self.assertEqual(gallons_remaining(12.5, 5, 20, 5), 2.5)

    def test_clamps_out_of_range(self):
        self.assertEqual(gallons_remaining(2, 5, 20, 5), 5.0)  # over-full
        self.assertEqual(gallons_remaining(99, 5, 20, 5), 0.0)  # past empty

    def test_guards(self):
        self.assertIsNone(gallons_remaining(None, 5, 20, 5))  # bad reading
        self.assertIsNone(gallons_remaining(10, 5, 20, 0))  # no capacity
        self.assertIsNone(gallons_remaining(10, 20, 20, 5))  # zero span


# A tank that is wider at the top: each gallon raises the water less.
POINTS = [
    {"cm": 20.0, "gallons": 0},
    {"cm": 15.0, "gallons": 1},
    {"cm": 11.0, "gallons": 2},
    {"cm": 5.0, "gallons": 4.5},
]


class CalibrationTestCase(unittest.TestCase):
    def setUp(self):
        water.clear_calibration()
        self.addCleanup(water.clear_calibration)
        self.client = create_app("default").test_client()

    def test_interpolates_between_the_measured_points(self):
        water.save_calibration(POINTS[::-1], 1.5)  # any order
        c = water.load_calibration()
        for cm, gallons in ((20, 0), (17.5, 0.5), (15, 1), (13, 1.5), (5, 4.5), (3, 4.5), (25, 0)):
            self.assertEqual(water.tank_gallons(cm, c), gallons, cm)
        self.assertEqual(water.tank_capacity(c), 4.5)
        self.assertEqual(water.low_water_cm(c), 13.0)
        self.assertIsNone(water.tank_gallons(None, c))

    def test_a_calibration_that_did_not_start_empty_is_extended_down(self):
        water.save_calibration([{"cm": 15, "gallons": 1}, {"cm": 10, "gallons": 2}], 0)
        c = water.load_calibration()
        self.assertEqual(water.tank_gallons(17.5, c), 0.5)
        self.assertEqual(water.tank_gallons(30, c), 0)
        self.assertIsNone(water.low_water_cm(c), "0 turns the alert off")

    def test_refuses_what_cannot_be_right(self):
        p = lambda cm, gallons: {"cm": cm, "gallons": gallons}  # noqa: E731
        for points, reason in (
            ([], "1 to 30"),
            ([p(10, 0), p(10.1, 1)], "smaller as water is added"),  # the sensor didn't notice
            ([p(10, 0), p(12, 1)], "smaller as water is added"),
            ([p(10, 1), p(8, 1)], "same amount"),
            ([p("x", 0), p(8, 1)], "number"),
            ([p(True, 0), p(8, 1)], "number"),
            ([p(float("nan"), 0), p(8, 1)], "must be"),
            ("no", "1 to 30"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                water.save_calibration(points, 0)
        with self.assertRaises(ValueError):
            water.save_calibration(POINTS, 9)
        self.assertIsNone(water.load_calibration())

    def test_one_known_level_shifts_the_typical_tank(self):
        # A typical tank would call 10 cm 3.3 gallons; the dipstick says 4.
        water.save_calibration([{"cm": 10, "gallons": 4}], 1, 5)
        c = water.load_calibration()
        for cm, gallons in ((10, 4), (13, 3), (7, 5), (4, 5), (22, 0), (30, 0)):
            self.assertEqual(water.tank_gallons(cm, c), gallons, cm)
        self.assertEqual(water.low_water_cm(c), 19)

    def test_full_can_be_more_than_was_measured(self):
        points = [{"cm": 16, "gallons": 1}, {"cm": 10, "gallons": 3}]
        water.save_calibration(points, 1, 5)
        c = water.load_calibration()
        self.assertEqual((water.tank_capacity(c), water.tank_gallons(7, c)), (5, 4))
        self.assertEqual(water.tank_gallons(1, c), 5)
        with self.assertRaisesRegex(ValueError, "a full tank must be 3"):
            water.save_calibration(points, 1, 2)
        water.save_calibration(points, 1)
        self.assertEqual(water.tank_capacity(water.load_calibration()), 3)

    def test_a_damaged_file_falls_back_to_the_settings(self):
        for text in ("{", '{"points": 3}', "[]", json.dumps({"points": [], "low_gallons": 1})):
            with open(config.WATER_CALIBRATION_FILE, "w") as fh:
                fh.write(text)
            self.assertIsNone(water.load_calibration(), text)
        self.assertEqual(water.tank_gallons(12.5), 2.5)
        self.assertEqual(water.low_water_cm(), config.WATER_LOW_CM)

    def test_api(self):
        body = {"points": POINTS, "low_gallons": 1}
        self.assertFalse(self.client.get("/distance/calibration").get_json()["calibrated"])
        saved = self.client.post("/distance/calibration", json=body).get_json()
        self.assertEqual((saved["calibrated"], saved["low_cm"], saved["capacity"]), (True, 15, 4.5))
        self.assertEqual(self.client.get("/system").get_json()["water_low_cm"], 15)
        sensor = MagicMock()
        sensor.measure_once.return_value = 11.0
        with patch.object(routes, "distance_control", sensor):
            reading = self.client.get("/distance").get_json()
        self.assertEqual(
            reading, {"distance": 11.0, "gallons": 2.0, "capacity": 4.5, "calibrated": True}
        )
        for bad in ({}, {"points": POINTS}, {"points": [], "low_gallons": 0}):
            self.assertEqual(self.client.post("/distance/calibration", json=bad).status_code, 400)
        reset = self.client.post("/distance/calibration", json={"reset": True}).get_json()
        self.assertFalse(reset["calibrated"])
        self.assertFalse(os.path.exists(config.WATER_CALIBRATION_FILE))

    def test_steady_reading(self):
        sensor = MagicMock()
        sensor.measure_steady.return_value = (10.5, 0.1)
        with patch.object(routes, "distance_control", sensor):
            with patch.object(routes, "current_level", return_value=0):
                r = self.client.get("/distance/steady")
                self.assertEqual(r.get_json(), {"distance": 10.5, "spread": 0.1})
                sensor.measure_steady.side_effect = MeasurementError("too few")
                self.assertEqual(self.client.get("/distance/steady").status_code, 503)
            with patch.object(routes, "current_level", return_value=0.5):
                self.assertEqual(self.client.get("/distance/steady").status_code, 409)

    def test_steady_reading_ignores_spikes_and_reports_moving_water(self):
        d = Distance.__new__(Distance)
        with patch.object(Distance, "measure_once") as once:
            once.side_effect = [10.0, 10.1, 99.0, 10.0, 10.1, 2.0, 10.0, 10.1, 10.0, 10.1]
            self.assertEqual(d.measure_steady(10, 0), (10.05, 0.1))
            once.side_effect = [8.0, 9.0, 10.0, 11.0, 12.0, 8.5, 9.5, 10.5, 11.5, 12.5]
            self.assertGreater(d.measure_steady(10, 0)[1], 1)
            once.side_effect = [10.0, 10.0] + [MeasurementError("x")] * 8
            with self.assertRaises(MeasurementError):
                d.measure_steady(10, 0)


if __name__ == "__main__":
    unittest.main()
