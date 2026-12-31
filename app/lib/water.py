"""Water-level helpers shared by the MQTT service and REST API.

The distance sensor reports the gap (cm) from the sensor down to the water
surface, so a *larger* distance means a *lower* tank.

A calibration (made from the app) is a list of measured points, {"cm", "gallons"},
from pouring in known amounts. Between points the level is interpolated, so the
tank's walls don't need to be straight. Without one, config's two distances and
capacity are used.
"""

import json
import logging
import os
import time

import config
from app.lib.persist import write_json_atomic

logger = logging.getLogger(__name__)

MIN_STEP_CM = 0.3  # between neighbouring points; less is within the sensor's noise
MAX_GALLONS = 20


def is_water_low(distance_cm, threshold_cm):
    """Return True if the tank is low.

    ``threshold_cm`` of ``None``/0 means alerting is disabled -> never low.
    A ``distance_cm`` of ``None`` (failed reading) is treated as "not low" so a
    sensor glitch doesn't raise a false alarm.
    """
    if not threshold_cm:
        return False
    if distance_cm is None:
        return False
    return distance_cm > threshold_cm


def gallons_remaining(distance_cm, full_cm, empty_cm, capacity_gal):
    """Estimate gallons left from the sensor distance via a linear full->empty map.

    ``full_cm`` is the distance when the tank is full (small), ``empty_cm`` when
    empty (large). Returns None on a bad reading or invalid calibration; clamps
    to the 0..capacity range otherwise.
    """
    if distance_cm is None or not capacity_gal:
        return None
    span = empty_cm - full_cm
    if span <= 0:
        return None
    fraction = (empty_cm - distance_cm) / span
    fraction = max(0.0, min(1.0, fraction))
    return round(fraction * capacity_gal, 1)


def load_calibration():
    """The saved calibration, or None."""
    try:
        with open(config.WATER_CALIBRATION_FILE) as fh:
            saved = json.load(fh)
        points, low = check_calibration(saved["points"], saved["low_gallons"])
        return {"points": points, "low_gallons": low, "at": saved.get("at")}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.error("Ignoring the water calibration: %s", exc)
        return None


def check_calibration(points, low_gallons):
    """Validated points, from least to most water. Raises ValueError with a reason."""

    def number(value, low, high, what):
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{what} must be a number")
        if not low <= value <= high:
            raise ValueError(f"{what} must be {low} to {high}")
        return float(value)

    if not isinstance(points, list) or not 2 <= len(points) <= 30:
        raise ValueError("a calibration needs 2 to 30 points")
    clean = []
    for p in points:
        if not isinstance(p, dict):
            raise ValueError("each point needs cm and gallons")
        clean.append(
            {
                "cm": number(p.get("cm"), 1, 60, "cm"),
                "gallons": number(p.get("gallons"), 0, MAX_GALLONS, "gallons"),
            }
        )
    clean.sort(key=lambda p: p["gallons"])
    for less, more in zip(clean, clean[1:], strict=False):
        if more["gallons"] - less["gallons"] < 0.05:
            raise ValueError("two points have the same amount of water")
        if less["cm"] - more["cm"] < MIN_STEP_CM:
            raise ValueError("the sensor's distance must get smaller as water is added")
    return clean, number(low_gallons, 0, clean[-1]["gallons"], "low_gallons")


def save_calibration(points, low_gallons):
    points, low = check_calibration(points, low_gallons)
    saved = {"points": points, "low_gallons": low, "at": int(time.time())}
    write_json_atomic(config.WATER_CALIBRATION_FILE, saved)
    return saved


def clear_calibration():
    try:
        os.remove(config.WATER_CALIBRATION_FILE)
    except FileNotFoundError:
        pass


def _interpolate(points, value, from_key, to_key):
    """Along the segment around ``value``, or the nearest end's segment beyond it."""
    ordered = sorted(points, key=lambda p: p[from_key])
    for a, b in zip(ordered, ordered[1:], strict=False):  # noqa: B007
        if value <= b[from_key]:
            break
    return a[to_key] + (value - a[from_key]) * (b[to_key] - a[to_key]) / (b[from_key] - a[from_key])


def tank_gallons(distance_cm, calibration=None):
    """Gallons at this distance, from the calibration if there is one."""
    if not calibration:
        return gallons_remaining(
            distance_cm, config.WATER_FULL_CM, config.WATER_EMPTY_CM, config.TANK_CAPACITY_GALLONS
        )
    if distance_cm is None:
        return None
    gallons = _interpolate(calibration["points"], distance_cm, "cm", "gallons")
    return round(max(0.0, min(tank_capacity(calibration), gallons)), 1)


def tank_capacity(calibration=None):
    return calibration["points"][-1]["gallons"] if calibration else config.TANK_CAPACITY_GALLONS


def low_water_cm(calibration=None):
    """The distance beyond which the tank counts as low; None when that's off."""
    if not calibration:
        return config.WATER_LOW_CM
    low = calibration["low_gallons"]
    return round(_interpolate(calibration["points"], low, "gallons", "cm"), 2) if low else None
