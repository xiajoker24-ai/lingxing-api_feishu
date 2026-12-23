import argparse
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backfill_two_stores_20261106_20261109 as backfill


class FourDayBackfillTests(unittest.TestCase):
    def headers(self, count=6):
        top, labels = ["活动", "项目"], ["", ""]
        for i in range(count):
            top.extend([f"2026/12/{20-i}", "", "", "", ""])
            labels.extend(backfill.sync.METRIC_HEADERS)
        return [top, labels]

    def test_maps_four_days_left_to_right_in_last_twenty_columns(self):
        values = self.headers()
        for i, day in enumerate(backfill.DAYS):
            r, col, old = backfill.select_block(values, day)
            self.assertEqual((r, col), (0, 12 + 5 * i))
            # 模拟前一天已经写过日期，后续日期仍必须写自己的五列。
            values[r][col] = day.isoformat()
        self.assertEqual(values[0][2], "2026/12/20")
        self.assertEqual(values[0][7], "2026/12/19")

    def test_accepts_blank_or_unrelated_dates_without_copy_check(self):
        values = self.headers(4)
        values[0] = [None] * len(values[0])
        self.assertEqual(backfill.select_block(values, backfill.DAYS[0]), (0, 2, None))
        self.assertEqual(backfill.select_block(values, backfill.DAYS[-1]), (0, 17, None))

    def test_rejects_short_missing_or_broken_last_twenty_columns(self):
        cases = [self.headers(3), self.headers(), self.headers()]
        cases[1][1][17] = "断开的区块"
        cases[2][1][-1] = "断开的末尾区块"
        for values in cases:
            with self.subTest(values=values), self.assertRaises(backfill.sync.FeishuApiError):
                backfill.select_block(values, backfill.DAYS[0])

    def test_rejects_date_outside_fixed_range(self):
        from datetime import date
        with self.assertRaises(backfill.sync.FeishuApiError):
            backfill.select_block(self.headers(), date(2026, 11, 10))

    def test_snapshot_prefers_same_date_two_store_daily_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            state.mkdir()
            cached = state / "range"
            cached.mkdir()
            day = backfill.DAYS[0]
            daily = state / f"daily-report-two-stores_{day}.json"
            daily.touch()
            own = cached / f"report-{day}.json"
            own.touch()
            with patch.object(backfill, "ROOT", root), patch.object(backfill, "STATE_DIR", cached):
                self.assertEqual(backfill.report_file(day), daily)
                daily.unlink()
                self.assertEqual(backfill.report_file(day), own)
                self.assertNotEqual(backfill.checkpoint_file(backfill.GROUP, day, "book"),
                                    backfill.sync.checkpoint_file(backfill.GROUP, day, "book"))

    def test_worker_uses_two_store_logic_and_restores_daily_protection_on_error(self):
        finder, checkpoint, argv = backfill.sync.find_rightmost_prepared_block, backfill.sync.checkpoint_file, sys.argv

        def fake_main():
            self.assertEqual(sys.argv[sys.argv.index("--store-group") + 1], "two-stores")
            self.assertEqual(sys.argv[sys.argv.index("--date") + 1], "2026-11-08")
            self.assertIn("--report-file", sys.argv)
            self.assertIn("--no-notify", sys.argv)
            self.assertIn("--dry-run", sys.argv)
            self.assertIs(backfill.sync.find_rightmost_prepared_block, backfill.select_block)
            raise RuntimeError("模拟业务失败")

        with patch.object(backfill, "report_file", return_value=Path("cached.json")), \
             patch.object(backfill.sync, "main", side_effect=fake_main):
            with self.assertRaises(RuntimeError):
                backfill.worker(backfill.DAYS[2], dry_run=True)
        self.assertIs(backfill.sync.find_rightmost_prepared_block, finder)
        self.assertIs(backfill.sync.checkpoint_file, checkpoint)
        self.assertIs(sys.argv, argv)

    def test_parent_runs_all_four_dates_even_after_one_failure(self):
        calls = []

        class Process:
            def __init__(self, code): self.code = code
            def wait(self): return self.code
            def poll(self): return self.code

        def popen(command, **kwargs):
            day = command[command.index("--_worker") + 1]
            calls.append(day)
            self.assertIn("--dry-run", command)
            return Process(1 if day == "2026-11-07" else 0)

        with tempfile.TemporaryDirectory() as temp, \
             patch.object(backfill, "ROOT", Path(temp)), \
             patch.object(backfill, "report_file", return_value=Path("cached.json")), \
             patch.object(backfill, "load_dotenv"), \
             patch.object(backfill, "get_access_token") as token, \
             patch.object(backfill.subprocess, "Popen", side_effect=popen), \
             patch.object(sys, "argv", ["script", "--dry-run"]):
            self.assertEqual(backfill.main(), 1)
            token.assert_not_called()
        self.assertEqual(calls, [day.isoformat() for day in backfill.DAYS])


if __name__ == "__main__":
    unittest.main()
