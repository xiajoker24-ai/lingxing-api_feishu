"""每日同步的飞书断线续跑路径。"""

import argparse
import tempfile
import unittest
from datetime import date
from http.client import RemoteDisconnected
from pathlib import Path
from unittest.mock import patch

import run_daily_sync as daily
import sync_lingxing_to_feishu as sync


class _Process:
    def __init__(self, returncode):
        self.returncode = returncode

    def wait(self):
        return self.returncode


class DailySyncRecoveryTests(unittest.TestCase):
    def test_remote_disconnect_is_retryable_after_request_attempts(self):
        with patch.object(sync, "FEISHU_MAX_ATTEMPTS", 2), \
             patch.object(sync, "urlopen", side_effect=RemoteDisconnected("closed")) as request, \
             patch.object(sync.time, "sleep"):
            with self.assertRaises(sync.FeishuTransientError):
                sync.feishu_request("/test")
        self.assertEqual(request.call_count, 2)

    def test_only_failed_group_resumes_with_same_date_and_new_token(self):
        calls = []
        returncodes = {"four-stores": [75, 0], "two-stores": [0]}

        def popen(command, cwd, env):
            group = command[command.index("--store-group") + 1]
            day = command[command.index("--date") + 1]
            calls.append((group, day, env["LINGXING_ACCESS_TOKEN"]))
            return _Process(returncodes[group].pop(0))

        args = argparse.Namespace(
            force=True, dry_run=False, store_group=None,
            date=date(2026, 10, 9), wait_for_lock=False,
        )
        with tempfile.TemporaryDirectory() as tempdir, \
             patch.object(daily, "LOCK_FILE", Path(tempdir) / "lock"), \
             patch.object(daily, "parse_args", return_value=args), \
             patch.object(daily, "load_dotenv"), \
             patch.dict(daily.os.environ, {"LINGXING_APP_ID": "id", "LINGXING_APP_SECRET": "secret"}), \
             patch.object(daily, "get_access_token", side_effect=[
                 {"code": 200, "data": {"access_token": "first"}},
                 {"code": 200, "data": {"access_token": "renewed"}},
             ]), \
             patch.object(daily.subprocess, "Popen", side_effect=popen), \
             patch.object(daily.time, "sleep"):
            self.assertEqual(daily.main(), 0)
        self.assertEqual(calls, [
            ("four-stores", "2026-10-09", "first"),
            ("two-stores", "2026-10-09", "first"),
            ("four-stores", "2026-10-09", "renewed"),
        ])

    def test_successful_daily_run_keeps_original_two_group_flow(self):
        calls = []

        def popen(command, cwd, env):
            calls.append((list(command), cwd, env["LINGXING_ACCESS_TOKEN"]))
            return _Process(0)

        args = argparse.Namespace(
            force=True, dry_run=False, store_group=None,
            date=date(2026, 10, 9), wait_for_lock=False,
        )
        with tempfile.TemporaryDirectory() as tempdir, \
             patch.object(daily, "LOCK_FILE", Path(tempdir) / "lock"), \
             patch.object(daily, "parse_args", return_value=args), \
             patch.object(daily, "load_dotenv"), \
             patch.dict(daily.os.environ, {"LINGXING_APP_ID": "id", "LINGXING_APP_SECRET": "secret"}), \
             patch.object(daily, "get_access_token", return_value={
                 "code": 200, "data": {"access_token": "shared"},
             }) as get_token, \
             patch.object(daily.subprocess, "Popen", side_effect=popen), \
             patch.object(daily.time, "sleep") as sleep:
            self.assertEqual(daily.main(), 0)
        self.assertEqual(get_token.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(len(calls), 2)
        self.assertEqual([
            command[command.index("--store-group") + 1] for command, _, _ in calls
        ], ["four-stores", "two-stores"])
        self.assertTrue(all(
            command[command.index("--date") + 1] == "2026-10-09"
            and "--write-all-sheets" in command
            and Path(command[command.index("--save-report") + 1]).name
                == f"daily-report-{command[command.index('--store-group') + 1]}_2026-10-09.json"
            and token == "shared"
            for command, _, token in calls
        ))


if __name__ == "__main__":
    unittest.main()
