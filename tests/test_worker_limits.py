"""Time and memory limits, crashed-tab recovery and alert baselines. No browser, no network."""

import base64
import contextlib
import io
import json
import os
import signal
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import disney_bot
import monitor
import seed_disney_session

ENV_KEYS = ("DISNEY_POLL_BUDGET_SECS", "DISNEY_PAGE_BUDGET_SECS", "DISNEY_BROWSER_MEM_LIMIT_MB",
            "DISNEY_SEED_FORCE_LOGIN", "DISNEY_AKAMAI_WARMUP_MS")
BROWSER = [
    (100, "/opt/chrome --user-data-dir=/data/browser-profile"),
    (101, "/opt/chrome --type=gpu-process"),
    (102, "/opt/chrome --type=renderer"),
]


def token_cookie(seconds_left):
    exp = int(time.time()) + seconds_left
    enc = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    blob = {"access_token": f"{enc({'alg': 'none'})}.{enc({'exp': exp})}.sig", "refresh_token": ""}
    return {"name": monitor.TOKEN_COOKIE_NAME,
            "value": base64.b64encode(json.dumps(blob).encode()).decode().rstrip("=")}


class LimitsTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        deadline = mock.patch.object(monitor, "_poll_deadline", None)
        deadline.start()
        self.addCleanup(deadline.stop)
        self.out = io.StringIO()
        quiet = contextlib.redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def playwright(self, evaluate=None):
        page = mock.MagicMock()
        page.evaluate.side_effect = evaluate or (lambda *_: {"status": 200, "data": {}})
        context = mock.MagicMock(pages=[page])
        context.cookies.return_value = [token_cookie(3600)]
        playwright = mock.MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        manager = mock.MagicMock()
        manager.__enter__.return_value = playwright
        manager.__exit__.return_value = False
        patcher = mock.patch("playwright.sync_api.sync_playwright", return_value=manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        return playwright, context, page


RESTAURANT = {"name": "Ohana", "facility_id": "90002606", "slug": "ohana", "party_size": 2,
              "dates": [(date.today() + timedelta(days=1)).isoformat()], "meal_periods": ["ALL"]}


class BrowserGuardTest(LimitsTestCase):
    def setUp(self):
        super().setUp()
        self.kills = []
        self.memory_kb = {100: 100_000, 101: 40_000, 102: 260_000}
        for name, fake in (("_browser_processes", lambda: list(BROWSER)),
                           ("_process_memory_kb", lambda pid: self.memory_kb[pid])):
            patcher = mock.patch.object(monitor, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        kill = mock.patch.object(monitor.os, "kill", side_effect=lambda pid, sig: self.kills.append((pid, sig)))
        kill.start()
        self.addCleanup(kill.stop)

    def test_healthy_browser_is_left_alone(self):
        guard = monitor._BrowserGuard("Ohana")
        self.assertFalse(guard.check())
        self.assertEqual((guard.peak_mb, self.kills), (400_000 // 1024, []))

    def test_memory_or_time_breach_kills_only_the_renderer(self):
        self.memory_kb[102] = 2_000_000
        guard = monitor._BrowserGuard("Ohana")
        self.assertTrue(guard.check())
        self.assertIn("MB of memory (limit 1000 MB)", guard.tripped)
        self.memory_kb[102] = 1_000
        guard = monitor._BrowserGuard("Ohana")
        guard.deadline = time.monotonic() - 1
        self.assertTrue(guard.check())
        self.assertEqual(guard.tripped, "ran past the 120s page time limit")
        self.assertEqual(self.kills, [(102, signal.SIGKILL)] * 2)

    def test_closed_browser_is_never_killed_late(self):
        guard = monitor._BrowserGuard("Ohana")
        guard.deadline = time.monotonic() - 1
        guard._stop.set()
        self.assertFalse(guard.check())
        self.assertEqual(self.kills, [])

    def test_caller_still_stuck_after_grace_loses_the_whole_browser_and_its_locks(self):
        with tempfile.TemporaryDirectory() as profile, \
                mock.patch.dict(os.environ, {"DISNEY_BROWSER_PROFILE_DIR": profile}), \
                mock.patch.object(monitor, "_GUARD_INTERVAL_SECS", 0.01), \
                mock.patch.object(monitor, "_GUARD_KILL_GRACE_SECS", 0.01):
            for name in ("SingletonLock", "Cookies"):
                Path(profile, name).touch()
            guard = monitor._BrowserGuard("Ohana")
            guard.deadline = time.monotonic() - 1
            guard.start()
            guard._thread.join(timeout=5)
            self.assertEqual({pid for pid, _sig in self.kills}, {100, 101, 102})
            self.assertEqual(os.listdir(profile), ["Cookies"])

    def test_settings_are_clamped(self):
        os.environ.update(DISNEY_PAGE_BUDGET_SECS="1", DISNEY_BROWSER_MEM_LIMIT_MB="nonsense")
        guard = monitor._BrowserGuard("Ohana")
        self.assertEqual((guard.budget_secs, guard.mem_limit_mb), (30, 1000))


class GuardedChecksTest(LimitsTestCase):
    def test_spent_poll_budget_skips_alert_checks_but_not_calendar_work(self):
        playwright, _context, _page = self.playwright()
        monitor._poll_deadline = time.monotonic() - 1
        with self.assertRaisesRegex(RuntimeError, "time budget is used up"):
            monitor.check_slots_via_playwright(RESTAURANT)
        playwright.chromium.launch_persistent_context.assert_not_called()

        day = RESTAURANT["dates"][0]
        result = monitor.fetch_calendar_availability_via_playwright(
            facility_id="90002606", slug="ohana", party_size=2, start_date=day, end_date=day)
        self.assertEqual(result["status"], 200)
        monitor.extend_poll_budget(60)
        self.assertEqual(monitor.check_slots_via_playwright(RESTAURANT), [])

    def test_stopped_browser_reports_the_limit_and_closes(self):
        guards = []
        real = monitor._BrowserGuard

        def make(*args):
            guards.append(real(*args))
            return guards[-1]

        def stuck(*_):
            guards[-1].tripped = "ran past the 120s page time limit"
            raise Exception("Target crashed")

        _playwright, context, _page = self.playwright(stuck)
        context.close.side_effect = Exception("already closed")
        with mock.patch.object(monitor, "_BrowserGuard", side_effect=make), \
                self.assertRaisesRegex(RuntimeError, "Ohana: browser stopped because it ran past the 120s"):
            monitor.check_slots_via_playwright(RESTAURANT)
        context.close.assert_called_once()
        self.assertFalse(guards[-1]._thread.is_alive())

    def test_bot_check_is_reported_once_and_never_retried(self):
        _playwright, _context, page = self.playwright(lambda *_: {"status": 428, "data": None})
        with self.assertRaisesRegex(RuntimeError, r"HTTP 428 .*Disney bot check") as caught:
            monitor.check_slots_via_playwright(RESTAURANT)
        self.assertEqual((page.goto.call_count, page.evaluate.call_count), (1, 1))
        self.assertEqual(disney_bot._error_category(caught.exception), "akamai")


class PollBaselineTest(LimitsTestCase):
    def test_restaurant_that_fails_after_login_recovery_keeps_its_baseline(self):
        """Otherwise a table that never closed is texted again on the next poll."""
        watch = {"facility_id": "90002606", "date": RESTAURANT["dates"][0], "party_size": 2,
                 "owner_id": "u1", "watch_id": "w1"}
        open_key = disney_bot._watch_open_prefix(watch) + "DINNER|19:00"
        saved = []
        checks = [monitor.DisneyAuthRequired("Disney auth required"), RuntimeError("HTTP 428")]
        with mock.patch.object(disney_bot.storage, "read_json", return_value={}), \
                mock.patch.object(disney_bot.storage, "write_json"), \
                mock.patch.object(disney_bot.watch_store, "load_watches", return_value=[watch]), \
                mock.patch.object(disney_bot.watch_store, "grouped_restaurant_requests",
                                  return_value=[{"name": "Ohana", "watches": [watch]}]), \
                mock.patch.object(disney_bot, "check_slots_for_restaurant", side_effect=checks), \
                mock.patch.object(disney_bot, "attempt_disney_session_recovery", return_value=True), \
                mock.patch.object(disney_bot, "_load_open_keys", return_value={open_key}), \
                mock.patch.object(disney_bot, "_save_open_keys", side_effect=saved.append):
            disney_bot.poll({})
        self.assertEqual(saved, [{open_key}])


class SeederTest(LimitsTestCase):
    def test_crashed_tab_continues_in_a_fresh_one(self):
        dead, fresh = mock.MagicMock(), mock.MagicMock()
        dead.goto.side_effect = Exception("Page.goto: Page crashed")
        dead.context.new_page.return_value = fresh
        self.assertIs(seed_disney_session._goto_with_retries(dead, "https://example.test"), fresh)
        self.assertEqual((dead.goto.call_count, fresh.goto.call_count), (1, 1))

    def test_ordinary_failure_retries_the_same_tab(self):
        page = mock.MagicMock()
        page.is_closed.return_value = False
        page.goto.side_effect = [Exception("net::ERR_HTTP2_PROTOCOL_ERROR"), None]
        self.assertIs(seed_disney_session._goto_with_retries(page, "https://example.test"), page)
        page.context.new_page.assert_not_called()

    def test_session_life_comes_from_the_token_cookie(self):
        context = mock.MagicMock()
        for cookies, low, high in (([token_cookie(3600)], 3590, 3600), ([token_cookie(-5)], 0, 0), ([], 0, 0)):
            context.cookies.return_value = cookies
            self.assertTrue(low <= monitor.disney_session_seconds_left(context) <= high)


if __name__ == "__main__":
    unittest.main()
