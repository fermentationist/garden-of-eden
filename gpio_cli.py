"""Helpers for the light/pump command-line scripts that cron runs.

They set a pin and exit, relying on pigpiod to keep driving it. Kept out of the
``app`` package on purpose: importing that initializes every sensor.
"""

import logging
import os
import sys

import pigpio

import config


def current_level(pin):
    """The PWM level pigpiod is driving on ``pin`` (0..1); 0 if it isn't PWM."""
    if config.PIGPIO_HOST:
        client = pigpio.pi(config.PIGPIO_HOST, config.PIGPIO_PORT)
    else:
        client = pigpio.pi()
    try:
        return max(0.0, min(1.0, client.get_PWM_dutycycle(pin) / client.get_PWM_range(pin)))
    except Exception:  # not PWM (pigpio.error), or no usable pigpiod
        return 0.0
    finally:
        client.stop()


def exit_keeping_pins(status=0):
    """Exit without running gpiozero's cleanup.

    On a normal exit gpiozero releases its pins (sets them low, then to input),
    which would switch the light or pump off as soon as the command finishes.
    pigpio commands are synchronous, so everything has already been applied.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
