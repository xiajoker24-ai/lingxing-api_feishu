"""用带隐藏投放行的真实活动布局防止预算数据写进竞价行。"""

import unittest
from unittest.mock import patch

import sync_lingxing_to_feishu as sync
from repair_budget_row_positions import parse_old_budget_value


class BudgetLayoutTests(unittest.TestCase):
    def example(self):
        values = [[] for _ in range(182)]
        values[169:182] = [
            ["YETIstraw-ZD-3", "预算"], [None, "紧密匹配"],
            [None, "同类商品"], [None, "宽泛匹配"], [None, "关联商品"],
            [None, "竞价策略"], [None, "分时"], [None, "预算烧完时间"],
            ["下一活动", "预算"], [None, "同类"],
            [None, "竞价策略"], [None, "分时"], [None, "预算烧完时间"],
        ]
        row = {"广告活动": "YETIstraw-ZD-3", "点击": 36, "出单": 3, "ACOS": .6267,
               "超预算时间": "13:44", "当天花费": 7.47}
        mappings = [(row, {"row": 171})]
        return values, mappings

    def test_hidden_rows_do_not_shift_budget_write_into_bid_row(self):
        values, mappings = self.example()
        sync.assign_budget_rows(values, mappings)
        self.assertEqual(mappings[0][1]["budget_row"], 177)
        with patch.object(sync, "feishu_request", return_value={}) as request:
            sync.write_budget_cells("t", "b", "s", 0, mappings)
        self.assertEqual(request.call_args_list[1].args[2]["valueRanges"], [
            {"range": "s!A177:A177", "values": [["13:44"]]},
        ])

    def test_readback_checks_labeled_row_even_if_old_wrong_row_matches(self):
        layout, mappings = self.example()
        sync.assign_budget_rows(layout, mappings)
        data = [["", "", 36, 3, .6267], [], [], ["13:44"], [], [], ["花9.36"]]
        with patch.object(sync, "feishu_request", return_value={"data": {"valueRange": {"values": data}}}):
            with self.assertRaisesRegex(sync.FeishuApiError, "第177行"):
                sync.verify_sheet_metrics("t", "b", "s", 0, mappings)
            data[-1] = ["13:44"]
            sync.verify_sheet_metrics("t", "b", "s", 0, mappings)
            mappings[0][0]["超预算时间"] = ""
            data[-1] = [7.47]
            sync.verify_sheet_metrics("t", "b", "s", 0, mappings)

    def test_missing_or_duplicate_label_never_falls_back_or_crosses_activity(self):
        for duplicate in (False, True):
            layout, mappings = self.example()
            if duplicate:
                layout[175] = [None, "预算烧完时间"]
            else:
                layout[176] = [None, "未知标签"]
            with self.assertRaisesRegex(sync.FeishuApiError, "唯一的预算烧完时间"):
                sync.assign_budget_rows(layout, mappings)
            self.assertNotIn("budget_row", mappings[0][1])

    def test_unresolved_locations_are_rejected_before_any_write(self):
        _, mappings = self.example()
        with patch.object(sync, "feishu_request") as request:
            with self.assertRaises(sync.FeishuApiError):
                sync.write_budget_cells("t", "b", "s", 0, mappings)
            request.assert_not_called()

    def test_checkpoint_changes_when_budget_row_moves(self):
        layout, mappings = self.example()
        sync.assign_budget_rows(layout, mappings)
        before = sync.sheet_checkpoint_signature(mappings, 0, 0)
        mappings[0][1]["budget_row"] = 178
        self.assertNotEqual(before, sync.sheet_checkpoint_signature(mappings, 0, 0))
        self.assertGreater(before["budget_cell_version"], 1)

    def test_historical_repair_keeps_cost_distinct_from_time_and_rejects_unknown(self):
        self.assertEqual(parse_old_budget_value("16:17")["超预算时间"], "16:17")
        self.assertEqual(parse_old_budget_value(7.47), {"超预算时间": "", "当天花费": 7.47})
        for value in (None, "", True, "花9.36", "04:59", "06:59", "25:00", -1, float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_old_budget_value(value)


if __name__ == "__main__":
    unittest.main()
