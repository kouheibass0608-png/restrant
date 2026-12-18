import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tablecheck_watcher.config import ConfigError, load_config

MINIMAL = """
[shop]
slug = "joelrobuchon"
name = "テスト店"

[search]
num_people = [1, 2]
time_ranges = ["17:00-22:00"]

[notify.ntfy]
topic = "my-topic"
"""


class LoadConfigTest(unittest.TestCase):
    def _write(self, content: str) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "config.toml"
        path.write_text(content, encoding="utf-8")
        return path

    def test_load_minimal(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NTFY_TOPIC", None)
            cfg = load_config(self._write(MINIMAL))
        self.assertEqual(cfg.shop_slug, "joelrobuchon")
        self.assertEqual(cfg.party_sizes, [1, 2])
        self.assertEqual(cfg.time_ranges, ["17:00-22:00"])
        self.assertEqual(cfg.ntfy.topic, "my-topic")
        self.assertEqual(cfg.ntfy.server, "https://ntfy.sh")
        self.assertEqual(cfg.days_ahead, 60)

    def test_env_overrides_topic(self):
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "env-topic"}):
            cfg = load_config(self._write(MINIMAL))
        self.assertEqual(cfg.ntfy.topic, "env-topic")

    def test_single_int_num_people_is_accepted(self):
        # 旧来の書き方 (num_people = 2) も引き続き有効
        cfg = load_config(self._write(MINIMAL.replace("num_people = [1, 2]", "num_people = 2")))
        self.assertEqual(cfg.party_sizes, [2])

    def test_num_people_is_deduplicated_and_sorted(self):
        cfg = load_config(self._write(MINIMAL.replace("[1, 2]", "[2, 1, 2]")))
        self.assertEqual(cfg.party_sizes, [1, 2])

    def test_invalid_num_people_raises(self):
        for bad in ("[]", "[0]", '["2"]', "[-1]"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    load_config(self._write(MINIMAL.replace("[1, 2]", bad)))

    def test_invalid_time_range_raises(self):
        bad = MINIMAL.replace('["17:00-22:00"]', '["1700-2200"]')
        with self.assertRaises(ConfigError):
            load_config(self._write(bad))

    def test_missing_file_raises(self):
        with self.assertRaises(ConfigError):
            load_config("/nonexistent/config.toml")

    def test_reserve_page_url(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            cfg = load_config(self._write(MINIMAL))
        self.assertEqual(
            cfg.reserve_page_url,
            "https://www.tablecheck.com/ja/shops/joelrobuchon/reserve",
        )

    def test_booking_mode(self):
        content = MINIMAL.replace(
            'time_ranges = ["17:00-22:00"]',
            'time_ranges = []\ndates = ["2026-12-25"]\n\n[api]\nmode = "booking"',
        )
        cfg = load_config(self._write(content))
        self.assertEqual(cfg.api_mode, "booking")
        self.assertEqual(cfg.booking_api_base_url, "https://production-booking.tablecheck.com/v2")
        self.assertEqual(
            cfg.reserve_page_url, "https://www.tablecheck.com/ja/joelrobuchon/reserve"
        )

    def test_service_category_ids(self):
        content = MINIMAL.replace(
            'time_ranges = ["17:00-22:00"]',
            'time_ranges = []\nservice_category_ids = ["672c84e9b2b57800254295a2"]',
        )
        cfg = load_config(self._write(content))
        self.assertEqual(cfg.service_category_ids, ["672c84e9b2b57800254295a2"])

    def test_booking_mode_requires_explicit_dates(self):
        content = MINIMAL + '\n[api]\nmode = "booking"\n'
        with self.assertRaises(ConfigError):
            load_config(self._write(content))

    def test_unknown_api_mode_raises(self):
        with self.assertRaises(ConfigError):
            load_config(self._write(MINIMAL + '\n[api]\nmode = "graphql"\n'))

    def test_repository_config_is_valid(self):
        # リポジトリの config*.toml がすべて読み込めること
        root = Path(__file__).resolve().parent.parent
        for path in sorted(root.glob("config*.toml")):
            with self.subTest(path=path.name):
                load_config(path)

    def test_months_ahead_end(self):
        cfg = load_config(
            self._write(
                MINIMAL.replace(
                    "num_people = [1, 2]",
                    "months_ahead_end = 3\nnum_people = [1, 2]",
                )
            )
        )
        self.assertEqual(cfg.months_ahead_end, 3)

    def test_invalid_months_ahead_end_raises(self):
        bad = MINIMAL.replace(
            "num_people = [1, 2]", 'months_ahead_end = "3"\nnum_people = [1, 2]'
        )
        with self.assertRaises(ConfigError):
            load_config(self._write(bad))


if __name__ == "__main__":
    unittest.main()
