import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tablecheck_watcher import watcher
from tablecheck_watcher.config import Config
from tablecheck_watcher.state import load_state
from tablecheck_watcher.tablecheck import TableCheckRateLimitError
from tablecheck_watcher.watcher import (
    JST,
    build_vacancy_message,
    filter_availability,
    format_date_ja,
    format_grid_line,
    heartbeat_due,
    in_time_ranges,
    reserve_url,
    target_dates,
)


class TimeRangeTest(unittest.TestCase):
    def test_empty_ranges_allow_all(self):
        self.assertTrue(in_time_ranges("03:00", []))

    def test_inside_range(self):
        self.assertTrue(in_time_ranges("18:00", ["17:00-22:00"]))

    def test_boundaries_inclusive(self):
        self.assertTrue(in_time_ranges("17:00", ["17:00-22:00"]))
        self.assertTrue(in_time_ranges("22:00", ["17:00-22:00"]))

    def test_outside_range(self):
        self.assertFalse(in_time_ranges("16:30", ["17:00-22:00"]))

    def test_multiple_ranges(self):
        ranges = ["11:00-15:00", "17:00-22:00"]
        self.assertTrue(in_time_ranges("12:00", ranges))
        self.assertTrue(in_time_ranges("19:00", ranges))
        self.assertFalse(in_time_ranges("16:00", ranges))


class TargetDatesTest(unittest.TestCase):
    def test_days_ahead(self):
        cfg = Config(days_ahead=2)
        today = dt.date(2026, 8, 9)
        self.assertEqual(
            target_dates(cfg, today), ["2026-08-09", "2026-08-10", "2026-08-11"]
        )

    def test_explicit_dates_exclude_past(self):
        cfg = Config(dates=["2026-08-01", "2026-09-15"])
        today = dt.date(2026, 8, 9)
        self.assertEqual(target_dates(cfg, today), ["2026-09-15"])

    def test_months_ahead_end_uses_target_month_end(self):
        cfg = Config(days_ahead=1, months_ahead_end=3)
        today = dt.date(2026, 8, 11)
        dates = target_dates(cfg, today)
        self.assertEqual(dates[0], "2026-08-11")
        self.assertEqual(dates[-1], "2026-11-30")

    def test_months_ahead_end_crosses_year(self):
        cfg = Config(months_ahead_end=3)
        dates = target_dates(cfg, dt.date(2026, 11, 20))
        self.assertEqual(dates[-1], "2027-02-28")


class FilterAvailabilityTest(unittest.TestCase):
    def test_filters_by_date_and_time(self):
        cfg = Config(days_ahead=30, time_ranges=["17:00-22:00"])
        today = dt.date(2026, 8, 9)
        avail = {
            "2026-08-15": ["12:00", "18:00"],
            "2026-12-31": ["18:00"],  # days_ahead の範囲外
        }
        self.assertEqual(
            filter_availability(avail, cfg, today), {"2026-08-15": ["18:00"]}
        )

    def test_date_with_no_matching_time_dropped(self):
        cfg = Config(days_ahead=30, time_ranges=["17:00-22:00"])
        today = dt.date(2026, 8, 9)
        self.assertEqual(filter_availability({"2026-08-15": ["12:00"]}, cfg, today), {})


class FormattingTest(unittest.TestCase):
    def test_format_date_ja(self):
        self.assertEqual(format_date_ja("2026-08-09"), "8/9(日)")
        self.assertEqual(format_date_ja("2026-08-15"), "8/15(土)")

    def test_reserve_url_with_slot(self):
        cfg = Config(shop_slug="joelrobuchon", locale="ja")
        url = reserve_url(cfg, 2, "2026-08-15", "18:30")
        self.assertEqual(
            url,
            "https://www.tablecheck.com/ja/shops/joelrobuchon/reserve"
            "?num_people=2&start_date=2026-08-15&start_time=66600",
        )

    def test_reserve_url_for_booking_app_shop(self):
        cfg = Config(shop_slug="blestoncourt-yukawatan", locale="ja", api_mode="booking")
        self.assertEqual(
            reserve_url(cfg, 2, "2026-12-25", "18:00"),
            "https://www.tablecheck.com/ja/blestoncourt-yukawatan/reserve"
            "?num_people=2&start_date=2026-12-25",
        )

    def test_build_vacancy_message_single_size(self):
        cfg = Config(shop_slug="joelrobuchon", shop_name="テスト店", party_sizes=[2])
        title, msg, click = build_vacancy_message(
            {2: {"2026-08-15": ["18:00", "18:30"], "2026-08-16": ["12:00"]}}, cfg
        )
        self.assertIn("テスト店", title)
        self.assertIn("8/15(土) 18:00・18:30", msg)
        self.assertIn("8/16(日) 12:00", msg)
        self.assertIn("2名", msg)
        # 人数が1種類なら見出しは付けない
        self.assertNotIn("【2名】", msg)
        self.assertIn("num_people=2", click)
        self.assertIn("start_date=2026-08-15", click)
        self.assertIn("start_time=64800", click)

    def test_build_vacancy_message_labels_each_party_size(self):
        cfg = Config(shop_name="テスト店", party_sizes=[1, 2])
        _, msg, click = build_vacancy_message(
            {1: {"2026-08-16": ["19:00"]}, 2: {"2026-08-15": ["18:00"]}}, cfg
        )
        # 人数の多い順に並び、リンクは先頭 (2名) の枠を指す
        self.assertLess(msg.index("【2名】"), msg.index("【1名】"))
        self.assertIn("num_people=2", click)
        self.assertIn("start_date=2026-08-15", click)

    def test_build_vacancy_message_links_to_only_available_size(self):
        # 1名だけ空いた場合はリンクも1名になる
        cfg = Config(shop_name="テスト店", party_sizes=[1, 2])
        _, msg, click = build_vacancy_message({1: {"2026-08-16": ["19:00"]}, 2: {}}, cfg)
        self.assertIn("【1名】", msg)
        self.assertNotIn("【2名】", msg)
        self.assertIn("num_people=1", click)

    def test_build_vacancy_message_truncates(self):
        cfg = Config(shop_name="テスト店", party_sizes=[2])
        many = {2: {f"2026-09-{d:02d}": ["18:00"] for d in range(1, 15)}}
        _, msg, _ = build_vacancy_message(many, cfg)
        self.assertIn("…ほか4日にも空きあり", msg)


class HeartbeatDueTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 8, 9, 21, 0, tzinfo=JST)

    def test_recent_check_is_not_due(self):
        last = (self.now - dt.timedelta(days=1)).isoformat()
        self.assertFalse(heartbeat_due(last, self.now))

    def test_old_check_is_due(self):
        last = (self.now - dt.timedelta(days=8)).isoformat()
        self.assertTrue(heartbeat_due(last, self.now))

    def test_exactly_seven_days_is_due(self):
        last = (self.now - dt.timedelta(days=7)).isoformat()
        self.assertTrue(heartbeat_due(last, self.now))

    def test_missing_or_corrupt_timestamp_is_due(self):
        self.assertTrue(heartbeat_due("", self.now))
        self.assertTrue(heartbeat_due("not-a-date", self.now))

    def test_naive_timestamp_is_treated_as_jst(self):
        last = (self.now - dt.timedelta(days=1)).replace(tzinfo=None).isoformat()
        self.assertFalse(heartbeat_due(last, self.now))


class RateLimitTest(unittest.TestCase):
    def test_run_returns_tempfail_and_persists_failure(self):
        cfg = Config(request_interval=0, failure_warning_threshold=12)
        with tempfile.TemporaryDirectory() as d:
            state_path = str(Path(d) / "state.json")
            with mock.patch(
                "tablecheck_watcher.watcher.TableCheckClient.fetch_availability",
                side_effect=TableCheckRateLimitError("HTTP 429"),
            ):
                result = watcher.run(cfg, state_path)

            self.assertEqual(result, watcher.RATE_LIMIT_EXIT_CODE)
            state = load_state(state_path)
            self.assertIsNotNone(state)
            self.assertEqual(state.consecutive_failures, 1)


class SlotGridTest(unittest.TestCase):
    def test_format_grid_line_marks_open_and_full(self):
        line = format_grid_line("2026-12-25", {"12:00": False, "18:00": True})
        self.assertEqual(line, "12/25(金): 12:00× 18:00○")

    def test_format_grid_line_warns_when_no_web_slots(self):
        self.assertIn("Web予約の枠がありません", format_grid_line("2026-12-25", {}))

    def test_print_slot_grid_fetches_once_per_week_and_size(self):
        cfg = Config(dates=["2026-12-25", "2026-12-26"], party_sizes=[2], request_interval=0)
        client = mock.Mock()
        client.fetch_grid.return_value = {
            "2026-12-25": {"18:00": False},
            "2026-12-26": {"18:00": True},
        }
        with mock.patch("builtins.print") as printed:
            watcher.print_slot_grid(client, cfg, ["2026-12-25", "2026-12-26"])
        client.fetch_grid.assert_called_once_with("2026-12-25", 2)
        output = "\n".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("2名 12/25(金): 18:00×", output)
        self.assertIn("2名 12/26(土): 18:00○", output)

    def test_print_slot_grid_skips_wide_ranges(self):
        cfg = Config(dates=[], request_interval=0)
        client = mock.Mock()
        watcher.print_slot_grid(client, cfg, ["2026-12-25"])
        client.fetch_grid.assert_not_called()


if __name__ == "__main__":
    unittest.main()
