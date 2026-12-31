import logging

from flask import Blueprint, jsonify, request

import config
from app.lib.hardware import get_pin_factory
from app.lib.lib import check_sensor_guard, parse_level
from gpio_cli import current_level

from .controller import MAX_OVERRIDE_MINUTES, LightController
from .light import Light as LightControl

logger = logging.getLogger(__name__)

light_blueprint = Blueprint("light", __name__)

try:
    light_control = LightControl(
        pin=config.LIGHT_PIN,
        frequency=config.LIGHT_FREQUENCY,
        pin_factory=get_pin_factory(),
        # Keep the light as it is: starting this process must not switch it off.
        initial_value=current_level(config.LIGHT_PIN),
    )
except Exception as exc:
    logger.error("Failed to initialize Light: %s", exc)
    light_control = None

check_sensor = check_sensor_guard(sensor=light_control, sensor_name="Light")


# Decides what the light does (see controller.py). Running only in garden-api, which
# calls controller.start(); elsewhere this module just gives access to the pin.
controller = LightController(light_control) if light_control else None


@light_blueprint.route("/on", methods=["POST"])
@check_sensor
def turn_on():
    controller.turn_on()
    return jsonify(message="Light turned on!"), 200


@light_blueprint.route("/off", methods=["POST"])
@check_sensor
def turn_off():
    controller.set_level(0)
    return jsonify(message="Light turned off!"), 200


@light_blueprint.route("/brightness", methods=["POST"])
@check_sensor
def set_brightness():
    data = request.get_json(silent=True) or {}
    brightness_value = parse_level(data, default=config.DEFAULT_BRIGHTNESS)
    controller.set_level(brightness_value)
    return jsonify(message=f"Light adjusted to {brightness_value}%"), 200


@light_blueprint.route("/brightness", methods=["GET"])
@check_sensor
def get_brightness():
    brightness_value = light_control.get_brightness()
    return jsonify(value=brightness_value), 200


@light_blueprint.route("/control", methods=["GET"])
@check_sensor
def get_control():
    return jsonify(controller.sync())


@light_blueprint.route("/control", methods=["POST"])
@check_sensor
def control():
    """One of:
    {"action": "override", "on": bool, "minutes": n}   without minutes: until the next change
    {"action": "pause", "on": bool, "level": n}        level is optional
    {"action": "resume"}, {"action": "toggle"}, {"action": "sync"}
    """
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    action = data.get("action")
    if action in ("override", "pause") and not isinstance(data.get("on"), bool):
        return jsonify(error="on must be true or false"), 400
    if action == "override":
        minutes = data.get("minutes")
        valid = type(minutes) is int and 1 <= minutes <= MAX_OVERRIDE_MINUTES
        if minutes is not None and not valid:
            return jsonify(error=f"minutes must be 1 to {MAX_OVERRIDE_MINUTES}"), 400
        return jsonify(controller.override(data["on"], minutes))
    if action == "pause":
        level = data.get("level")
        if level is not None and not (type(level) is int and 1 <= level <= 100):
            return jsonify(error="level must be 1 to 100"), 400
        return jsonify(controller.pause(data["on"], level))
    if action in ("resume", "toggle", "sync"):
        return jsonify(getattr(controller, action)())
    return jsonify(error="unknown action"), 400
