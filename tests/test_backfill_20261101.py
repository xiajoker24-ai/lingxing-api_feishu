import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import backfill_20261101 as backfill


class BackfillTests(unittest.TestCase):
    def headers(self, dates):
        top = ["活动", "项目"]
        labels = ["", ""]
        for day in dates:
            top.extend([day, "", "", "", ""])
            labels.extend(backfill.sync.METRIC_HEADERS)
        return [top, labels]

    def test_uses_rightmost_block_even_if_older_or_not_copied(self):
        values = self.headers(["2026/11/02", "2026/10/30"])
        self.assertEqual(backfill.rightmost_block(values, backfill.REPORT_DAY), (0, 7, date(2026, 10, 30)))
        with self.assertRaises(backfill.sync.FeishuApiError):
            backfill.sync.find_rightmost_prepared_block(values, backfill.REPORT_DAY)

    def test_accepts_single_block_or_blank_date_without_inserting_columns(self):
        self.assertEqual(backfill.rightmost_block(self.headers([""]), backfill.REPORT_DAY), (0, 2, None))
        self.assertEqual(backfill.rightmost_block(self.headers(["2026/11/01"]), backfill.REPORT_DAY),
                         (0, 2, backfill.REPORT_DAY))

    def test_rejects_missing_metric_headers(self):
        with self.assertRaises(backfill.sync.FeishuApiError):
            backfill.rightmost_block([["2026/11/01"], [1, 2, 3, 4, 5]], backfill.REPORT_DAY)

    def test_broken_last_block_never_falls_back_to_overwrite_earlier_data(self):
        for with_date in (False, True):
            values = self.headers(["2026/10/31", "2026/11/02" if with_date else ""])
            values[1][-1] = "无效标题"
            with self.assertRaises(backfill.sync.FeishuApiError):
                backfill.rightmost_block(values, backfill.REPORT_DAY)

    def test_worker_reuses_business_logic_and_restores_normal_protection(self):
        original = backfill.sync.find_rightmost_prepared_block
        argv = sys.argv
        checkpoint = backfill.sync.checkpoint_file

        def fake_main():
            self.assertEqual(sys.argv[sys.argv.index("--date") + 1], "2026-11-01")
            self.assertIn("--no-notify", sys.argv)
            self.assertIn("--dry-run", sys.argv)
            self.assertIn("--report-file", sys.argv)
            self.assertIs(backfill.sync.find_rightmost_prepared_block, backfill.rightmost_block)
            self.assertIn("backfill-20261101", str(backfill.sync.checkpoint_file("two-stores", backfill.REPORT_DAY, "book")))
            return 0

        with patch.object(backfill, "report_file", return_value=Path("cached.json")), \
             patch.object(backfill.sync, "main", side_effect=fake_main):
            self.assertEqual(backfill.worker("two-stores", dry_run=True), 0)
        self.assertIs(backfill.sync.find_rightmost_prepared_block, original)
        self.assertIs(backfill.sync.checkpoint_file, checkpoint)
        self.assertIs(sys.argv, argv)

    def test_prefers_daily_snapshot_and_keeps_checkpoints_separate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            state.mkdir()
            daily = state / "daily-report-two-stores_2026-11-01.json"
            daily.touch()
            other = state / "backfill-20261101"
            other.mkdir()
            cached = other / "report-two-stores.json"
            cached.touch()
            with patch.object(backfill, "ROOT", root), patch.object(backfill, "STATE_DIR", other):
                self.assertEqual(backfill.report_file("two-stores"), daily)
                daily.unlink()
                self.assertEqual(backfill.report_file("two-stores"), cached)
                self.assertNotEqual(backfill.backfill_checkpoint("two-stores", backfill.REPORT_DAY, "book"),
                                    backfill.sync.checkpoint_file("two-stores", backfill.REPORT_DAY, "book"))


if __name__ == "__main__":
    unittest.main()
