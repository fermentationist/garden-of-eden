import os
import sys
import unittest
from unittest.mock import patch

# Add the root directory to the Python path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.sensors.light.light import Light, ramp_to


class TestLight(unittest.TestCase):
    @patch("app.sensors.light.light.PWMLED")
    @patch("app.sensors.light.light.PiGPIOFactory")
    @patch("app.sensors.light.light.pigpio.pi")
    def setUp(self, MockPi, MockFactory, MockPWMLED):
        self.mock_led = MockPWMLED.return_value
        self.mock_led.value = 0
        self.mock_pi = MockPi.return_value
        self.light = Light(18)

    def test_turn_on_from_0(self):
        self.mock_led.value = 0
        self.light.on()
        self.assertEqual(self.mock_led.value, 1)
        self.assertLogs("Turning light on")

    def test_turn_on_from_nonzero(self):
        self.mock_led.value = 0.5
        self.light.on()
        self.assertEqual(self.mock_led.value, 0.5)
        self.assertLogs("Light already on, skipping")

    def test_off(self):
        self.mock_led.value = 1
        self.light.off()
        self.assertEqual(self.mock_led.value, 0)
        self.assertLogs("Turning light off")

    def test_set_brightness_valid(self):
        valid_brightness = 70
        self.light.set_brightness(valid_brightness)
        self.assertEqual(self.mock_led.value * 100, valid_brightness)

    def test_set_brightness_invalid(self):
        with self.assertRaises(ValueError):
            self.light.set_brightness(110)

    def test_set_frequency(self):
        freq = 10000  # 10kHz
        self.light.set_frequency(freq)
        self.mock_pi.set_PWM_frequency.assert_called_with(18, freq)

    def test_close(self):
        self.light.close()
        self.mock_led.close.assert_called_once()


class FadeTestCase(unittest.TestCase):
    class FakeLight:
        def __init__(self, level):
            self.level, self.history = level, []

        def get_brightness(self):
            return self.level

        def set_brightness(self, value):
            self.level = value
            self.history.append(value)

    @patch("app.sensors.light.light.time.sleep")
    def test_fade_reaches_target_without_overrunning(self, sleep):
        light = self.FakeLight(80)
        ramp_to(light, 0, 15)
        self.assertEqual(light.level, 0)
        self.assertEqual(light.history, sorted(light.history, reverse=True))
        self.assertLess(sum(c.args[0] for c in sleep.call_args_list), 15 * 60)

    def test_turning_the_light_off_during_a_fade_sticks(self):
        light = self.FakeLight(0)
        calls = []

        def sleep(_):
            calls.append(1)
            if len(calls) == 10:
                light.level = 0  # someone turns it off by hand

        with patch("app.sensors.light.light.time.sleep", side_effect=sleep):
            ramp_to(light, 70, 15)
        self.assertEqual(light.level, 0)
        self.assertEqual(len(calls), 10)


if __name__ == "__main__":
    unittest.main()
