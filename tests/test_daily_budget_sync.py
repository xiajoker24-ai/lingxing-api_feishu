"""单日超预算/花费与七日指标分离、预算标签行及 15:00 着色边界。"""

import unittest
from datetime import date
from unittest.mock import patch

import get_sp_campaigns_7d as reports
import sync_lingxing_to_feishu as sync


class BudgetReportClient:
    def __init__(self, last_budget_at="2026-10-22 11:30:59"):
        self.last_budget_at = last_budget_at

    def request(self, path, method="GET", payload=None):
        if path == "/basicOpen/baseData/account/list":
            return {"data": [{"sid": 1, "status": 1, "country_code": "US", "name": "测试"}]}
        if path.endswith("/portfolios"):
            return {"data": []}
        if path.endswith(("/spCampaigns", "/hsaCampaigns", "/sdCampaigns")):
            return {"data": [{"campaign_id": 1, "name": path, "lastOverBudgetAt": self.last_budget_at}]}
        if path.endswith("CampaignReports"):
            # 一天两条记录，既验证单日累加，也防止误用七天总花费。
            return {"data": [
                {"campaign_id": 1, "cost": 2.5, "sales": 10, "clicks": 2, "orders": 1},
                {"campaign_id": 1, "cost": 1.25, "sales": 5, "clicks": 1, "orders": 0},
            ]}
        raise AssertionError(path)


class DailyBudgetTests(unittest.TestCase):
    def test_only_report_date_budget_time_is_used(self):
        day = date(2026, 10, 22)
        for raw, expected in [
            (None, ""), ("", ""), ("  ", ""),
            ("2026-10-21 11:30:00", ""),
            ("2026-10-23 11:30:00", ""),
            ("2026-10-22 11:30:59", "11:30"),
            ("2026-10-22 00:00:00", ""),
            ("2026-10-22 04:59:59", ""),
            ("2026-10-22 05:00:00", ""),
            ("2026-10-22 06:59:59", ""),
            ("2026-10-22 07:00:00", "07:00"),
            ("2026-10-22 23:59:59", "23:59"),
            ("2026-10-23 00:00:00", ""),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(reports.budget_time_for_day(raw, day), expected)
        with self.assertRaises(reports.LingxingApiError):
            reports.budget_time_for_day("not-a-date", day)

    def test_split_day_spending_uses_later_session_or_full_day_cost_for_all_ad_types(self):
        day = date(2026, 10, 22)
        for events, expected in [
            ([], 3.75),
            (["00:00:00"], 3.75),
            (["04:59:59"], 3.75),
            (["05:00:00"], 3.75),
            (["06:59:59"], 3.75),
            (["07:00:00"], "07:00"),
            (["23:59:59"], "23:59"),
            (["06:30:00", "13:44:34"], "13:44"),
            (["04:30:00", "06:59:59"], 3.75),
        ]:
            with self.subTest(events=events):
                # 活动接口只提供最近一次时间，两个时段都超预算时返回后一次。
                raw = f"{day} {max(events)}" if events else None
                rows = sync.collect_daily_report(BudgetReportClient(raw), {1}, day, {"US"})
                self.assertEqual({r["广告类型"] for r in rows}, {"SP", "SB", "SD"})
                for row in rows:
                    self.assertEqual(sync.budget_cell_value(row)[0], expected)
                    self.assertEqual(row["当天花费"], 3.75)
                    self.assertEqual(row["超预算时间原始值"], raw)

    def test_old_snapshot_early_time_writes_cost_resets_red_and_verifies_cost(self):
        row = {"广告活动": "活动A", "点击": 19, "出单": 3, "ACOS": 0.4187,
               "超预算时间": "06:59", "当天花费": 3.75, "当天日期": "2026-10-22"}
        mappings = [(row, {"row": 4, "budget_row": 7})]
        sync.validate_budget_report([row], date(2026, 10, 22))
        with patch.object(sync, "feishu_request", return_value={}) as request:
            sync.write_budget_cells("token", "book", "sheet", 102, mappings)
        self.assertEqual(request.call_args_list[0].args[2]["data"], [{
            "ranges": ["sheet!CY7:CY7"],
            "style": {"formatter": "#,##0.00", "backColor": "#FFFFFF"},
        }])
        self.assertEqual(request.call_args_list[1].args[2]["valueRanges"], [
            {"range": "sheet!CY7:CY7", "values": [[3.75]]},
        ])
        values = [["", "", 19, 3, .4187], [], [], [3.75]]
        with patch.object(sync, "feishu_request", return_value={"data": {"valueRange": {"values": values}}}):
            sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)
            values[-1] = ["06:59"]
            with self.assertRaises(sync.FeishuApiError):
                sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)

    def test_seven_oclock_is_red_fifteen_oclock_is_white(self):
        self.assertEqual(sync.budget_cell_value({"超预算时间": "06:59", "当天花费": 7.47}),
                         (7.47, False, False))
        self.assertEqual(sync.budget_cell_value({"超预算时间": "07:00", "当天花费": 7.47}),
                         ("07:00", True, True))
        self.assertEqual(sync.budget_cell_value({"超预算时间": "14:59", "当天花费": 7.47}),
                         ("14:59", True, True))
        self.assertEqual(sync.budget_cell_value({"超预算时间": "15:00", "当天花费": 7.47}),
                         ("15:00", True, False))

    def test_all_ad_types_keep_single_day_cost_separate_from_seven_day_metrics(self):
        rows, _, _ = reports.collect_report(BudgetReportClient(), {1}, {"US"}, date(2026, 10, 22))
        self.assertEqual({r["广告类型"] for r in rows}, {"SP", "SB", "SD"})
        for row in rows:
            self.assertEqual(row["超预算时间"], "11:30")
            self.assertEqual(row["当天花费"], 3.75)
            self.assertEqual(row["花费"], 26.25)
            self.assertEqual(row["点击"], 21)
            self.assertEqual(row["当天日期"], "2026-10-22")

    def test_daily_report_retains_budget_fields(self):
        rows = sync.collect_daily_report(BudgetReportClient(), {1}, date(2026, 10, 22), {"US"})
        self.assertEqual(rows[0]["超预算时间"], "11:30")
        self.assertEqual(rows[0]["当天花费"], 3.75)
        self.assertEqual(rows[0]["店铺ID"], 1)
        self.assertEqual(rows[0]["超预算时间原始值"], "2026-10-22 11:30:59")
        sync.validate_budget_report(rows, date(2026, 10, 22))
        with self.assertRaises(sync.FeishuApiError):
            sync.validate_budget_report(rows, date(2026, 10, 21))
        with self.assertRaises(sync.FeishuApiError):
            sync.validate_budget_report([{"花费": 26.25}], date(2026, 10, 22))

    def test_missing_day_cost_is_zero_even_if_seven_day_cost_is_nonzero(self):
        client = BudgetReportClient()
        original = client.request

        def request(path, method="GET", payload=None):
            if path.endswith("CampaignReports") and payload["report_date"] == "2026-10-22":
                return {"data": []}
            result = original(path, method, payload)
            if path.endswith("Campaigns"):
                result["data"][0]["lastOverBudgetAt"] = "2026-10-21 11:30:00"
            return result

        client.request = request
        rows, _, _ = reports.collect_report(client, {1}, {"US"}, date(2026, 10, 22))
        for row in rows:
            self.assertEqual(row["超预算时间"], "")
            self.assertEqual(row["当天花费"], 0)
            self.assertGreater(row["花费"], 0)

    def test_fifth_row_only_and_red_boundary_and_copied_red_is_reset(self):
        mappings = [
            ({"超预算时间": time, "当天花费": cost}, {"row": row, "budget_row": row + 3})
            for time, cost, row in [
                ("11:30", 10, 4), ("14:59", 10, 9),
                ("15:00", 10, 14), ("16:30", 10, 19), ("", 3.75, 24),
            ]
        ]
        with patch.object(sync, "feishu_request", return_value={}) as request:
            sync.write_budget_cells("token", "book", "sheet", 102, mappings)
        styles = request.call_args_list[0].args[2]["data"]
        by_cell = {r: item["style"] for item in styles for r in item["ranges"]}
        self.assertEqual(by_cell["sheet!CY7:CY7"]["backColor"], "#FF0000")
        self.assertEqual(by_cell["sheet!CY12:CY12"]["backColor"], "#FF0000")
        self.assertEqual(by_cell["sheet!CY17:CY17"]["backColor"], "#FFFFFF")
        self.assertEqual(by_cell["sheet!CY22:CY22"]["backColor"], "#FFFFFF")
        self.assertEqual(by_cell["sheet!CY7:CY7"]["formatter"], "@")
        self.assertEqual(by_cell["sheet!CY27:CY27"], {"formatter": "#,##0.00", "backColor": "#FFFFFF"})
        values = request.call_args_list[1].args[2]["valueRanges"]
        self.assertEqual(values[0], {"range": "sheet!CY7:CY7", "values": [["11:30"]]})
        self.assertEqual(values[-1], {"range": "sheet!CY27:CY27", "values": [[3.75]]})

    def test_missing_prepared_copy_reports_columns_without_accepting_history(self):
        headers = [["2026/10/20", None, None, None, None, "2026/10/21"]]
        with self.assertRaisesRegex(sync.FeishuApiError, r"F:J.*2026-10-21.*A:E.*2026-10-20"):
            sync.find_rightmost_prepared_block(headers, date(2026, 10, 22))
        # 人工复制后保留相同旧日期，或中断后已写目标日期，均允许安全重跑。
        for copied_date in ("2026/10/21", "2026/10/22"):
            headers[0] = headers[0][:6] + [None] * 4 + [copied_date]
            self.assertEqual(
                sync.find_rightmost_prepared_block(headers, date(2026, 10, 22))[1], 10,
            )

    def test_readback_detects_budget_mismatch_even_when_seven_day_metrics_match(self):
        row = {"广告活动": "活动A", "点击": 19, "出单": 3, "ACOS": 0.4187,
               "超预算时间": "11:30", "当天花费": 10}
        mappings = [(row, {"row": 4, "budget_row": 7})]
        values = [["", "", 19, 3, 0.4187], [], [], ["11:30"]]
        with patch.object(sync, "feishu_request", return_value={"data": {"valueRange": {"values": values}}}):
            sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)
            values[-1] = ["16:30"]
            with self.assertRaisesRegex(sync.FeishuApiError, "第7行超预算时间"):
                sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)
            row.update({"超预算时间": "", "当天花费": 3.75})
            values[-1] = [3.75]
            sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)
            values[-1] = [26.25]
            with self.assertRaises(sync.FeishuApiError):
                sync.verify_sheet_metrics("token", "book", "sheet", 102, mappings)


if __name__ == "__main__":
    unittest.main()
