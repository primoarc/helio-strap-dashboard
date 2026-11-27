import unittest
from datetime import datetime, timezone

from backend.zepp.normalize import (
    build_snapshot,
    current_charge,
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


class Charge(unittest.TestCase):
    def event(self, **value):
        return {"timestamp": 1795737600000, "value": {"startTime": 1795737600000, **value}}

    def test_daily_peak_and_consumption_come_from_summary(self):
        event = self.event(
            samples=[
                {"maxCharge": 60, "cumulativeConsumptionEnergy": 10},
                {"maxCharge": 70, "cumulativeConsumptionEnergy": 20},
            ]
        )
        self.assertEqual(list(extract_daily([event], "hybridCharge").values()), [70])
        self.assertEqual(list(extract_daily([event], "exertion").values()), [20])

    def test_current_charge_is_latest_valid_average(self):
        event = self.event(
            samples=[
                {"s": 0, "physical": 90, "mental": 80},
                {"s": 60000000, "physical": 70.4, "mental": 40.1},
                {"s": 69000000, "physical": 255, "mental": 255},
            ]
        )
        self.assertEqual(current_charge([event])[0], 55)
        self.assertIsNone(current_charge([None, {"value": {"samples": 3}}]))


class SummaryFields(unittest.TestCase):
    def test_active_minutes_and_awakenings(self):
        stage = [{"start": 0, "stop": 9, "step": 5}, {"start": 60, "stop": 64}]
        today = snapshot(
            [day("2026-06-25", stp={"stage": stage, "runDist": 6105}, slp={"dp": 80, "wc": 3})]
        )["today"]
        self.assertEqual(today["activity"]["activeMinutes"], 15)
        self.assertEqual(today["sleep"]["awakenings"], 3)

    def test_stage_modes_without_totals(self):
        stage = [{"mode": m, "start": 0, "stop": 10} for m in (4, 5, 7, 8)]
        segments = snapshot([day("2026-06-25", slp={"stage": stage})])["today"]["sleep"]["segments"]
        self.assertEqual(
            [s["stage"] for s in segments], ["light", "deep", "awake", "rem"]
        )

    def test_band_sync_is_the_latest(self):
        days = [day("2026-06-24", sync=1782300000), day("2026-06-25", sync=1782400000)]
        self.assertEqual(
            snapshot(days)["device"]["bandSync"], "2026-06-25T15:06:40+00:00"
        )


class Stress(unittest.TestCase):
    def test_current_and_daily_average_are_separate(self):
        event = {
            "timestamp": 1750852800000,
            "avgStress": "31",
            "data": [{"value": 20}, {"value": 60}],
        }
        self.assertEqual(list(extract_daily([event], "stress").values()), [60])
        self.assertEqual(list(extract_daily([event], "stressAvg").values()), [31])
        self.assertEqual(extract_daily([{**event, "avgStress": "0"}], "stressAvg"), {})

    def test_latest_day_has_no_average_yet(self):
        dates = ("2026-06-24", "2026-06-25")
        metrics = {d: {"stress": 50, "stressAvg": 30} for d in dates}
        week = snapshot([day(d) for d in dates], metrics_by_date=metrics)["week"]
        self.assertEqual([d["stressAvg"] for d in week], [30, None])
        self.assertEqual(week[-1]["stress"], 50)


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
            self.dated(
                "exertion",
                "2026-11-10T00:00",
                startTime=ms("2026-11-10T06:00"),
                samples=[{"cumulativeConsumptionEnergy": 20}],
            ),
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
