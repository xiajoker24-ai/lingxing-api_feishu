from __future__ import annotations

import unittest

from sync_lingxing_to_feishu import (
    FeishuApiError,
    find_activity_rows,
    validate_unique_campaign_names,
)


class ActivityNameMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.upper = "肽盒-GF-bacteriostatic water for peptides"
        self.lower = "肽盒-gf-bacteriostatic water for peptides"

    def test_case_distinct_campaigns_are_allowed_and_exactly_matched(self) -> None:
        report = [
            {"店铺": "MOVOLIVI-US", "广告活动": self.upper},
            {"店铺": "MOVOLIVI-US", "广告活动": self.lower},
        ]
        validate_unique_campaign_names(report)

        rows = find_activity_rows([[self.upper], [self.lower]], {self.upper, self.lower}, 0)

        # 返回的是写入用的下一行（活动预算行下方的指标行）。
        self.assertEqual(rows, {self.upper: 1, self.lower: 2})

    def test_case_distinct_campaigns_never_use_ambiguous_compatible_match(self) -> None:
        values = [["肽盒-Gf-bacteriostatic water for peptides"]]

        with self.assertRaises(FeishuApiError):
            find_activity_rows(values, {self.upper, self.lower}, 0)


if __name__ == "__main__":
    unittest.main()
