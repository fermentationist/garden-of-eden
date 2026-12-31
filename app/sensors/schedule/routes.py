import logging

from flask import Blueprint, jsonify, request

from app.lib import state as state_lib
from app.sensors.light import routes as light_routes

from . import schedule as sched

logger = logging.getLogger(__name__)

schedule_blueprint = Blueprint("schedule", __name__)


def _set_light_now(before, applied):
    """Bring the light in line with a schedule that was just changed."""
    level = sched.light_level_after_change(before, applied)
    if level is None or light_routes.light_control is None:
        return
    try:
        light_routes.light_control.set_brightness(level)
        state_lib.save_state(light_on=level > 0)
        logger.info("Schedule changed: light set to %s%%", level)
    except Exception as exc:  # the schedule itself was saved; don't report failure
        logger.error("Schedule saved, but the light could not be set: %s", exc)


@schedule_blueprint.route("", methods=["GET"])
def get_schedule():
    return jsonify(sched.load_schedule())


@schedule_blueprint.route("", methods=["POST"])
def set_schedule():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="expected a JSON schedule object"), 400
    before = sched.load_schedule()
    try:
        applied = sched.apply_schedule(data)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except FileNotFoundError:
        # crontab binary missing (e.g. off-Pi) — schedule is still saved.
        return jsonify(error="crontab not available on this host"), 503
    _set_light_now(before, applied)
    return jsonify(applied)
