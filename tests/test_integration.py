"""Smoke-test every GET surface through the app: nothing should throw a 500.

Sensor endpoints may legitimately return 503 (hardware unavailable) under stub
hardware — that's the guard working, not a crash. We assert no endpoint returns
an unhandled 500 and that the web UI + system endpoints work.
"""

import unittest
from unittest.mock import MagicMock, patch

from app import create_app
from app.sensors.light import routes as light_routes
from app.sensors.schedule import schedule as sched


class SurfaceSmokeTestCase(unittest.TestCase):
    def setUp(self):
        self.client = create_app("default").test_client()

    def test_no_get_route_returns_500(self):
        for rule in self.client.application.url_map.iter_rules():
            if "GET" not in rule.methods:
                continue
            if "<" in rule.rule:  # skip parameterized routes
                continue
            resp = self.client.get(rule.rule)
            self.assertNotEqual(
                resp.status_code,
                500,
                f"{rule.rule} returned an unhandled 500",
            )

    def test_web_ui_and_system_ok(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/system").status_code, 200)
        self.assertEqual(self.client.get("/grow").status_code, 200)
        self.assertEqual(self.client.get("/schedule").status_code, 200)

    def test_bad_json_body_is_400_not_500(self):
        # Malformed/non-numeric input must be a clean 4xx, never a 500.
        r = self.client.post("/light/brightness", json={"value": "loud"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/pump/speed", json={"value": 999})
        self.assertEqual(r.status_code, 400)

    def test_saving_a_schedule_sets_the_light_now(self):
        controller = MagicMock()
        with (
            patch.object(light_routes, "controller", controller),
            patch.object(sched, "save_schedule"),
            patch.object(sched, "_read_crontab", return_value=[]),
            patch.object(sched, "_write_crontab"),
        ):
            self.assertEqual(self.client.post("/schedule", json={}).status_code, 200)
            controller.sync.assert_called_once_with()
            controller.sync.side_effect = RuntimeError("no pigpiod")
            self.assertEqual(self.client.post("/schedule", json={}).status_code, 200)

    def test_light_control_requests(self):
        controller = MagicMock()
        for name in ("override", "pause", "resume", "toggle", "sync"):
            getattr(controller, name).return_value = {"state": name}
        with (
            patch.object(light_routes, "controller", controller),
            patch.object(light_routes, "light_control", MagicMock()),
        ):
            post = lambda body: self.client.post("/light/control", json=body)  # noqa: E731
            body = {"action": "override", "on": False, "minutes": 15}
            self.assertEqual(post(body).get_json(), {"state": "override"})
            controller.override.assert_called_with(False, 15)
            post({"action": "override", "on": True})
            controller.override.assert_called_with(True, None)
            post({"action": "pause", "on": True, "level": 40})
            controller.pause.assert_called_with(True, 40)
            self.assertEqual(post({"action": "resume"}).get_json(), {"state": "resume"})
            for bad in (
                {},
                [],
                {"action": "start"},
                {"action": "override"},
                {"action": "override", "on": "no"},
                {"action": "override", "on": True, "minutes": 0},
                {"action": "override", "on": True, "minutes": True},
                {"action": "override", "on": True, "minutes": 1.5},
                {"action": "pause", "on": True, "level": 0},
            ):
                self.assertEqual(post(bad).status_code, 400, bad)


if __name__ == "__main__":
    unittest.main()
