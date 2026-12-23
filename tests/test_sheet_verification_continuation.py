"""页签回读失败后继续同步，并如实通知接收人。"""

from __future__ import annotations

import argparse
import copy
import json
import unittest
from contextlib import ExitStack
from datetime import date
from unittest.mock import patch

import sync_lingxing_to_feishu as sync


class SheetVerificationContinuationTests(unittest.TestCase):
    def test_failed_readback_does_not_stop_next_sheet_or_mark_it_complete(self) -> None:
        report_day = date(2026, 10, 15)
        args = argparse.Namespace(
            date=report_day, store_group="two-stores", receiver_env=None,
            prepared_block=False, write_all_sheets=True, report_file=None,
            save_report=None, spreadsheet_url=None, sheet_id=None,
            sheet_offset=0, sheet_limit=None, match_file=None, scan_output=None,
            scan_all_sheets=False, dry_run=False, no_notify=False,
            notification_count=None,
        )
        report = [
            {"广告活动": "活动A", "点击": 1, "出单": 1, "ACOS": 0.2,
             "超预算时间": "11:30", "当天花费": 10.0, "当天日期": report_day.isoformat()},
            {"广告活动": "活动B", "点击": 2, "出单": 1, "ACOS": 0.3,
             "超预算时间": "", "当天花费": 2.0, "当天日期": report_day.isoformat()},
        ]
        state = {
            "store_group": "two-stores", "report_day": report_day.isoformat(),
            "spreadsheet_token": "spreadsheet", "completed_sheets": {},
            "notification_sent": False,
        }
        checked: list[str] = []
        notices: list[dict] = []

        def sheet_values(_token, _spreadsheet, sheet_id, *_args, **_kwargs):
            values = [[] for _ in range(100)]
            values[0] = [sheet_id]
            anchor, name = (62, "活动A") if sheet_id == "sheet-a" else (18, "活动B")
            values[anchor] = [name, "预算"]
            values[anchor + 4] = [None, "预算烧完时间"]
            return values

        def find_activity_rows(values, _names, *_args, **_kwargs):
            return {"活动A": 63} if values[0][0] == "sheet-a" else {"活动B": 19}

        def verify(_token, _spreadsheet, sheet_id, *_args):
            checked.append(sheet_id)
            if sheet_id == "sheet-a":
                raise sync.FeishuApiError("飞书接口返回错误：code=95201")

        def save_checkpoint(updated):
            snapshot = copy.deepcopy(updated)
            state.clear()
            state.update(snapshot)

        required_env = {
            "LINGXING_APP_ID": "id", "LINGXING_APP_SECRET": "secret",
            "FEISHU_APP_ID": "id", "FEISHU_APP_SECRET": "secret",
            "FEISHU_RECEIVER_PHONE1": "phone",
            "FEISHU_SPREADSHEET_URL_TWO_STORES": "https://example.feishu.cn/sheets/test",
        }
        patches = [
            patch.object(sync, "parse_args", return_value=args),
            patch.object(sync, "load_dotenv"),
            patch.dict(sync.os.environ, required_env),
            patch.object(sync, "LingxingClient"),
            patch.object(sync, "collect_daily_report", return_value=report),
            patch.object(sync, "get_tenant_access_token", return_value="tenant-token"),
            patch.object(sync, "parse_spreadsheet_url", return_value=("spreadsheet", None)),
            patch.object(sync, "list_sheet_metadata", return_value=[
                {"sheetId": "sheet-a", "title": "小温显包UK"},
                {"sheetId": "hidden-sheet", "title": "隐藏历史页签"},
                {"sheetId": "sheet-b", "title": "后续页签"},
            ]),
            patch.object(sync, "get_sheet_metadata", side_effect=lambda _t, _b, sid: {
                "hidden": sid == "hidden-sheet",
                "grid_properties": {"row_count": 100, "column_count": 20},
            }),
            patch.object(sync, "sheet_values", side_effect=sheet_values),
            patch.object(sync, "find_activity_rows", side_effect=find_activity_rows),
            patch.object(sync, "get_sheet_grid_size", return_value=(100, 20)),
            patch.object(sync, "find_rightmost_prepared_block", return_value=(0, 5, date(2026, 10, 14))),
            patch.object(sync, "update_values"),
            patch.object(sync, "copy_block_format"),
            patch.object(sync, "set_count_integer_style"),
            patch.object(sync, "set_acos_percentage_style"),
            patch.object(sync, "write_budget_cells"),
            patch.object(sync, "verify_sheet_metrics", side_effect=verify),
            patch.object(sync, "load_checkpoint", return_value=state),
            patch.object(sync, "save_checkpoint", side_effect=save_checkpoint),
            patch.object(sync, "resolve_open_id", return_value="open-id"),
            patch.object(sync, "send_notification", side_effect=lambda *a, **kw: notices.append(kw)),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            self.assertEqual(sync.main(), 1)

        self.assertEqual(checked, ["sheet-a", "sheet-b"])
        self.assertEqual(set(state["completed_sheets"]), {"sheet-b"})
        self.assertFalse(state["notification_sent"])
        self.assertEqual(notices[0]["verification_failures"][0][0], "小温显包UK")
        self.assertEqual(notices[0]["verification_failures"][0][1], "F:J")

    def test_notification_names_failed_sheet_and_asks_for_review(self) -> None:
        captured: dict = {}

        def fake_request(_path, _method, payload, _token):
            captured.update(payload)
            return {"code": 0}

        with patch.object(sync, "feishu_request", side_effect=fake_request):
            sync.send_notification(
                "token", "open-id", date(2026, 10, 15), "https://sheet.example", 2,
                verification_failures=[("小温显包UK", "ARI:ARM", "code=95201")],
            )
        message = json.loads(captured["content"])["text"]
        self.assertIn("部分同步", message)
        self.assertIn("小温显包UK（ARI:ARM）", message)
        self.assertIn("写入结果未确认，请重点检查", message)
        self.assertIn("code=95201", message)


if __name__ == "__main__":
    unittest.main()
