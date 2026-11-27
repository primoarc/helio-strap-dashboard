import unittest
from datetime import datetime, timezone

from backend.zepp.normalize import (
    build_snapshot,
    extract_daily,
    recent_days,
    workouts_by_date,
)


def day(date, **parsed):
    return {"date_time": date, "parsed": parsed}


def snapshot(days, **kwargs):
    return build_snapshot(days, kwargs.pop("hr", {}), {}, **kwargs)


class CorruptData(unittest.TestCase):
    def test_bad_fields_do_not_break_any_day(self):
        bad = day(
            "2026-06-25",
            goal="x",
            stp={"ttl": None, "dis": "abc", "cal": 1e30, "stage": [None, {"start": "?"}]},
            slp={"st": -127061208480, "ed": "?", "dp": "n/a", "rhr": None},
        )
        week = snapshot([day("2026-06-24"), bad])["week"]
        self.assertEqual(len(week), 2)
        self.assertEqual(week[1]["activity"]["steps"], 0)
        self.assertEqual(week[1]["activity"]["stepsGoal"], 8000)
        self.assertIsNone(week[1]["sleep"]["bedtime"])

    def test_unreadable_day_is_skipped(self):
        broken = day("2026-06-24", slp={"stage": 5})
        with self.assertLogs("backend.zepp.normalize", "WARNING"):
            snap = snapshot([broken, day("2026-06-25")])
        self.assertEqual([d["date"] for d in snap["week"]], ["2026-06-25"])

    def test_invalid_dates_and_non_dicts_are_ignored(self):
        snap = snapshot([None, {"date_time": "nope"}, day("2026-06-25")])
        self.assertEqual(len(snap["week"]), 1)

    def test_non_dict_summary(self):
        snap = snapshot([{"date_time": "2026-06-25", "parsed": [1, 2]}])
        self.assertEqual(snap["today"]["activity"]["steps"], 0)

    def test_bad_events_are_ignored(self):
        events = [
            None,
            {"timestamp": 1e30, "value": {"rdnsScore": 50}},
            {"timestamp": "abc", "value": {"rdnsScore": 50}},
            {"timestamp": 1750852800000, "value": {"startTime": "x", "rdnsScore": 70}},
        ]
        self.assertEqual(list(extract_daily(events, "readiness").values()), [70.0])

    def test_bad_workout_fields(self):
        item = {"trackid": 1, "end_time": "1750852800", "run_time": "?", "type": "abc"}
        [workouts] = workouts_by_date([item, {"trackid": 2, "end_time": 1e30}]).values()
        self.assertEqual([w["type"] for w in workouts], ["Entreno"])


class MissingData(unittest.TestCase):
    def test_nothing_is_invented(self):
        today = snapshot([day("2026-06-25")])["today"]
        for key in ("readiness", "bodyBattery", "stress", "exertion", "spo2"):
            self.assertIsNone(today[key], key)
        for key in ("score", "efficiency", "bedtime", "wakeTime"):
            self.assertIsNone(today["sleep"][key], key)
        for key in ("resting", "current", "min", "max", "hrv"):
            self.assertIsNone(today["heart"][key], key)

    def test_zero_exertion_is_a_real_value(self):
        snap = snapshot(
            [day("2026-06-25")], metrics_by_date={"2026-06-25": {"exertion": 0}}
        )
        self.assertEqual(snap["today"]["exertion"], 0)

    def test_hrv_only_carries_over_to_today(self):
        days = [day(f"2026-06-2{i}") for i in (1, 2, 3)]
        snap = snapshot(days, metrics_by_date={"2026-06-21": {"hrv": 55}})
        self.assertEqual([d["heart"]["hrv"] for d in snap["week"]], [55, None, 55])

    def test_sleep_total_excludes_awake(self):
        sleep = snapshot([day("2026-06-25", slp={"dp": 80, "lt": 340, "wk": 40})])[
            "today"
        ]["sleep"]
        self.assertEqual(sleep["totalMinutes"], 420)
        self.assertEqual(sum(s["minutes"] for s in sleep["segments"]), 460)


class Readiness(unittest.TestCase):
    def test_uses_global_score_not_physical_subscore(self):
        def ev(ts, **value):
            return {"timestamp": ts, "value": value}

        events = [
            ev(1750852800000, rdnsScore=71, phyScore=78),
            ev(1750939200000, rdnsScore=255, phyScore=80),
        ]
        self.assertEqual(list(extract_daily(events, "readiness").values()), [71.0])


def ms(text):
    return int(datetime.fromisoformat(text + "+00:00").timestamp() * 1000)


class DayRules(unittest.TestCase):
    """Medianoche local en zonas UTC-6 y UTC+1."""

    def dated(self, kind, ts, **value):
        event = {"timestamp": ms(ts), "value": value}
        return list(extract_daily([event], kind))

    def test_local_midnight_anchors(self):
        for midnight in ("2026-11-09T23:00", "2026-11-10T06:00"):
            self.assertEqual(
                self.dated("readiness", "2026-11-10T12:00", rdnsScore=70, timestamp=ms(midnight)),
                ["2026-11-10"],
            )
            self.assertEqual(
                self.dated("hybridCharge", "2026-11-09T00:00", startTime=ms(midnight), samples=[{"maxCharge": 80}]),
                ["2026-11-10"],
            )

    def test_hrv_uses_sleep_start(self):
        for start in ("2026-11-09T21:00", "2026-11-10T05:00"):
            self.assertEqual(
                self.dated("hrv", "2026-11-10T00:00", startTime=ms(start), samples=[{"sdnn": 50}]),
                ["2026-11-10"],
            )

    def test_exertion_and_stress(self):
        self.assertEqual(
            self.dated("exertion", "2026-11-10T00:00", samples=[{"exertionScore": 5}]),
            ["2026-11-10"],
        )
        event = {"timestamp": ms("2026-11-09T23:00"), "data": [{"value": 30}]}
        self.assertEqual(list(extract_daily([event], "stress")), ["2026-11-10"])

    def test_instants_use_that_days_offset(self):
        item = {"trackid": 1, "end_time": ms("2026-11-11T02:00") // 1000, "run_time": 600}
        offsets = {"2026-11-11": -21600}
        self.assertEqual(list(workouts_by_date([item], offsets)), ["2026-11-10"])

    def test_recent_days_stop_at_users_today(self):
        days = [day(f"2026-11-{n}", tz="-21600") for n in (27, 25, 26, 28)]
        now = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)  # aún 27 en UTC-6
        self.assertEqual(
            [d["date_time"] for d in recent_days(days, now, 2)],
            ["2026-11-26", "2026-11-27"],
        )


if __name__ == "__main__":
    unittest.main()
