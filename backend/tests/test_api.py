import os
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from backend import main
from backend.zepp.demo import build_demo_snapshot


def request(ip="10.0.0.1"):
    return SimpleNamespace(headers={}, client=SimpleNamespace(host=ip))


def real_snapshot():
    return {**build_demo_snapshot(), "source": "zepp"}


class Base(unittest.TestCase):
    def setUp(self):
        # entorno vacío: ningún test toca Zepp ni OpenAI reales
        env = mock.patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        main._cache.update(data=None, last_good=None, expires_at=0.0, built_at=float("-inf"))
        main._brief_cache.clear()
        main._auth_failures.clear()

    def configured(self, **kwargs):
        """Simula Zepp configurado y controla _real_snapshot."""
        client = mock.patch.object(main, "_client", return_value=object())
        build = mock.patch.object(main, "_real_snapshot", **kwargs)
        client.start()
        self.addCleanup(client.stop)
        self.addCleanup(build.stop)
        return build.start()

    def expire(self):
        main._cache["expires_at"] = 0.0


class SnapshotCache(Base):
    def test_failure_is_retried_soon_not_after_full_ttl(self):
        self.configured(side_effect=TimeoutError())
        with self.assertLogs(main.logger, "WARNING"):
            snap = main._snapshot_cached()
        self.assertEqual(snap["status"], "offline")
        left = main._cache["expires_at"] - time.monotonic()
        self.assertLessEqual(left, main.FAILURE_TTL)

    def test_last_good_snapshot_survives_a_failure(self):
        good = real_snapshot()
        build = self.configured(side_effect=[good, TimeoutError(), TimeoutError()])
        main._snapshot_cached()
        for _ in range(2):
            self.expire()
            with self.assertLogs(main.logger, "WARNING"):
                snap = main._snapshot_cached()
            self.assertEqual((snap["status"], snap["source"]), ("stale", "zepp"))
        self.assertEqual(build.call_count, 3)

    def test_refresh_is_throttled(self):
        build = self.configured(side_effect=lambda _: real_snapshot())
        main._snapshot_cached()
        main._snapshot_cached(refresh=True)
        self.assertEqual(build.call_count, 1)
        main._cache["built_at"] -= main.REFRESH_MIN_SECONDS
        main._snapshot_cached(refresh=True)
        self.assertEqual(build.call_count, 2)

    def test_concurrent_requests_build_once(self):
        def slow(_):
            time.sleep(0.05)
            return real_snapshot()

        build = self.configured(side_effect=slow)
        threads = [threading.Thread(target=main._snapshot_cached) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(build.call_count, 1)


class FakeZepp:
    def __init__(self):
        self.detail_calls = []

    def band_data(self, from_date, to_date):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return [{"date_time": today, "parsed": {}}]

    def day_detail(self, date):
        self.detail_calls.append(date)
        return [60] * 1440, [1] * 1440

    def events_v2(self, *args):
        return []

    def events_user(self, *args, **kwargs):
        return []

    def sport_history(self):
        return []


class RealSnapshot(Base):
    def test_one_detail_request_per_day(self):
        client = FakeZepp()
        snap = main._real_snapshot(client)
        self.assertEqual(len(client.detail_calls), 2)
        self.assertEqual(len(set(client.detail_calls)), 2)
        self.assertEqual(snap["today"]["activity"]["steps"], 1440)
        self.assertEqual(snap["today"]["heart"]["max"], 60)
        self.assertIsNone(snap["device"]["bandSync"])  # sin dato, no se inventa


class Brief(Base):
    def ask(self, **kwargs):
        return main.daily_brief(request(), x_site_password=None, **kwargs)

    def openai(self, source="openai"):
        patch = mock.patch.object(
            main,
            "_openai_daily_brief",
            side_effect=lambda compact, lang: {"source": source, "lang": lang},
        )
        self.addCleanup(patch.stop)
        return patch.start()

    def test_cached_per_language(self):
        call = self.openai()
        for lang in ("es", "en", "es", "en"):
            self.assertEqual(self.ask(lang=lang)["lang"], lang)
        self.assertEqual(call.call_count, 2)

    def test_failures_are_not_cached(self):
        call = self.openai(source="local-fallback")
        self.ask()
        self.ask()
        self.assertEqual(call.call_count, 2)

    def test_key_follows_morning_metrics_only(self):
        compact = main._compact_snapshot(real_snapshot())
        steps = {**compact, "activity": {**compact["activity"], "steps": 1}}
        readiness = {**compact, "readiness": 1}
        self.assertEqual(main._brief_key(compact), main._brief_key(steps))
        self.assertNotEqual(main._brief_key(compact), main._brief_key(readiness))
        self.assertEqual(len(compact["week"]), 7)

    def test_stress_comes_from_completed_days(self):
        snap = real_snapshot()
        snap["week"][-2]["stressAvg"] = 70
        compact = main._compact_snapshot(snap)
        self.assertEqual(compact["stress_prev_day_avg"], 70)
        self.assertIsNone(compact["week"][-1]["stress_avg"])
        brief = main._local_daily_brief(compact, "es")
        self.assertIn("estrés promedio de ayer 70", brief["summary"])
        self.assertTrue(any("Estrés alto ayer" in w for w in brief["warnings"]))

    def test_no_brief_from_sample_data(self):
        self.configured(side_effect=TimeoutError())
        call = self.openai()
        with self.assertLogs(main.logger, "WARNING"):
            with self.assertRaises(HTTPException) as ctx:
                self.ask()
        self.assertEqual(ctx.exception.status_code, 503)
        call.assert_not_called()

    def test_local_brief_without_data(self):
        from backend.zepp.normalize import build_snapshot

        snap = build_snapshot([{"date_time": "2026-06-25"}], {}, {})
        for lang in ("es", "en"):
            brief = main._local_daily_brief(main._compact_snapshot(snap), lang)
            self.assertNotIn("None", str(brief))
            self.assertEqual(brief["warnings"], [])


class Auth(Base):
    def setUp(self):
        super().setUp()
        os.environ["SITE_PASSWORD"] = "contraseña"

    def status(self, password, ip="10.0.0.1"):
        try:
            main._check_auth(request(ip), password)
        except HTTPException as e:
            return e.status_code
        return 200

    def test_password(self):
        self.assertEqual(self.status("contraseña"), 200)
        self.assertEqual(self.status("otra"), 401)

    def test_lockout_per_ip(self):
        for _ in range(main.AUTH_MAX_FAILURES):
            self.assertEqual(self.status("mala"), 401)
        self.assertEqual(self.status("contraseña"), 429)
        self.assertEqual(self.status("contraseña", ip="10.0.0.2"), 200)

    def test_missing_header_does_not_count(self):
        for _ in range(main.AUTH_MAX_FAILURES * 2):
            self.assertEqual(self.status(None), 401)
        self.assertEqual(self.status("contraseña"), 200)

    def test_forwarded_header_only_trusted_on_vercel(self):
        req = request()
        req.headers = {"x-forwarded-for": "1.2.3.4"}
        self.assertEqual(main._client_ip(req), "10.0.0.1")
        os.environ["VERCEL"] = "1"
        self.assertEqual(main._client_ip(req), "1.2.3.4")


if __name__ == "__main__":
    unittest.main()
