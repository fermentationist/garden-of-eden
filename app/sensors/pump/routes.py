import logging

from flask import Blueprint, jsonify, request

import config
from app.lib.hardware import get_pin_factory
from app.lib.lib import check_sensor_guard, parse_level
from app.sensors.distance import routes as distance_routes
from gpio_cli import current_level

from .controller import PumpController, TankEmpty
from .pump import Pump as PumpControl
from .pump_power import fetch_ina219_data

logger = logging.getLogger(__name__)

pump_blueprint = Blueprint("pump", __name__)

try:
    pump_control = PumpControl(
        pin=config.PUMP_PIN,
        frequency=config.PUMP_FREQUENCY,
        pin_factory=get_pin_factory(),
        # Importing this module must not stop a watering in progress.
        initial_value=current_level(config.PUMP_PIN),
    )
except Exception as exc:
    logger.error("Failed to initialize Pump: %s", exc)
    pump_control = None


def _read_cm():
    return distance_routes.distance_control.measure_once()


# Runs the pump (see controller.py). Only garden-api uses it; elsewhere this module
# just gives access to the pin.
controller = PumpController(pump_control, _read_cm) if pump_control else None

check_sensor = check_sensor_guard(sensor=pump_control, sensor_name="Pump")


def _start(source, seconds, speed, force):
    """(error response or None). Anything but ``true`` for force means no."""
    try:
        controller.start(source, seconds, speed, force=force is True)
        return None
    except TankEmpty as exc:
        return jsonify(error=str(exc), reason="tank_empty"), 409


@pump_blueprint.route("/on", methods=["POST"])
@check_sensor
def turn_on():
    data = request.get_json(silent=True) or {}
    # Never longer than the cap, even if nobody calls /off.
    return _start("manual", config.MAX_PUMP_RUN_SECONDS, 100, data.get("force")) or (
        jsonify(message="Pump turned on!"),
        200,
    )


@pump_blueprint.route("/off", methods=["POST"])
@check_sensor
def turn_off():
    controller.stop()
    return jsonify(message="Pump turned off!"), 200


@pump_blueprint.route("/speed", methods=["POST"])
@check_sensor
def adjust_speed():
    data = request.get_json(silent=True) or {}
    speed_value = parse_level(data, default=config.DEFAULT_PUMP_SPEED)
    if speed_value > 0:
        error = _start("manual", config.MAX_PUMP_RUN_SECONDS, speed_value, data.get("force"))
        if error:
            return error
    else:
        controller.stop()
    return jsonify(message=f"Pump adjusted to {speed_value}% speed!"), 200


@pump_blueprint.route("/speed", methods=["GET"])
@check_sensor
def get_speed():
    current_speed = pump_control.get_speed()
    return jsonify(value=current_speed), 200


@pump_blueprint.route("/run", methods=["POST"])
@check_sensor
def run_for():
    """Water for a number of seconds: {"seconds", "speed", "source", "force"}. Returns at
    once; 409 with reason "tank_empty" if there's nothing to pump."""
    data = request.get_json(silent=True) or {}
    try:
        seconds = int(data.get("seconds", config.MAX_PUMP_RUN_SECONDS))
        speed = int(data.get("speed", 100))
    except (TypeError, ValueError):
        return jsonify(message="seconds and speed must be integers"), 400
    if not (1 <= seconds <= config.MAX_PUMP_RUN_SECONDS):
        return (
            jsonify(message=f"seconds must be between 1 and {config.MAX_PUMP_RUN_SECONDS}"),
            400,
        )
    if not 1 <= speed <= 100:
        return jsonify(message="speed must be between 1 and 100"), 400
    source = data.get("source")
    source = source if source in ("schedule", "button", "command") else "manual"
    return _start(source, seconds, speed, data.get("force")) or (
        jsonify(message=f"Pump running for {seconds}s"),
        200,
    )


@pump_blueprint.route("/control", methods=["GET"])
@check_sensor
def get_control():
    return jsonify(controller.status())


@pump_blueprint.route("/runs", methods=["GET"])
@check_sensor
def get_runs():
    """The latest 200 waterings, oldest first, including skipped ones."""
    return jsonify(controller.runs())


@pump_blueprint.route("/stats", methods=["GET"])
@check_sensor
def get_pump_data():
    data = fetch_ina219_data()
    return jsonify(data)
