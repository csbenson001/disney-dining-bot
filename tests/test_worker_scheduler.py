"""Deterministic scheduling checks; every provider and alert callback is fake."""

import unittest
from unittest.mock import patch

import disney_bot


class WorkerSchedulerTest(unittest.TestCase):
    def run_scheduler(self, *, duration=601, alert_duration=0, calendar_duration=0, calendar_results=None):
        now = [0.0]
        events = []
        active = []
        results = iter(calendar_results or [])

        def alert(config):
            self.assertFalse(active)
            active.append("alert")
            events.append(("alert", now[0]))
            now[0] += alert_duration
            active.pop()

        def calendar():
            self.assertFalse(active)
            active.append("calendar")
            events.append(("calendar", now[0]))
            now[0] += calendar_duration
            active.pop()
            return next(results, None)

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            now[0] += seconds
            if now[0] >= duration:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            disney_bot.run_continuous(
                {"polling_interval_minutes": 10}, clock=lambda: now[0], sleep=sleep,
                alert_poll=alert, calendar_poll=calendar,
            )
        return events

    def test_calendar_runs_every_fifteen_seconds_between_ten_minute_alerts(self):
        events = self.run_scheduler()
        self.assertEqual([at for kind, at in events if kind == "alert"], [0, 600])
        self.assertEqual([at for kind, at in events if kind == "calendar"], list(range(0, 601, 15)))

    def test_slow_callbacks_remain_serial_and_missed_ticks_do_not_burst(self):
        events = self.run_scheduler(duration=150, calendar_duration=31)
        self.assertEqual(events, [("alert", 0), ("calendar", 0), ("calendar", 46), ("calendar", 92), ("calendar", 138)])

    def test_long_alert_can_delay_calendar_beyond_the_target(self):
        events = self.run_scheduler(duration=131, alert_duration=130)
        self.assertEqual(events[:2], [("alert", 0), ("calendar", 130)])

    def test_alert_interval_is_measured_after_alert_completion(self):
        events = self.run_scheduler(duration=620, alert_duration=7)
        self.assertEqual([at for kind, at in events if kind == "alert"], [0, 607])

    def test_once_runs_one_alert_and_calendar_cycle_without_daemon(self):
        with patch.object(disney_bot.sys, "argv", ["disney_bot.py", "--once"]), \
             patch.object(disney_bot, "load_config", return_value={"polling_interval_minutes": 10}), \
             patch.object(disney_bot, "poll_cycle") as cycle, \
             patch.object(disney_bot, "run_continuous") as daemon:
            disney_bot.main()
        cycle.assert_called_once_with({"polling_interval_minutes": 10})
        daemon.assert_not_called()

    def test_auth_and_throttle_backoff_preserve_alert_cadence(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                events = self.run_scheduler(calendar_results=[{"status": "failed", "provider_status": status}] * 3)
                self.assertEqual([at for kind, at in events if kind == "calendar"], [0, 300, 600])
                self.assertEqual([at for kind, at in events if kind == "alert"], [0, 600])

    def test_timeout_and_network_backoff_are_calendar_only(self):
        for outcome in ("timeout", "network_error", "provider_exception"):
            with self.subTest(outcome=outcome):
                events = self.run_scheduler(duration=121, calendar_results=[{"status": "failed", "provider_outcome": outcome}] * 3)
                self.assertEqual([at for kind, at in events if kind == "calendar"], [0, 60, 120])

    def test_consecutive_failures_back_off_and_success_restores_normal_cadence(self):
        events = self.run_scheduler(duration=121, calendar_results=[{"status": "failed"}] * 3 + [{"status": "complete"}])
        self.assertEqual([at for kind, at in events if kind == "calendar"], [0, 15, 30, 90, 105, 120])


if __name__ == "__main__":
    unittest.main()
