from __future__ import annotations

import json
import unittest
from datetime import date
from unittest.mock import patch

from get_sp_campaigns_7d import collect_report
from sync_lingxing_to_feishu import send_notification, stopped_campaigns_to_notify


class FakeLingxingClient:
    """仅模拟本逻辑需要的领星分页响应。"""

    def __init__(self, report_days: set[str]) -> None:
        self.report_days = report_days

    def request(self, path: str, method: str = "GET", payload: dict | None = None) -> dict:
        payload = payload or {}
        if path == "/basicOpen/baseData/account/list":
            return {"data": [{"sid": 1, "status": 1, "country_code": "US", "name": "店铺A"}], "total": 1}
        if path == "/pb/openapi/newad/portfolios":
            return {"data": []}
        if path == "/pb/openapi/newad/spCampaigns":
            # 已停用活动也必须由活动接口返回，才能使用其窗口内的历史日报。
            return {"data": [{"campaign_id": 101, "name": "A活动", "state": "paused"}]}
        if path in {"/pb/openapi/newad/hsaCampaigns", "/pb/openapi/newad/sdCampaigns"}:
            return {"data": []}
        if path == "/pb/openapi/newad/spCampaignReports":
            if payload["report_date"] in self.report_days:
                return {"data": [{"campaign_id": 101, "clicks": 1, "orders": 1, "cost": 2, "sales": 10}], "total": 1}
            return {"data": [], "total": 0}
        raise AssertionError(f"unexpected request: {path} {payload}")


class InactiveCampaignSyncTests(unittest.TestCase):
    def test_stopped_campaign_is_written_and_reported_for_first_six_missing_days(self) -> None:
        # A 在 9/1 停用，9/1 无日报；截至 9/6 的窗口仍包含 8/31 的日报。
        client = FakeLingxingClient({"2026-08-31"})
        missing: list[dict] = []

        rows, start, end = collect_report(
            client, {1}, {"US"}, date(2026, 9, 6), missing_report_campaigns=missing,
        )

        self.assertEqual((start, end), (date(2026, 8, 31), date(2026, 9, 6)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["广告活动"], "A活动")
        self.assertEqual(rows[0]["点击"], 1)
        self.assertEqual(missing[0]["无数据天数"], 6)
        self.assertEqual(stopped_campaigns_to_notify(missing), missing)

    def test_stopped_campaign_is_excluded_and_not_reported_after_seven_empty_report_days(self) -> None:
        # 截至 9/7 的窗口是 9/1–9/7，已没有 A 的任何日报。
        client = FakeLingxingClient(set())
        missing: list[dict] = []

        rows, _, _ = collect_report(
            client, {1}, {"US"}, date(2026, 9, 7), missing_report_campaigns=missing,
        )

        self.assertEqual(rows, [])
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["广告活动"], "A活动")
        self.assertEqual(missing[0]["无数据天数"], 7)
        self.assertEqual(stopped_campaigns_to_notify(missing), [])

    def test_notification_mentions_campaign_and_missing_day_count(self) -> None:
        captured: dict = {}

        def fake_feishu_request(path: str, method: str, payload: dict, token: str) -> dict:
            captured.update(payload)
            return {"code": 0}

        with patch("sync_lingxing_to_feishu.feishu_request", side_effect=fake_feishu_request):
            send_notification(
                "token", "open-id", date(2026, 9, 7), "https://sheet.example", 0,
                stopped_campaigns=[{
                    "店铺": "店铺A", "广告活动": "A活动", "无数据天数": 6,
                }],
            )

        message = json.loads(captured["content"])["text"]
        self.assertIn("A活动：已停用6天", message)
        self.assertIn("连续未查询到日报", message)


if __name__ == "__main__":
    unittest.main()
