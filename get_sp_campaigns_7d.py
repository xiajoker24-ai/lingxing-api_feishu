#!/usr/bin/env python3
"""获取 SP、SB、SD 广告活动最近 7 天的汇总数据。

数据来源：
  - /basicOpen/baseData/account/list           全部广告店铺
  - /pb/openapi/newad/portfolios              广告组合
  - /pb/openapi/newad/{sp,hsa,sd}Campaigns      三类已启用广告活动
  - /pb/openapi/newad/{sp,hsa,sd}CampaignReports 三类每日活动报告

最近 7 天按领星网页口径和美西时间计算，包含美西当天及往前 6 天。
活动即使已停用，只要这七天中至少有一天能查到日报，仍会被保留并汇总。
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from get_lingxing_token import LingxingTokenError, get_access_token, load_dotenv


BASE_URL = "https://openapi.lingxing.com"
TIMEOUT_SECONDS = 30
PAGE_SIZE = 100
BUDGET_TIME_START_HOUR = 7
PACIFIC_TIMEZONE = ZoneInfo("America/Los_Angeles")
AD_TYPES = (
    {
        "name": "SP",
        "campaign_path": "/pb/openapi/newad/spCampaigns",
        "report_path": "/pb/openapi/newad/spCampaignReports",
        "type_field": "targeting_type",
        "show_detail": True,
    },
    {
        "name": "SB",
        "campaign_path": "/pb/openapi/newad/hsaCampaigns",
        "report_path": "/pb/openapi/newad/hsaCampaignReports",
        "type_field": "creative_type",
        "show_detail": False,
    },
    {
        "name": "SD",
        "campaign_path": "/pb/openapi/newad/sdCampaigns",
        "report_path": "/pb/openapi/newad/sdCampaignReports",
        "type_field": "tactic",
        "show_detail": True,
    },
)
STORE_GROUPS = {
    "four-stores": {
        "description": "Medineed-US、Medineed-UK、MOQOZO-US、SUZAMED-US",
        "sids": {6090, 13059, 12833, 8492},
        "country_codes": {"US", "UK"},
    },
    "two-stores": {
        "description": "MOVOLIVI-US、SUZAMED-US（图2）",
        "sids": {9495, 8492},
        "country_codes": {"US"},
    },
}


class LingxingApiError(RuntimeError):
    pass


def _sign_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def generate_sign(params: dict[str, Any], app_id: str) -> str:
    """按领星文档生成 MD5 + AES/ECB/PKCS7 签名。"""
    if len(app_id.encode("utf-8")) != 16:
        raise LingxingApiError("AppId 必须是 16 字节，无法作为 AES-128 密钥。")

    pairs = [
        f"{key}={_sign_value(params[key])}"
        for key in sorted(params)
        if params[key] != ""
    ]
    md5_upper = hashlib.md5("&".join(pairs).encode("utf-8")).hexdigest().upper()

    try:
        encrypted = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-128-ecb",
                "-K",
                app_id.encode("utf-8").hex(),
                "-nosalt",
            ],
            input=md5_upper.encode("ascii"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
    except FileNotFoundError as error:
        raise LingxingApiError("系统未安装 openssl，无法生成接口签名。") from error
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode("utf-8", errors="replace")
        raise LingxingApiError(f"生成接口签名失败: {detail}") from error

    return base64.b64encode(encrypted).decode("ascii")


class LingxingClient:
    def __init__(self, app_id: str, app_secret: str) -> None:
        self.app_id = app_id
        shared_token = os.getenv("LINGXING_ACCESS_TOKEN")
        if shared_token:
            self.access_token = shared_token
            return
        try:
            token_result = get_access_token(app_id, app_secret)
        except LingxingTokenError as error:
            raise LingxingApiError(str(error)) from error
        if str(token_result.get("code")) != "200":
            raise LingxingApiError(
                token_result.get("msg") or token_result.get("message") or "获取 token 失败"
            )
        self.access_token = token_result.get("data", {}).get("access_token")
        if not self.access_token:
            raise LingxingApiError("获取 token 成功，但响应中没有 access_token。")

    def request(self, path: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict:
        payload = payload or {}
        public_params: dict[str, Any] = {
            "access_token": self.access_token,
            "app_key": self.app_id,
            "timestamp": round(time.time()),
        }
        public_params["sign"] = generate_sign({**public_params, **payload}, self.app_id)

        if method == "GET":
            query = urlencode({**payload, **public_params})
            body = None
        else:
            query = urlencode(public_params)
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        request = Request(f"{BASE_URL}{path}?{query}", data=body, method=method)
        request.add_header("Accept", "application/json")
        request.add_header("X-API-VERSION", "2")
        if body is not None:
            request.add_header("Content-Type", "application/json")

        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                    result = json.loads(response.read().decode("utf-8"))
                break
            except HTTPError as error:
                detail = error.read().decode("utf-8", errors="replace")
                if error.code not in {408, 429, 500, 502, 503, 504} or attempt + 1 == max_attempts:
                    raise LingxingApiError(f"HTTP {error.code} {path}: {detail}") from error
            except (URLError, TimeoutError) as error:
                if attempt + 1 == max_attempts:
                    reason = getattr(error, "reason", error)
                    raise LingxingApiError(f"请求 {path} 失败: {reason}") from error
            time.sleep(min(8.0, 1.0 * (2 ** attempt)))

        if str(result.get("code")) != "0":
            message = result.get("message") or result.get("msg") or "未知错误"
            details = result.get("error_details")
            raise LingxingApiError(f"{path}: {message}; details={details}")
        return result


def fetch_cursor_pages(client: LingxingClient, path: str, payload: dict[str, Any]) -> list[dict]:
    rows: list[dict] = []
    next_token: str | None = None
    seen_tokens: set[str] = set()
    offset = 0

    while True:
        page_payload = {**payload, "offset": offset, "length": PAGE_SIZE}
        if next_token:
            page_payload["next_token"] = next_token
        result = client.request(path, "POST", page_payload)
        page = result.get("data") or []
        rows.extend(page)

        new_token = result.get("next_token")
        if new_token and new_token not in seen_tokens:
            seen_tokens.add(new_token)
            next_token = new_token
            offset += len(page)
            continue
        if len(page) < PAGE_SIZE:
            break
        offset += len(page)
    return rows


def fetch_offset_pages(client: LingxingClient, path: str, payload: dict[str, Any]) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        result = client.request(
            path,
            "POST",
            {**payload, "offset": offset, "length": PAGE_SIZE},
        )
        page = result.get("data") or []
        rows.extend(page)
        offset += len(page)
        total = int(result.get("total") or 0)
        if not page or len(page) < PAGE_SIZE or (total and offset >= total):
            break
    return rows


def format_acos(cost: float, sales: float) -> str:
    if sales:
        return f"{cost / sales * 100:.2f}%"
    return "0.00%" if cost == 0 else "--"


def budget_time_for_day(value: Any, report_day: date) -> str:
    """仅保留数据日期当天 07:00–24:00 的最近一次超预算时间，使用接口当地时间。"""
    if value is None or not str(value).strip():
        return ""
    try:
        budget_at = datetime.strptime(str(value).strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError as error:
        raise LingxingApiError(f"无法解析 lastOverBudgetAt：{value!r}") from error
    if budget_at.date() != report_day or budget_at.hour < BUDGET_TIME_START_HOUR:
        return ""
    return budget_at.strftime("%H:%M")


def collect_report(
    client: LingxingClient,
    selected_sids: set[int] | None,
    country_codes: set[str] | None,
    end_date: date | None = None,
    missing_report_campaigns: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], date, date]:
    # 广告账号列表属于广告模块权限，优先使用它获取全部 Seller 店铺。
    # 部分 App 没有“基础数据-店铺列表”权限，但仍有完整的广告权限。
    stores = fetch_offset_pages(
        client,
        "/basicOpen/baseData/account/list",
        {"type": "seller"},
    )
    stores = [
        store
        for store in stores
        if int(store.get("status") or 0) == 1
        and store.get("sid") is not None
        and (country_codes is None or store.get("country_code") in country_codes)
        and (selected_sids is None or int(store["sid"]) in selected_sids)
    ]
    if not stores:
        raise LingxingApiError("没有找到符合条件的正常、已授权广告店铺。")
    if selected_sids is not None and {int(store["sid"]) for store in stores} != selected_sids:
        raise LingxingApiError("未找到全部指定店铺；请检查店铺授权状态和店铺组配置。")

    # 领星广告网页的“最近7天”按美西日期计算，并包含美西当天。
    end_date = end_date or datetime.now(PACIFIC_TIMEZONE).date()
    start_date = end_date - timedelta(days=6)
    report_dates = [start_date + timedelta(days=index) for index in range(7)]

    output: list[dict] = []
    for store_index, store in enumerate(stores, start=1):
        sid = int(store["sid"])
        print(f"[{store_index}/{len(stores)}] 正在获取店铺 {store.get('name')} (sid={sid})...", file=sys.stderr)

        portfolios = fetch_cursor_pages(
            client,
            "/pb/openapi/newad/portfolios",
            {"sid": sid},
        )
        portfolio_map = {
            str(item.get("portfolio_id")): item
            for item in portfolios
            if item.get("portfolio_id") is not None
        }

        for ad_type in AD_TYPES:
            # 不能只取 enabled：活动在本次窗口内停用后，历史六天的日报仍应继续
            # 汇总写入；无状态筛选会同时返回已暂停/已停用活动。
            campaigns = fetch_cursor_pages(client, ad_type["campaign_path"], {"sid": sid})
            print(
                f"    {ad_type['name']}: {len(campaigns)} 个活动（含已停用）",
                file=sys.stderr,
            )
            if not campaigns:
                continue

            totals: dict[str, dict[str, float]] = defaultdict(
                lambda: {"cost": 0.0, "sales": 0.0, "orders": 0.0, "clicks": 0.0}
            )
            report_days_by_campaign: dict[str, set[date]] = defaultdict(set)
            daily_costs: dict[str, float] = defaultdict(float)
            for report_day in report_dates:
                report_payload: dict[str, Any] = {
                    "sid": sid,
                    "report_date": report_day.isoformat(),
                }
                if ad_type["show_detail"]:
                    report_payload["show_detail"] = 0
                daily_rows = fetch_offset_pages(
                    client,
                    ad_type["report_path"],
                    report_payload,
                )
                for row in daily_rows:
                    campaign_id = str(row.get("campaign_id"))
                    # “有数据”以日报接口返回该活动记录为准，即使当天四项指标都是 0
                    # 也不能误判为停用。只有连续七个日期均没有记录才停止写入。
                    report_days_by_campaign[campaign_id].add(report_day)
                    totals[campaign_id]["cost"] += float(row.get("cost") or 0)
                    if report_day == end_date:
                        daily_costs[campaign_id] += float(row.get("cost") or 0)
                    totals[campaign_id]["sales"] += float(row.get("sales") or 0)
                    totals[campaign_id]["orders"] += float(row.get("orders") or 0)
                    totals[campaign_id]["clicks"] += float(row.get("clicks") or 0)

            for campaign in campaigns:
                campaign_id = str(campaign.get("campaign_id"))
                campaign_report_days = report_days_by_campaign[campaign_id]
                # 从窗口结束日向前计算连续没有日报的天数。不能统计窗口内任意
                # 缺失日的总数，否则中间偶发缺数会被误报为“已停用”。
                missing_days = 0
                for candidate_day in reversed(report_dates):
                    if candidate_day in campaign_report_days:
                        break
                    missing_days += 1
                if missing_days:
                    missing_item = {
                        "店铺": store.get("name", ""),
                        "店铺ID": sid,
                        "广告类型": ad_type["name"],
                        "广告活动": campaign.get("name", ""),
                        "广告活动ID": campaign_id,
                        "状态": campaign.get("state", ""),
                        "无数据天数": missing_days,
                        "最后查询日期": end_date.isoformat(),
                    }
                    if missing_report_campaigns is not None:
                        missing_report_campaigns.append(missing_item)
                if missing_days == len(report_dates):
                    # 窗口中没有任何日报；此时才不写入该活动。
                    continue
                metric = totals[campaign_id]
                portfolio = portfolio_map.get(str(campaign.get("portfolio_id")), {})
                output.append(
                    {
                        "店铺": store.get("name", ""),
                        "店铺ID": sid,
                        "国家": store.get("country", store.get("country_code", "")),
                        "广告类型": ad_type["name"],
                        "投放类型": campaign.get(ad_type["type_field"], "") or "",
                        "广告活动": campaign.get("name", ""),
                        "广告活动ID": campaign_id,
                        "广告组合": portfolio.get("name", "未设置广告组合"),
                        "状态": campaign.get("state", ""),
                        "ACoS": format_acos(metric["cost"], metric["sales"]),
                        "ACOS数值": None if metric["sales"] == 0 else metric["cost"] / metric["sales"],
                        "广告订单": int(metric["orders"]),
                        "点击": int(metric["clicks"]),
                        "超预算时间": budget_time_for_day(campaign.get("lastOverBudgetAt"), end_date),
                        "超预算时间原始值": campaign.get("lastOverBudgetAt"),
                        "超预算时间来源": "lastOverBudgetAt",
                        "当天花费": round(daily_costs[campaign_id], 2),
                        "当天日期": end_date.isoformat(),
                        "花费": round(metric["cost"], 2),
                        "广告销售额": round(metric["sales"], 2),
                    }
                )

    type_order = {"SP": 0, "SB": 1, "SD": 2}
    output.sort(key=lambda row: (row["店铺"], type_order[row["广告类型"]], row["广告活动"]))
    return output, start_date, end_date


def write_csv(rows: list[dict], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="获取已启用 SP、SB、SD 广告活动最近 7 天汇总")
    store_filter = parser.add_mutually_exclusive_group()
    store_filter.add_argument(
        "--sid",
        type=int,
        action="append",
        help="只查询指定店铺 sid；可重复传入。不传则查询全部正常且已授权广告的店铺。",
    )
    store_filter.add_argument(
        "--store-group",
        choices=STORE_GROUPS,
        help="使用预设店铺组：four-stores 为美国+英国4店铺，two-stores 为美国2店铺。",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).with_name("campaigns_last_7_days.csv"),
        help="CSV 输出路径",
    )
    parser.add_argument(
        "--country-code",
        default="US",
        help="国家代码，默认 US（与截图一致）；传入 ALL 可查询全部国家。",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(Path(__file__).with_name(".env"))
    app_id = os.getenv("LINGXING_APP_ID")
    app_secret = os.getenv("LINGXING_APP_SECRET")
    if not app_id or not app_secret:
        print("请先在 .env 中填写 LINGXING_APP_ID 和 LINGXING_APP_SECRET。", file=sys.stderr)
        return 2

    try:
        client = LingxingClient(app_id, app_secret)
        selected_sids = (
            STORE_GROUPS[args.store_group]["sids"]
            if args.store_group
            else set(args.sid) if args.sid else None
        )
        country_codes = (
            STORE_GROUPS[args.store_group]["country_codes"]
            if args.store_group
            else None if args.country_code.upper() == "ALL" else {args.country_code.upper()}
        )
        rows, start_date, end_date = collect_report(
            client,
            selected_sids,
            country_codes,
        )
        if not rows:
            raise LingxingApiError("接口调用成功，但没有已启用的广告活动。")
        write_csv(rows, args.output)
    except LingxingApiError as error:
        print(f"获取失败: {error}", file=sys.stderr)
        return 1
    except (HTTPError, URLError, json.JSONDecodeError) as error:
        print(f"获取失败: {error}", file=sys.stderr)
        return 1

    print(f"日期范围: {start_date} 至 {end_date}")
    if args.store_group:
        print(f"店铺组: {STORE_GROUPS[args.store_group]['description']}")
    print(f"活动数量: {len(rows)}")
    print(f"CSV 文件: {args.output.resolve()}")
    print("超预算时间仅使用数据日期当天 07:00–24:00 的 lastOverBudgetAt；无该时段超预算时间时，飞书填写当天花费。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
