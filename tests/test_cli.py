import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from tablecheck_watcher.__main__ import main

CONFIG = """
[shop]
slug = "blestoncourt-yukawatan"

[search]
num_people = [2]
dates = {dates}
"""


class HasTargetsTest(unittest.TestCase):
    def _run(self, dates: str) -> str:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "config.toml"
        path.write_text(CONFIG.format(dates=dates), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["has-targets", "--config", str(path)]), 0)
        return out.getvalue().strip()

    def test_true_while_a_target_date_remains(self):
        self.assertEqual(self._run('["2020-01-01", "2099-12-25"]'), "true")

    def test_false_after_all_target_dates_passed(self):
        self.assertEqual(self._run('["2020-12-25"]'), "false")

    def test_true_when_watching_every_day(self):
        self.assertEqual(self._run("[]"), "true")


if __name__ == "__main__":
    unittest.main()
