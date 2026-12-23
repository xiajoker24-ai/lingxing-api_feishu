#!/usr/bin/env python3
"""修复两店铺工作簿 2026-09-01 区块点击/出单被显示为百分比的问题。"""

from __future__ import annotations

import os
from pathlib import Path

from get_lingxing_token import load_dotenv
from sync_lingxing_to_feishu import (
    SYNC_PROFILES,
    get_sheet_grid_size,
    get_tenant_access_token,
    parse_spreadsheet_url,
    set_count_integer_style,
)


TARGETS = (
    ("dMjDwx", "西林盒", "RG", "RH"),
    ("aR3No6", "血糖包", "LM", "LN"),
    ("R97FLl", "腰包", "AEN", "AEO"),
    ("eQQqjr", "减肥4根", "CL", "CM"),
)


def main() -> int:
    load_dotenv(Path(__file__).with_name(".env"))
    token = get_tenant_access_token(
        os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"],
    )
    spreadsheet_token, _ = parse_spreadsheet_url(
        os.environ[SYNC_PROFILES["two-stores"]["spreadsheet_env"]], token,
    )
    for sheet_id, title, click_column, order_column in TARGETS:
        row_count, _ = get_sheet_grid_size(token, spreadsheet_token, sheet_id)
        set_count_integer_style(token, spreadsheet_token, [
            f"{sheet_id}!{click_column}3:{click_column}{row_count}",
            f"{sheet_id}!{order_column}3:{order_column}{row_count}",
        ])
        print(f"已修复 {title}：点击列 {click_column}、出单列 {order_column}")
    print("四个页签的点击和出单已恢复为整数格式；未修改单元格数值。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
