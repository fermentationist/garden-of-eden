import unittest
from unittest.mock import patch

from app import create_app


class CameraRouteTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app("default")
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    @patch("app.sensors.camera.routes.camera.capture_upper")
    def test_capture_failure_returns_503(self, mock_capture):
        mock_capture.side_effect = FileNotFoundError("fswebcam missing")
        resp = self.client.get("/camera/upper")
        self.assertEqual(resp.status_code, 503)

    @patch("app.sensors.camera.routes.send_file")
    @patch("app.sensors.camera.routes.camera.capture_lower")
    def test_capture_success_serves_file(self, mock_capture, mock_send_file):
        mock_send_file.return_value = "IMG"
        resp = self.client.get("/camera/lower")
        mock_capture.assert_called_once()
        self.assertEqual(resp.status_code, 200)


class CameraCaptureTestCase(unittest.TestCase):
    """fswebcam command line and the fixed-exposure controls (no hardware)."""

    def _capture(self, **cfg):
        from app.sensors.camera import camera

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)

            class R:
                returncode = 0
                stderr = ""

            return R()

        defaults = dict(
            CAMERA_EXPOSURE="",
            CAMERA_GAIN="",
            CAMERA_WB_TEMP="",
            CAMERA_PALETTE="",
            CAMERA_SKIP_FRAMES=30,
        )
        defaults.update(cfg)
        with (
            patch.multiple("config", **defaults),
            patch("app.sensors.camera.camera.subprocess.run", side_effect=fake_run),
        ):
            camera.capture("/dev/video0", "/tmp/x.jpg", resolution="640x480")
        return calls

    def test_default_skips_30_frames_and_leaves_camera_on_auto(self):
        calls = self._capture()
        self.assertEqual(len(calls), 1, "no v4l2-ctl calls when no fixed settings")
        cmd = calls[0]
        self.assertEqual(cmd[0], "fswebcam")
        self.assertEqual(cmd[cmd.index("-S") + 1], "30")
        self.assertNotIn("-p", cmd)
        self.assertEqual(cmd[-1], "/tmp/x.jpg")

    def test_fixed_exposure_disables_auto_modes_first(self):
        calls = self._capture(CAMERA_EXPOSURE="45", CAMERA_GAIN="0", CAMERA_WB_TEMP="4600")
        self.assertEqual(
            calls[0],
            ["v4l2-ctl", "-d", "/dev/video0", "-c", "auto_exposure=1,white_balance_automatic=0"],
        )
        self.assertEqual(
            calls[1],
            [
                "v4l2-ctl",
                "-d",
                "/dev/video0",
                "-c",
                "exposure_time_absolute=45,gain=0,white_balance_temperature=4600",
            ],
        )
        self.assertEqual(calls[2][0], "fswebcam")

    def test_palette_and_skip_frames_are_configurable(self):
        cmd = self._capture(CAMERA_PALETTE="MJPEG", CAMERA_SKIP_FRAMES=10)[-1]
        self.assertEqual(cmd[cmd.index("-p") + 1], "MJPEG")
        self.assertEqual(cmd[cmd.index("-S") + 1], "10")

    def test_bad_setting_is_logged_not_fatal(self):
        calls = self._capture(CAMERA_EXPOSURE="fast")
        self.assertEqual([c[0] for c in calls], ["fswebcam"], "capture still happens")


if __name__ == "__main__":
    unittest.main()
