"""Lights/pump scheduling that survives reboots and PC shutdown by writing the
Pi's crontab (issue #32).

The schedule is persisted as JSON and compiled into crontab lines tagged with a
marker comment so we can rewrite only our own entries. Cron invokes the
``light`` and ``water`` CLI symlinks installed by bin/setup.sh.

Each of ``lights`` and ``pump`` holds a ``days`` map keyed by weekday
(``mon``..``sun``); every weekday carries a list of entries, so you can set as
many light windows and pump runs per day as you like:

    {
      "lights": {"enabled": true, "days": {
        "mon": [{"onTime": "06:00", "offTime": "22:00", "brightness": 70,
                 "fadeInMinutes": 15, "fadeOutMinutes": 15}], ...
      }},
      "pump": {"enabled": true, "days": {
        "mon": [{"time": "08:00", "duration": 5}, {"time": "16:00", "duration": 5}], ...
      }}
    }

Older single-window schedules (``lights.onTime`` / ``pump.runs``) are migrated
to this shape on load, so existing saved schedules and clients keep working.
"""

import datetime
import hashlib
import json
import logging
import os
import subprocess

import config
from app.lib.persist import write_json_atomic

logger = logging.getLogger(__name__)

CRON_MARKER = "# garden-of-eden"
LIGHT_CMD = "/usr/local/bin/light"
WATER_CMD = "/usr/local/bin/water"

# schedule-refresh CLI (absolute path): run nightly so vacation mode auto-expires.
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
REFRESH_CMD = os.path.join(_REPO_ROOT, "bin", "schedule-refresh.sh")

# Reduced light/water applied to every day while Vacation mode is active.
VACATION_PROFILE = {
    "lights": [{"onTime": "10:00", "offTime": "16:00", "brightness": 50}],
    "pump": [{"time": "12:00", "duration": 3}],
}

# Weekday order and the cron day-of-week number each maps to (cron: Sun=0).
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_TO_CRON = {"mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6, "sun": 0}

DEFAULT_SCHEDULE = {
    "lights": {"enabled": False, "days": {d: [] for d in DAYS}},
    "pump": {"enabled": False, "days": {d: [] for d in DAYS}},
    "vacation": {"enabled": False, "until": None},
}


def _empty_days():
    return {d: [] for d in DAYS}


def normalize_schedule(schedule):
    """Coerce any accepted schedule shape into the canonical per-day form.

    Accepts the current ``days`` layout, the legacy single-window layout
    (``lights.onTime``/``offTime``/``brightness`` and ``pump.runs``), or a mix,
    and always returns a dict with full ``mon``..``sun`` day maps.
    """
    schedule = schedule or {}
    lights = dict(schedule.get("lights") or {})
    pump = dict(schedule.get("pump") or {})

    # --- lights ---
    light_days = _empty_days()
    if isinstance(lights.get("days"), dict):
        for day, entries in lights["days"].items():
            if day in light_days and isinstance(entries, list):
                light_days[day] = [dict(e) for e in entries]
    elif lights.get("onTime") or lights.get("offTime"):
        # Legacy: one window applied to every day.
        window = {
            "onTime": lights.get("onTime", "08:00"),
            "offTime": lights.get("offTime", "22:00"),
            "brightness": int(lights.get("brightness", 70)),
        }
        light_days = {d: [dict(window)] for d in DAYS}

    # --- pump ---
    pump_days = _empty_days()
    if isinstance(pump.get("days"), dict):
        for day, entries in pump["days"].items():
            if day in pump_days and isinstance(entries, list):
                pump_days[day] = [dict(e) for e in entries]
    elif isinstance(pump.get("runs"), list):
        # Legacy: same set of runs applied to every day.
        runs = [dict(r) for r in pump["runs"]]
        pump_days = {d: [dict(r) for r in runs] for d in DAYS}

    vacation = dict(schedule.get("vacation") or {})
    plan = vacation.get("plan")
    if isinstance(plan, dict):  # a whole reduced schedule, by weekday
        plan = {
            kind: {
                d: [dict(e) for e in ((plan.get(kind) or {}).get(d) or []) if isinstance(e, dict)]
                for d in DAYS
            }
            for kind in ("lights", "pump")
        }

    return {
        "lights": {"enabled": bool(lights.get("enabled")), "days": light_days},
        "pump": {"enabled": bool(pump.get("enabled")), "days": pump_days},
        "vacation": {
            "enabled": bool(vacation.get("enabled")),
            "until": vacation.get("until") or None,
            # Only when used, so older clients see what they expect.
            **({"from": vacation["from"]} if vacation.get("from") else {}),
            **({"plan": plan} if plan else {}),
        },
    }


def load_schedule():
    """Return the saved schedule (normalized), or defaults if none exists."""
    try:
        with open(config.SCHEDULE_FILE) as fh:
            return normalize_schedule(json.load(fh))
    except (FileNotFoundError, ValueError):
        return normalize_schedule(DEFAULT_SCHEDULE)


def save_schedule(schedule):
    write_json_atomic(config.SCHEDULE_FILE, schedule)


def _hh_mm(value):
    """Parse "HH:MM" -> (minute, hour) for cron, or raise ValueError."""
    hour, minute = value.split(":")
    h, m = int(hour), int(minute)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"invalid time {value!r}")
    return m, h


def _pump_seconds(duration_minutes):
    """Minutes -> seconds, clamped to the hard safety cap (config.MAX_PUMP_RUN_SECONDS)."""
    seconds = int(duration_minutes) * 60
    if seconds < 1:
        raise ValueError(f"invalid pump duration {duration_minutes!r}")
    return min(seconds, config.MAX_PUMP_RUN_SECONDS)


def is_vacation_active(schedule, today=None):
    """True when Vacation mode is on, has started (``from``) and isn't past its end
    date (``until``)."""
    vacation = schedule.get("vacation") or {}
    if not vacation.get("enabled"):
        return False
    today = today or datetime.date.today()

    def day(key):
        try:
            return datetime.date.fromisoformat(vacation.get(key) or "")
        except ValueError:
            return None  # not set: no limit on that side

    start, end = day("from"), day("until")
    return (start is None or today >= start) and (end is None or today <= end)


def vacation_over(schedule, today=None):
    """Past its end date, rather than just not started yet."""
    vacation = schedule.get("vacation") or {}
    try:
        end = datetime.date.fromisoformat(vacation.get("until") or "")
    except ValueError:
        return False
    return (today or datetime.date.today()) > end


def vacation_days(schedule, kind):
    """What runs on each weekday during the vacation: its plan, or the fixed profile."""
    plan = (schedule.get("vacation") or {}).get("plan")
    return plan[kind] if plan else {d: VACATION_PROFILE[kind] for d in DAYS}


WEEK_MINUTES = 7 * 24 * 60


# Changes between light windows, and any edge without its own fade setting, are
# softened over this many minutes.
TRANSITION_MINUTES = 1


def _fade_setting(window, key):
    """Minutes from ``key``; older schedules had one ``rampMinutes`` for both ends."""
    return max(0, int(window.get(key, window.get("rampMinutes", 0)) or 0))


def _light_windows(schedule, today=None):
    """Every light window of the week as (start, length, brightness, fade_in,
    fade_out), in minutes from Monday 00:00. A window whose off time is at or
    before its on time ends the next day. Vacation mode's fixed windows replace
    the normal ones.

    Fades are settings of the day, not of each window: the first window to start
    uses its ``fadeInMinutes``, the last one to end its ``fadeOutMinutes``. All
    other edges get TRANSITION_MINUTES."""
    if is_vacation_active(schedule, today):
        days = vacation_days(schedule, "lights")
    elif schedule["lights"]["enabled"]:
        days = schedule["lights"]["days"]
    else:
        return []
    windows = []
    for index, day in enumerate(DAYS):
        parsed = []
        for window in days[day]:
            on_m, on_h = _hh_mm(window.get("onTime", "08:00"))
            off_m, off_h = _hh_mm(window.get("offTime", "22:00"))
            on, off = on_h * 60 + on_m, off_h * 60 + off_m
            length = (off - on) % (24 * 60)
            if length:  # same on and off time: nothing to light
                parsed.append((on, length, window))
        first = min(parsed, key=lambda p: p[0], default=None)
        last = max(parsed, key=lambda p: (p[0] + p[1], p[0]), default=None)
        for entry in parsed:
            on, length, window = entry
            fade_in = fade_out = TRANSITION_MINUTES
            if entry is first:
                fade_in = _fade_setting(window, "fadeInMinutes")
            if entry is last:
                fade_out = _fade_setting(window, "fadeOutMinutes")
            if fade_in + fade_out > length:  # both must fit inside the window
                fade_out = min(fade_out, max(length // 2, length - fade_in))
                fade_in = min(fade_in, length - fade_out)
            windows.append(
                (index * 24 * 60 + on, length, int(window.get("brightness", 70)), fade_in, fade_out)
            )
    return windows


def _level_at(windows, minute):
    """Scheduled brightness at a minute of the week (0 = dark). If windows
    overlap, the one that started most recently wins."""
    active = [
        ((minute - start) % WEEK_MINUTES, brightness)
        for start, length, brightness, *_ in windows
        if (minute - start) % WEEK_MINUTES < length
    ]
    return min(active)[1] if active else 0


def scheduled_light_level(schedule=None, now=None):
    """What the light should be right now according to the schedule (0-100), or
    None when lights aren't on a schedule. Ignores fades."""
    schedule = normalize_schedule(schedule) if schedule is not None else load_schedule()
    now = now or datetime.datetime.now()
    if not schedule["lights"]["enabled"] and not is_vacation_active(schedule, now.date()):
        return None
    minute = now.weekday() * 24 * 60 + now.hour * 60 + now.minute
    return _level_at(_light_windows(schedule, now.date()), minute)


def _light_events(windows):
    """Every light change of the week as (minute, level, fade): from ``minute`` on,
    move to ``level`` over ``fade`` minutes. A fade out ends at the off time."""
    starts = {start for start, *_ in windows}
    ends = {}  # windows ending together share one end; the longest fade applies
    for start, length, _, _, fade_out in windows:
        end = (start + length) % WEEK_MINUTES
        ends[end] = max(fade_out, ends.get(end, 0))

    events, started = [], set()
    for start, length, _, fade_in, _ in windows:
        if start not in started:
            started.add(start)
            if _level_at(windows, start - 1):  # already lit: move to the new level
                fade_in = TRANSITION_MINUTES
            events.append((start, _level_at(windows, start), fade_in))
        end = (start + length) % WEEK_MINUTES
        fade_out = ends.pop(end, None)
        if fade_out is None or end in starts:
            continue  # already handled, or another window takes over at this minute
        after = _level_at(windows, end)
        if after:  # back to the window around this one
            events.append((end, after, TRANSITION_MINUTES))
        else:
            events.append(((end - fade_out) % WEEK_MINUTES, 0, fade_out))
    return sorted(events)


def _week_minute(now):
    return now.weekday() * 24 * 60 + now.hour * 60 + now.minute + now.second / 60


def faded_light_level(schedule, now):
    """The scheduled brightness at this moment, including fades."""
    events = _light_events(_light_windows(normalize_schedule(schedule), now.date()))
    if not events:
        return 0
    minute = _week_minute(now)
    past = [e for e in events if e[0] <= minute]
    # Oldest first, ending with the event that applies now; the first only supplies
    # the level the week's changes start from.
    order = events[len(past) :] + past
    level = order[0][1]
    for event, following in zip(order, order[1:] + [None], strict=True):
        start, target, fade = event
        end = minute if following is None else following[0]
        elapsed = (end - start) % WEEK_MINUTES
        if fade and elapsed < fade:
            level += (target - level) * elapsed / fade
        else:
            level = target
    return level


def next_light_change(schedule, now):
    """When the scheduled level next changes, as (datetime, new level); None if never.
    Fades don't count: it's the on, off or level-change time itself."""
    windows = _light_windows(normalize_schedule(schedule), now.date())
    minute = int(_week_minute(now))
    edges = {e % WEEK_MINUTES for start, length, *_ in windows for e in (start, start + length)}
    ahead = [
        ((edge - minute - 1) % WEEK_MINUTES + 1, _level_at(windows, edge))
        for edge in edges
        if _level_at(windows, edge) != _level_at(windows, edge - 1)
    ]
    if not ahead:
        return None
    delta, level = min(ahead)
    return now.replace(second=0, microsecond=0) + datetime.timedelta(minutes=delta), level


def light_fingerprint(schedule):
    """Changes when the lighting does, and not with, say, the watering."""
    return hashlib.sha256(
        repr(sorted(_light_windows(normalize_schedule(schedule)))).encode()
    ).hexdigest()[:16]


def _light_cron_lines(windows):
    """Cron entries for the light. The light controller does the work; these make it
    look once every change is complete, and carry the level to set directly if the
    controller isn't running."""
    settled = {
        (start + fade) % WEEK_MINUTES: level for start, level, fade in _light_events(windows)
    }
    lines = []
    for minute, level in sorted(settled.items()):
        dow = DAY_TO_CRON[DAYS[minute // (24 * 60)]]
        hour, mins = divmod(minute % (24 * 60), 60)
        lines.append(f"{mins} {hour} * * {dow} {LIGHT_CMD} sync {level} {CRON_MARKER}")
    return lines


def build_cron_lines(schedule):
    """Compile a (normalized) schedule dict into a list of marked crontab lines."""
    schedule = normalize_schedule(schedule)
    away = is_vacation_active(schedule)
    lines = _light_cron_lines(_light_windows(schedule))

    if away or schedule["pump"]["enabled"]:
        days = vacation_days(schedule, "pump") if away else schedule["pump"]["days"]
        for day in DAYS:
            dow = DAY_TO_CRON[day]
            for run in days[day]:
                run_m, run_h = _hh_mm(run.get("time", "12:00"))
                seconds = _pump_seconds(run.get("duration", 5))
                lines.append(
                    f"{run_m} {run_h} * * {dow} {WATER_CMD} {seconds} scheduled {CRON_MARKER}"
                )
    if schedule["vacation"]["enabled"] and not vacation_over(schedule):
        # Just after midnight: start or end the vacation when its dates say so.
        lines.append(f"2 0 * * * {REFRESH_CMD} {CRON_MARKER}")
    return lines


def _read_crontab():
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if result.returncode != 0:
        return []
    return result.stdout.splitlines()


def _write_crontab(lines):
    payload = "\n".join(lines) + "\n"
    subprocess.run(["crontab", "-"], input=payload, text=True, check=True)


def apply_schedule(schedule):
    """Persist the schedule and replace our crontab entries with its compiled form."""
    # Validate/compile first so a bad schedule never touches crontab.
    schedule = normalize_schedule(schedule)
    cron_lines = build_cron_lines(schedule)
    if schedule["vacation"].get("plan"):  # also one that only starts later
        build_cron_lines(
            {**schedule, "vacation": {**schedule["vacation"], "from": None, "until": None}}
        )
    save_schedule(schedule)

    existing = [ln for ln in _read_crontab() if CRON_MARKER not in ln]
    _write_crontab(existing + cron_lines)
    logger.info("Applied schedule with %d cron entries", len(cron_lines))
    return schedule


def refresh():
    """Re-apply the saved schedule, turning Vacation mode off once its end date
    has passed. Run nightly via cron so vacation auto-expires to the normal
    schedule."""
    schedule = load_schedule()
    vacation = schedule.get("vacation") or {}
    if vacation.get("enabled") and vacation_over(schedule):
        vacation["enabled"] = False
        schedule["vacation"] = vacation
        logger.info("Vacation mode expired; reverting to the normal schedule")
    return apply_schedule(schedule)
