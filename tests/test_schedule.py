import datetime
import unittest
from unittest import mock

from app.sensors.schedule import schedule as sched


class BuildCronLinesTestCase(unittest.TestCase):
    def test_lights_per_day_emits_on_and_off_with_dow(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:30", "offTime": "22:15", "brightness": 60}]},
            },
            "pump": {"enabled": False},
        }
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 2)
        # Monday -> cron day-of-week 1; light.sh takes positional args.
        self.assertIn("30 8 * * 1 /usr/local/bin/light sync 60", lines[0])
        self.assertIn("15 22 * * 1 /usr/local/bin/light sync 0", lines[1])
        self.assertTrue(all(sched.CRON_MARKER in ln for ln in lines))

    def test_cron_checks_the_light_when_a_fade_is_complete(self):
        s = lights(mon=[window("06:00", "22:00", 70, fade_in=30, fade_out=30)])
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 2)
        self.assertIn("30 6 * * 1 /usr/local/bin/light sync 70", lines[0])
        self.assertIn("0 22 * * 1 /usr/local/bin/light sync 0", lines[1])

    def test_multiple_entries_per_day(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {
                    "fri": [
                        {"onTime": "06:00", "offTime": "09:00", "brightness": 35},
                        {"onTime": "18:00", "offTime": "22:00", "brightness": 70},
                    ]
                },
            }
        }
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 4)  # two windows -> two on, two off
        self.assertTrue(all(" * * 5 " in ln for ln in lines))  # all on Friday

    def test_legacy_single_window_migrates_to_every_day(self):
        s = {
            "lights": {"enabled": True, "onTime": "08:00", "offTime": "22:00", "brightness": 70},
            "pump": {"enabled": False, "runs": []},
        }
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 14)  # 7 days x (on + off)
        dows = {ln.split()[4] for ln in lines}
        self.assertEqual(dows, {"0", "1", "2", "3", "4", "5", "6"})

    def test_pump_runs_convert_minutes_to_seconds_with_dow(self):
        s = {"pump": {"enabled": True, "days": {"tue": [{"time": "06:30", "duration": 3}]}}}
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 1)
        self.assertIn("30 6 * * 2 /usr/local/bin/water 180 scheduled", lines[0])

    def test_pump_duration_clamped_to_safety_cap(self):
        # 20 minutes requested, but the hard cap is 15 minutes (900s).
        s = {"pump": {"enabled": True, "days": {"wed": [{"time": "12:00", "duration": 20}]}}}
        lines = sched.build_cron_lines(s)
        self.assertEqual(len(lines), 1)
        self.assertIn(f"/usr/local/bin/water {sched.config.MAX_PUMP_RUN_SECONDS} ", lines[0])
        self.assertNotIn("water 1200", lines[0])

    def test_disabled_emits_nothing(self):
        self.assertEqual(sched.build_cron_lines(sched.DEFAULT_SCHEDULE), [])

    def test_invalid_time_raises(self):
        s = {
            "lights": {"enabled": True, "days": {"mon": [{"onTime": "99:99", "offTime": "22:00"}]}}
        }
        with self.assertRaises(ValueError):
            sched.build_cron_lines(s)


def lights(**days):
    return {"lights": {"enabled": True, "days": days}}


def window(on, off, brightness=70, fade_in=0, fade_out=0):
    return {
        "onTime": on,
        "offTime": off,
        "brightness": brightness,
        "fadeInMinutes": fade_in,
        "fadeOutMinutes": fade_out,
    }


class LightWindowTestCase(unittest.TestCase):
    def commands(self, schedule):
        """[(minute hour dow, change)] in week order, for readability."""
        out = []
        for minute, level, fade in sched._light_events(
            sched._light_windows(sched.normalize_schedule(schedule))
        ):
            dow = sched.DAY_TO_CRON[sched.DAYS[minute // 1440]]
            hour, mins = divmod(minute % 1440, 60)
            change = f"ramp {level} {fade}" if fade else (str(level) if level else "off")
            out.append((f"{mins} {hour} {dow}", change))
        return out

    def test_window_past_midnight_goes_off_the_next_day(self):
        self.assertEqual(
            self.commands(lights(mon=[window("23:00", "07:00")])),
            [("0 23 1", "70"), ("0 7 2", "off")],
        )

    def test_sunday_night_wraps_to_monday(self):
        self.assertEqual(
            self.commands(lights(sun=[window("22:00", "00:10", fade_in=5, fade_out=20)])),
            [("0 22 0", "ramp 70 5"), ("50 23 0", "ramp 0 20")],
        )

    def test_fades_apply_only_to_the_start_and_end_of_the_day(self):
        """Fade settings on the inner edges are ignored: those take one minute."""
        day = [
            window("06:00", "12:00", 40, fade_in=30, fade_out=45),
            window("12:00", "18:00", 90, fade_in=45, fade_out=45),
            window("18:00", "21:00", 40, fade_in=45, fade_out=20),
        ]
        expected = [
            ("0 6 1", "ramp 40 30"),
            ("0 12 1", "ramp 90 1"),
            ("0 18 1", "ramp 40 1"),
            ("40 20 1", "ramp 0 20"),
        ]
        self.assertEqual(self.commands(lights(mon=day)), expected)
        self.assertEqual(sorted(self.commands(lights(mon=day[::-1]))), sorted(expected))

    def test_gap_between_windows_is_softened(self):
        day = [window("06:00", "10:00", 40), window("14:00", "20:00", 90)]
        self.assertEqual(
            self.commands(lights(mon=day)),
            [
                ("0 6 1", "40"),
                ("59 9 1", "ramp 0 1"),
                ("0 14 1", "ramp 90 1"),
                ("0 20 1", "off"),
            ],
        )

    def test_window_inside_another_returns_to_the_outer_level(self):
        """The outer window is both the first to start and the last to end."""
        day = [window("06:00", "20:00", 50, fade_out=30), window("10:00", "12:00", 90)]
        self.assertEqual(
            self.commands(lights(mon=day)),
            [
                ("0 6 1", "50"),
                ("0 10 1", "ramp 90 1"),
                ("0 12 1", "ramp 50 1"),
                ("30 19 1", "ramp 0 30"),
            ],
        )

    def test_night_window_meeting_the_next_morning(self):
        days = {
            d: [window("07:00", "12:00", 90, 30), window("20:00", "07:00", 40, 0, 30)]
            for d in sched.DAYS
        }
        commands = self.commands(lights(**days))
        self.assertIn(("0 7 1", "ramp 90 1"), commands)  # still lit: no fade from black
        self.assertFalse([c for c in commands if c[0].startswith("30 6 ")])

    def test_fades_are_limited_to_the_window(self):
        def fades(fade_in, fade_out):
            return self.commands(lights(mon=[window("08:00", "08:30", 70, fade_in, fade_out)]))

        self.assertEqual(fades(60, 0), [("0 8 1", "ramp 70 30"), ("30 8 1", "off")])
        self.assertEqual(fades(60, 60), [("0 8 1", "ramp 70 15"), ("15 8 1", "ramp 0 15")])
        self.assertEqual(fades(5, 60), [("0 8 1", "ramp 70 5"), ("5 8 1", "ramp 0 25")])

    def test_older_schedules_keep_their_fade(self):
        old = {"onTime": "06:00", "offTime": "22:00", "brightness": 80, "rampMinutes": 20}
        self.assertEqual(
            self.commands(lights(wed=[old])),
            [("0 6 3", "ramp 80 20"), ("40 21 3", "ramp 0 20")],
        )

    def test_level_for_now(self):
        s = lights(mon=[window("23:00", "07:00", 80)])
        at = datetime.datetime
        self.assertEqual(sched.scheduled_light_level(s, at(2026, 12, 28, 22, 59)), 0)  # Monday
        self.assertEqual(sched.scheduled_light_level(s, at(2026, 12, 28, 23, 0)), 80)
        self.assertEqual(sched.scheduled_light_level(s, at(2026, 12, 29, 6, 59)), 80)
        self.assertEqual(sched.scheduled_light_level(s, at(2026, 12, 29, 7, 0)), 0)
        self.assertIsNone(sched.scheduled_light_level({"lights": {"enabled": False}}))
        vac = {"vacation": {"enabled": True}}
        self.assertEqual(sched.scheduled_light_level(vac, at(2026, 12, 29, 12, 0)), 50)

    def test_simulated_week_matches_the_schedule(self):
        """Replay the cron entries minute by minute: outside fades, the light must
        always be at the level the schedule describes."""
        s = lights(
            mon=[window("06:00", "22:00", 70, 15, 60)],
            tue=[window("06:00", "12:00", 40, 45), window("12:00", "20:00", 90, 0, 20)],
            wed=[window("06:00", "20:00", 50), window("10:00", "12:00", 90)],
            thu=[
                window("06:00", "09:00", 30),
                window("08:00", "11:00", 60),
                window("15:00", "16:00"),
            ],
            fri=[window("20:00", "06:00", 60, 30, 30)],
            sat=[window("06:00", "10:00", 80), window("08:00", "10:00", 20)],
            sun=[window("22:30", "00:05", 50, 15, 15)],
        )
        events, fading = {}, set()
        order = {str(sched.DAY_TO_CRON[d]): i for i, d in enumerate(sched.DAYS)}
        for when, command in self.commands(s):
            m, h, dow = when.split()
            minute = order[dow] * 1440 + int(h) * 60 + int(m)
            parts = command.split()
            if parts[0] == "ramp":
                fading.update((minute + k) % 10080 for k in range(int(parts[2])))
                level = int(parts[1])
            else:
                level = 0 if command == "off" else int(command)
            events[minute] = level
        actual = 0
        for minute in range(2 * 10080):  # second pass starts from a settled state
            actual = events.get(minute % 10080, actual)
            if minute < 10080 or minute % 10080 in fading:
                continue
            now = datetime.datetime(2026, 12, 28) + datetime.timedelta(minutes=minute % 10080)
            self.assertEqual(actual, sched.scheduled_light_level(s, now), now)
            self.assertEqual(sched.faded_light_level(s, now), actual, now)

    def test_level_during_fades(self):
        s = lights(
            mon=[window("06:00", "12:00", 40, fade_in=20), window("12:00", "20:00", 100, 0, 30)]
        )

        def level(hour, minute, second=0):
            now = datetime.datetime(2026, 12, 28, hour, minute, second)
            return round(sched.faded_light_level(s, now), 1)

        self.assertEqual([level(5, 59), level(6, 0), level(6, 10), level(6, 20)], [0, 0, 20, 40])
        self.assertEqual([level(11, 59), level(12, 0, 30), level(12, 1)], [40, 70, 100])
        self.assertEqual([level(19, 30), level(19, 45), level(20, 0)], [100, 50, 0])

    def test_a_fade_overtaken_by_the_next_change_continues_from_where_it_was(self):
        s = lights(mon=[window("06:00", "09:00", 80, fade_in=60), window("06:30", "09:00", 20)])
        now = datetime.datetime(2026, 12, 28, 6, 30)
        self.assertEqual(sched.faded_light_level(s, now), 40)

    def test_next_change(self):
        s = lights(
            mon=[window("06:00", "08:00", 80), window("08:00", "19:00", 100)],
            tue=[window("06:00", "08:00", 80), window("08:00", "10:00", 80)],
        )
        at = datetime.datetime
        cases = [
            (at(2026, 12, 28, 5, 0), (at(2026, 12, 28, 6, 0), 80)),
            (at(2026, 12, 28, 6, 0), (at(2026, 12, 28, 8, 0), 100)),
            (at(2026, 12, 28, 18, 59, 59), (at(2026, 12, 28, 19, 0), 0)),
            (at(2026, 12, 29, 6, 30), (at(2026, 12, 29, 10, 0), 0)),  # 80 to 80 is no change
            (at(2026, 12, 29, 10, 0), (at(2027, 1, 4, 6, 0), 80)),  # next Monday
        ]
        for now, expected in cases:
            self.assertEqual(sched.next_light_change(s, now), expected, now)
        self.assertIsNone(sched.next_light_change({}, at(2026, 12, 28)))


class VacationModeTestCase(unittest.TestCase):
    def test_is_vacation_active_respects_until(self):
        base = {"vacation": {"enabled": True, "until": "2026-06-30"}}
        self.assertTrue(sched.is_vacation_active(base, today=datetime.date(2026, 6, 28)))
        self.assertFalse(sched.is_vacation_active(base, today=datetime.date(2026, 7, 1)))
        self.assertFalse(sched.is_vacation_active({"vacation": {"enabled": False}}))
        # Enabled with no end date stays active.
        self.assertTrue(sched.is_vacation_active({"vacation": {"enabled": True}}))

    def test_active_overrides_with_reduced_profile_and_refresh(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:00", "offTime": "22:00", "brightness": 70}]},
            },
            "pump": {"enabled": False},
            "vacation": {"enabled": True, "until": "2999-12-31"},
        }
        lines = sched.build_cron_lines(s)
        joined = "\n".join(lines)
        self.assertIn("/usr/local/bin/light sync 50", joined)  # reduced brightness
        self.assertNotIn("/usr/local/bin/light sync 70", joined)  # normal overridden
        self.assertTrue(any("schedule-refresh.sh" in ln for ln in lines))  # nightly expiry

    def test_expired_falls_back_to_normal(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:00", "offTime": "22:00", "brightness": 70}]},
            },
            "vacation": {"enabled": True, "until": "2000-01-01"},
        }
        lines = sched.build_cron_lines(s)
        joined = "\n".join(lines)
        self.assertIn("/usr/local/bin/light sync 70", joined)
        self.assertFalse(any("schedule-refresh.sh" in ln for ln in lines))


class VacationPlanTestCase(unittest.TestCase):
    PLAN = {
        "lights": {d: [window("08:00", "18:00", 60)] for d in sched.DAYS},
        "pump": {d: [{"time": "09:00", "duration": 4}] for d in sched.DAYS},
    }

    def trip(self, **vacation):
        normal = lights(**{d: [window("06:00", "22:00", 90)] for d in sched.DAYS})
        normal["pump"] = {"enabled": True, "days": {"mon": [{"time": "07:00", "duration": 5}]}}
        return {**normal, "vacation": {"enabled": True, "plan": self.PLAN, **vacation}}

    def test_starts_and_ends_on_its_dates(self):
        s = self.trip(**{"from": "2027-01-10", "until": "2027-01-20"})
        for day, active in ((9, False), (10, True), (20, True), (21, False)):
            today = datetime.date(2027, 1, day)
            self.assertEqual(sched.is_vacation_active(s, today), active, day)
            self.assertEqual(sched.vacation_over(s, today), day > 20, day)
        at = datetime.datetime
        self.assertEqual(sched.scheduled_light_level(s, at(2027, 1, 9, 12)), 90)
        self.assertEqual(sched.scheduled_light_level(s, at(2027, 1, 10, 12)), 60)
        self.assertEqual(sched.scheduled_light_level(s, at(2027, 1, 10, 20)), 0)

    def test_uses_the_plan_and_checks_every_night(self):
        text = "\n".join(sched.build_cron_lines(self.trip()))
        self.assertIn("0 9 * * 4 /usr/local/bin/water 240 scheduled", text)
        self.assertNotIn("water 300", text)
        self.assertIn("schedule-refresh.sh", text)

    def test_before_it_starts_the_normal_schedule_runs(self):
        text = "\n".join(sched.build_cron_lines(self.trip(**{"from": "2999-01-01"})))
        self.assertIn("0 7 * * 1 /usr/local/bin/water 300 scheduled", text)
        self.assertNotIn("water 240", text)
        self.assertIn("schedule-refresh.sh", text, "to start it on time")
        over = "\n".join(sched.build_cron_lines(self.trip(until="2020-01-01")))
        self.assertNotIn("schedule-refresh.sh", over)

    def test_nightly_refresh_keeps_one_that_has_not_started(self):
        for vacation, kept in (({"from": "2999-01-01"}, True), ({"until": "2020-01-01"}, False)):
            with (
                mock.patch.object(sched, "load_schedule", return_value=self.trip(**vacation)),
                mock.patch.object(sched, "save_schedule") as save,
                mock.patch.object(sched, "_read_crontab", return_value=[]),
                mock.patch.object(sched, "_write_crontab"),
            ):
                sched.refresh()
                self.assertEqual(save.call_args[0][0]["vacation"]["enabled"], kept)

    def test_a_bad_plan_is_refused_even_if_it_starts_later(self):
        bad = self.trip(**{"from": "2999-01-01"})
        bad["vacation"]["plan"] = {"lights": {"mon": [window("25:00", "26:00")]}, "pump": {}}
        with mock.patch.object(sched, "save_schedule") as save:
            with self.assertRaises(ValueError):
                sched.apply_schedule(bad)
            save.assert_not_called()

    def test_an_old_style_vacation_still_works(self):
        s = sched.normalize_schedule({"vacation": {"enabled": True}})
        self.assertEqual(s["vacation"], {"enabled": True, "until": None})
        self.assertIn("water 180 scheduled", "\n".join(sched.build_cron_lines(s)))


class NormalizeScheduleTestCase(unittest.TestCase):
    def test_legacy_pump_runs_apply_to_all_days(self):
        s = {"pump": {"enabled": True, "runs": [{"time": "12:00", "duration": 5}]}}
        norm = sched.normalize_schedule(s)
        self.assertEqual(set(norm["pump"]["days"]), set(sched.DAYS))
        for day in sched.DAYS:
            self.assertEqual(norm["pump"]["days"][day], [{"time": "12:00", "duration": 5}])

    def test_fills_missing_days(self):
        norm = sched.normalize_schedule({"lights": {"enabled": True, "days": {"mon": []}}})
        self.assertEqual(set(norm["lights"]["days"]), set(sched.DAYS))
        self.assertEqual(norm["lights"]["days"]["sun"], [])


if __name__ == "__main__":
    unittest.main()
