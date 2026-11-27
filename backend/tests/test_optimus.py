import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from fastapi import HTTPException

from backend import main
from backend.optimus import build_summary

TODAY = date(2026, 11, 27)
NOW = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)  # 12:00 en Guatemala


def make_day(offset, **changes):
    day = {
        "date": (TODAY - timedelta(days=offset)).isoformat(),
        "readiness": 80,
        "spo2": None,
        "stressAvg": 30,
        "sleep": {
            "totalMinutes": 400,
            "score": 70,
            "awakenings": 3,
            "bedtime": "2026-11-27T05:00:00+00:00",
            "wakeTime": "2026-11-27T12:00:00+00:00",
            "segments": [
                {"stage": "deep", "minutes": 80},
                {"stage": "light", "minutes": 220},
                {"stage": "rem", "minutes": 100},
                {"stage": "awake", "minutes": 20},
            ],
        },
        "heart": {"resting": 52, "hrv": 60},
        "activity": {"steps": 8000, "activeMinutes": 90},
        "workouts": [{}],
    }
    for path, value in changes.items():
        group, _, key = path.partition("__")
        if key:
            day[group][key] = value
        else:
            day[group] = value
    return day


def snapshot(days=None, sync="2026-11-27T17:00:00+00:00"):
    days = days if days is not None else [make_day(i) for i in range(31)]
    return {
        "source": "zepp",
        "status": "ok",
        "device": {"bandSync": sync},
        "week": sorted(days, key=lambda d: d["date"]),
    }


def types(summary):
    return {a["type"] for a in summary["alerts"]}


class Summary(unittest.TestCase):
    def test_shape_and_missing_metrics_are_omitted(self):
        out = build_summary(snapshot(), "last_7_days", NOW)
        self.assertEqual(out["timezone"], "America/Guatemala")
        self.assertEqual(out["last_sync"], "2026-11-27T11:00:00-06:00")
        self.assertNotIn("spo2_pct", out["metrics"])
        self.assertEqual(
            out["metrics"]["sueno_profundo_pct"], {"value": 20, "previous_value": 20}
        )
        self.assertEqual(out["metrics"]["entrenamientos"]["value"], 7)
        self.assertNotIn(None, out["metrics"].values())
        self.assertEqual(out["alerts"], [])

    def test_last_night(self):
        night = build_summary(snapshot(), "last_7_days", NOW)["last_night"]
        self.assertEqual(
            night,
            {
                "duracion_horas": 6.67,
                "score": 70,
                "profundo_pct": 20,
                "rem_pct": 25,
                "ligero_pct": 55,
                "despertares": 3,
                "hora_dormir": "2026-11-26T23:00:00-06:00",
                "hora_despertar": "2026-11-27T06:00:00-06:00",
            },
        )

    def test_periods_compare_equal_windows(self):
        days = [make_day(i, readiness=90 if i < 7 else 50) for i in range(31)]
        metrics = build_summary(snapshot(days), "last_7_days", NOW)["metrics"]
        self.assertEqual(
            metrics["recuperacion_score"], {"value": 90, "previous_value": 50}
        )

    def test_steps_ignore_the_unfinished_day(self):
        days = [make_day(0, activity__steps=10)] + [make_day(i) for i in range(1, 31)]
        metrics = build_summary(snapshot(days), "last_night", NOW)["metrics"]
        self.assertEqual(metrics["pasos_promedio"]["value"], 8000)

    def test_stress_averages_completed_days(self):
        days = [make_day(0, stressAvg=90)]
        days += [make_day(i, stressAvg=40 if i < 8 else 20) for i in range(1, 31)]
        metrics = build_summary(snapshot(days), "last_7_days", NOW)["metrics"]
        self.assertEqual(metrics["estres_promedio"], {"value": 40, "previous_value": 20})

    def test_previous_value_omitted_without_history(self):
        metrics = build_summary(snapshot([make_day(0)]), "last_night", NOW)["metrics"]
        self.assertEqual(metrics["sueno_score"], {"value": 70})
        self.assertNotIn("pasos_promedio", metrics)

    def test_old_night_is_not_reported_as_last_night(self):
        days = [make_day(i) for i in range(1, 31)]
        out = build_summary(snapshot(days), "last_night", NOW)
        self.assertEqual(out["last_night"], {})
        self.assertNotIn("sueno_score", out["metrics"])

    def test_carried_hrv_is_not_a_measurement(self):
        today = make_day(0, heart__hrvCarried=True, heart__hrv=10)
        days = [today] + [make_day(i) for i in range(1, 31)]
        out = build_summary(snapshot(days), "last_night", NOW)
        self.assertNotIn("hrv_ms", out["metrics"])
        self.assertEqual(out["alerts"], [])


class Alerts(unittest.TestCase):
    def night(self, **changes):
        days = [make_day(0, **changes)] + [make_day(i) for i in range(1, 31)]
        return types(build_summary(snapshot(days), "last_7_days", NOW))

    def test_thresholds(self):
        self.assertEqual(self.night(sleep__totalMinutes=359), {"sueno_corto"})
        self.assertEqual(self.night(sleep__totalMinutes=360), set())
        self.assertEqual(self.night(heart__resting=57), {"fc_reposo_elevada"})
        self.assertEqual(self.night(heart__resting=56), set())
        self.assertEqual(self.night(heart__hrv=48), {"hrv_baja"})
        self.assertEqual(self.night(heart__hrv=49), set())
        self.assertEqual(self.night(readiness=54), {"recuperacion_baja"})
        self.assertEqual(self.night(readiness=55), set())

    def test_stale_sync(self):
        for sync, expected in (
            ("2026-11-26T17:00:00+00:00", {"sin_datos"}),
            ("2026-11-26T19:00:00+00:00", set()),
            (None, {"sin_datos"}),
        ):
            out = build_summary(snapshot(sync=sync), "last_7_days", NOW)
            self.assertEqual(types(out), expected, sync)


class Endpoint(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"OPTIMUS_API_KEY": "clave-de-prueba"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        cached = mock.patch.object(main, "_snapshot_cached", return_value=snapshot())
        self.cached = cached.start()
        self.addCleanup(cached.stop)

    def status(self, authorization="Bearer clave-de-prueba", period="last_night"):
        try:
            main.optimus_summary(period=period, authorization=authorization)
        except HTTPException as e:
            return e.status_code
        return 200

    def test_auth(self):
        self.assertEqual(self.status(), 200)
        for bad in (None, "", "clave-de-prueba", "Bearer otra", "Basic clave-de-prueba"):
            self.assertEqual(self.status(bad), 401, bad)

    def test_unconfigured_key_rejects_everything(self):
        del os.environ["OPTIMUS_API_KEY"]
        self.assertEqual(self.status("Bearer "), 401)
        self.assertEqual(self.status(), 401)

    def test_auth_runs_before_anything_else(self):
        self.assertEqual(self.status(None, period="otro"), 401)
        self.cached.assert_not_called()
        self.assertEqual(self.status(period="otro"), 400)

    def test_sample_data_is_never_served(self):
        self.cached.return_value = {**snapshot(), "source": "demo"}
        self.assertEqual(self.status(), 503)


if __name__ == "__main__":
    unittest.main()
