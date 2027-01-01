import logging

from flask import Blueprint, jsonify, request

import config
from app.lib import water
from app.lib.hardware import get_pin_factory
from app.lib.lib import check_sensor_guard
from gpio_cli import current_level

from .distance import Distance as DistanceControl
from .distance import MeasurementError

logger = logging.getLogger(__name__)

distance_blueprint = Blueprint("distance", __name__)

try:
    distance_control = DistanceControl(pin_factory=get_pin_factory())
except Exception as exc:
    logger.error("Failed to initialize Distance: %s", exc)
    distance_control = None

check_sensor = check_sensor_guard(sensor=distance_control, sensor_name="Distance")


@distance_blueprint.route("", methods=["GET"])
@distance_blueprint.route("/measure", methods=["GET"])
@check_sensor
def get_distance():
    distance_value = distance_control.measure_once()
    calibration = water.load_calibration()
    return (
        jsonify(
            distance=distance_value,
            gallons=water.tank_gallons(distance_value, calibration),
            capacity=water.tank_capacity(calibration),
            calibrated=calibration is not None,
        ),
        200,
    )


def _calibration():
    calibration = water.load_calibration()
    return {
        "calibrated": calibration is not None,
        "points": calibration["points"] if calibration else [],
        "low_gallons": calibration["low_gallons"] if calibration else None,
        "low_cm": water.low_water_cm(calibration),
        "capacity": water.tank_capacity(calibration),
        "reserve": water.reserve_gallons(calibration),  # below this the pump isn't started
        "curve": water.curve(calibration),  # what the level is worked out from
        "at": calibration["at"] if calibration else None,
    }


@distance_blueprint.route("/calibration", methods=["GET"])
def get_calibration():
    return jsonify(_calibration())


@distance_blueprint.route("/calibration", methods=["POST"])
def set_calibration():
    """{"points": [{"cm": n, "gallons": n}, ...], "low_gallons": n,
    "capacity": n}, or {"reset": true}. Capacity is what a full tank holds; it defaults to
    the most water measured."""
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    if data.get("reset") is True:
        water.clear_calibration()
        return jsonify(_calibration())
    try:
        water.save_calibration(data.get("points"), data.get("low_gallons"), data.get("capacity"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    logger.info("Water level calibrated")
    return jsonify(_calibration())


@distance_blueprint.route("/steady", methods=["GET"])
@check_sensor
def get_steady():
    """A careful reading for calibration; takes about 6 seconds."""
    if current_level(config.PUMP_PIN) > 0:
        return jsonify(error="The pump is running. Wait until it's done."), 409
    try:
        cm, spread = distance_control.measure_steady()
    except MeasurementError as exc:
        return jsonify(error=str(exc)), 503
    return jsonify(distance=cm, spread=spread)
