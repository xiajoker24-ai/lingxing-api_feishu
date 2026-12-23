#!/usr/bin/env python3
"""将指定领星店铺最近7天的广告活动指标写入飞书电子表格模板。"""

from __future__ import annotations

import argparse
from http.client import RemoteDisconnected
import json
import os
import random
import re
import sys
import time
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from get_lingxing_token import load_dotenv
from get_sp_campaigns_7d import (
    AD_TYPES,
    BUDGET_TIME_START_HOUR,
    STORE_GROUPS,
    LingxingApiError,
    LingxingClient,
    collect_report,
    fetch_cursor_pages,
    fetch_offset_pages,
)


FEISHU_BASE_URL = "https://open.feishu.cn/open-apis"
DATE_PATTERN = re.compile(r"^(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})(?:\s.*)?$")
METRIC_HEADERS = ("七天数据", "CVR", "点击", "出单", "ACOS")
FEISHU_MAX_ATTEMPTS = 6
FEISHU_MIN_INTERVAL_SECONDS = 0.5
TRANSIENT_FAILURE_EXIT_CODE = 75
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")
_last_feishu_request_at = 0.0
SYNC_PROFILES = {
    "four-stores": {
        "spreadsheet_env": "FEISHU_SPREADSHEET_URL_FOUR_STORES",
        "receiver_env": "FEISHU_RECEIVER_PHONE",
    },
    "two-stores": {
        "spreadsheet_env": "FEISHU_SPREADSHEET_URL_TWO_STORES",
        "receiver_env": "FEISHU_RECEIVER_PHONE1",
    },
}
# 该工作簿的 V3 “列出全部工作表”接口响应过大。此清单仅保留飞书界面中
# 候选页签，并用于逐页读取 A 列；每次运行仍须实时过滤隐藏页签。
KNOWN_FOUR_STORE_SHEETS = (
    ("4LQIPT", "02IcePack"), ("2YcPMj", "02cooler"), ("3ygqGL", "03cooler"),
    ("mauPO2", "06cooler"), ("0hxcKb", "ALLcooler"), ("xcljse", "温显包"),
    ("rNSL0h", "小温显包UK"), ("RYhld9", "温显布包"), ("oPFGM2", "减肥笔盒"),
    ("QxCzXE", "肽包"), ("YSjsdA", "雪花温显小包"), ("EVJCbm", "减肥EP"),
    ("DZvRYy", "新减肥笔盒"), ("37W51c", "减肥温显花色"), ("wqx22Z", "减肥皮革"),
    ("8MZCmN", "MQ-YETI"), ("0wadYH", "MQ-大包"), ("NQcqFZ", "MQ-温显大包"),
    ("scXlbq", "MQ-布包"), ("hHIw9n", "MQ-低价冷杯"),
    ("A6jMDF", "MQ-新大包"), ("6PTBRE", "MQ-大包花色"), ("Pbgeki", "MQ-大包皮革"),
    ("u6hWas", "SU-大包花色"), ("KaUnvE", "SU-布包花色"),
    ("rdvp0p", "大EVA包"), ("RIdxr8", "SU-Epipen"), ("CrWQ50", "SU-冰袋"),
    ("FNZscx", "减肥冰盒"), ("3zuRdM", "减肥小布包"),
    ("dHZJu5", "YETI"),
)


class FeishuApiError(RuntimeError):
    pass


class FeishuTransientError(FeishuApiError):
    """飞书临时网络或服务错误；可按原日期从断点重跑。"""


def feishu_request(
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    global _last_feishu_request_at
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    for attempt in range(FEISHU_MAX_ATTEMPTS):
        wait_for_slot = FEISHU_MIN_INTERVAL_SECONDS - (time.monotonic() - _last_feishu_request_at)
        if wait_for_slot > 0:
            time.sleep(wait_for_slot)
        request = Request(f"{FEISHU_BASE_URL}{path}", data=body, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            _last_feishu_request_at = time.monotonic()
            with urlopen(request, timeout=45) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            retryable = error.code in {408, 429, 500, 502, 503, 504}
            if not retryable:
                raise FeishuApiError(f"飞书请求 {method} {path} 失败：HTTP {error.code} {detail}") from error
            if attempt + 1 == FEISHU_MAX_ATTEMPTS:
                raise FeishuTransientError(f"飞书请求 {method} {path} 重试耗尽：HTTP {error.code} {detail}") from error
        except (URLError, TimeoutError, RemoteDisconnected, ConnectionError) as error:
            if attempt + 1 == FEISHU_MAX_ATTEMPTS:
                raise FeishuTransientError(f"飞书请求 {method} {path} 重试耗尽：{error}") from error
        else:
            code = int(result.get("code", 0) or 0)
            if code == 0:
                return result
            message = str(result.get("msg") or result.get("message") or result)
            folded_message = message.casefold()
            transient_message = any(phrase in folded_message for phrase in (
                "data not ready", "retry later", "server error", "internal server error",
                "service unavailable", "temporarily unavailable", "timeout", "rate limit",
            ))
            retryable = code in {1310217, 1310235, 1315201, 1315203, 1315210} or transient_message
            if not retryable:
                raise FeishuApiError(
                    f"飞书接口 {path} 返回错误：code={code}，{message}"
                )
            if attempt + 1 == FEISHU_MAX_ATTEMPTS:
                raise FeishuTransientError(
                    f"飞书接口 {path} 重试耗尽：code={code}，{message}"
                )
        # 指数退避并加少量随机抖动，避免多个重试再次同时触发文档级串行限流。
        delay = min(16.0, 1.5 * (2 ** attempt)) + random.uniform(0.1, 0.6)
        print(
            f"飞书临时错误，{delay:.1f} 秒后进行第 {attempt + 2}/{FEISHU_MAX_ATTEMPTS} 次请求：{path}",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(delay)
    raise FeishuTransientError(f"飞书请求 {method} {path} 重试耗尽。")


def get_tenant_access_token(app_id: str, app_secret: str) -> str:
    result = feishu_request(
        "/auth/v3/tenant_access_token/internal",
        "POST",
        {"app_id": app_id, "app_secret": app_secret},
    )
    token = result.get("tenant_access_token")
    if not token:
        raise FeishuApiError("获取 tenant_access_token 成功，但响应中没有 token。")
    return token


def parse_spreadsheet_url(url: str, token: str) -> tuple[str, str | None]:
    parsed = urlparse(url)
    sheet_id = parse_qs(parsed.query).get("sheet", [""])[0]
    # 新版飞书电子表格 token 不一定以 ``sht`` 开头，直接读取 /sheets/ 后的
    # 完整资源 token；同时兼容旧式 sht... 直链及可选的 ?sheet= 页签参数。
    sheet_match = re.search(r"/sheets/([A-Za-z0-9_-]+)(?:/|$)", parsed.path)
    if sheet_match:
        return sheet_match.group(1), sheet_id

    # 飞书表格可能位于知识库中，此时 URL 为 /wiki/{node_token}?sheet={sheet_id}。
    wiki_match = re.search(r"/wiki/([A-Za-z0-9]+)", parsed.path)
    if wiki_match:
        result = feishu_request(
            f"/wiki/v2/spaces/get_node?token={wiki_match.group(1)}",
            token=token,
        )
        node = result.get("data", {}).get("node", {})
        spreadsheet_token = node.get("obj_token")
        if node.get("obj_type") not in {"sheet", "spreadsheet"} or not spreadsheet_token:
            raise FeishuApiError("该知识库链接不是飞书电子表格，无法写入。")
        return spreadsheet_token, sheet_id

    raise FeishuApiError("FEISHU_SPREADSHEET_URL 必须是飞书电子表格或知识库电子表格链接。")


def resolve_sheet_id(token: str, spreadsheet_token: str, sheet_id: str | None) -> str:
    if sheet_id:
        return sheet_id
    sheets = list_sheet_metadata(token, spreadsheet_token)
    if not sheets or not sheets[0].get("sheetId"):
        raise FeishuApiError("无法从电子表格元数据中确定首个工作表 ID。")
    return sheets[0]["sheetId"]


def list_sheet_metadata(token: str, spreadsheet_token: str) -> list[dict[str, Any]]:
    result = feishu_request(f"/sheets/v2/spreadsheets/{spreadsheet_token}/metainfo", token=token)
    return result.get("data", {}).get("sheets", [])


def get_sheet_column_count(token: str, spreadsheet_token: str, sheet_id: str) -> int:
    result = feishu_request(
        f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/{sheet_id}", token=token,
    )
    grid = result.get("data", {}).get("sheet", {}).get("grid_properties", {})
    count = int(grid.get("column_count") or 0)
    if not count:
        raise FeishuApiError(f"无法读取工作表 {sheet_id} 的列数。")
    return count


def get_sheet_metadata(token: str, spreadsheet_token: str, sheet_id: str) -> dict[str, Any]:
    result = feishu_request(
        f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/{sheet_id}", token=token,
    )
    metadata = dict(result.get("data", {}).get("sheet", {}))
    if not metadata or not isinstance(metadata.get("hidden"), bool):
        raise FeishuApiError(f"无法确认工作表 {sheet_id} 的隐藏状态，已停止。")
    # 宽模板合并区域很多；同步只需要网格属性及隐藏状态，不保留合并清单。
    metadata.pop("merges", None)
    return metadata


def get_sheet_grid_size(
    token: str, spreadsheet_token: str, sheet_id: str,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, int]:
    if metadata is None:
        metadata = get_sheet_metadata(token, spreadsheet_token, sheet_id)
    grid = metadata.get("grid_properties", {})
    row_count = int(grid.get("row_count") or 0)
    column_count = int(grid.get("column_count") or 0)
    if not row_count or not column_count:
        raise FeishuApiError(f"无法读取工作表 {sheet_id} 的网格大小。")
    return row_count, column_count


def column_name(index: int) -> str:
    """将从 0 开始的列下标转为 A1 列名。"""
    result = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def column_index(name: str) -> int:
    if not re.fullmatch(r"[A-Za-z]+", name):
        raise ValueError(f"无效列名：{name}")
    result = 0
    for character in name.upper():
        result = result * 26 + ord(character) - 64
    return result - 1


def cell_value(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("text") or value.get("value") or "")
    return str(value or "").strip()


def normalize_activity_name(value: Any) -> str:
    """模板中的活动名可能因手动换行或大小写与领星返回值不同。"""
    text = unicodedata.normalize("NFKC", cell_value(value))
    text = re.sub(r"[‐‑‒–—―﹘﹣－]", "-", text)
    return re.sub(r"\s+", "", text).casefold()


def exact_activity_name(value: Any) -> str:
    """用于首选匹配：只统一字符宽度和首尾空白，保留大小写与内部字符。"""
    return unicodedata.normalize("NFKC", cell_value(value)).strip()


def validate_unique_campaign_names(report: list[dict[str, Any]]) -> None:
    """原始活动名必须唯一；大小写差异交由精确 A 列匹配安全地区分。"""
    seen_raw: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in report:
        seen_raw[cell_value(row.get("广告活动"))].append(row)
    raw_duplicates = {key: rows for key, rows in seen_raw.items() if len(rows) != 1}
    if raw_duplicates:
        examples = []
        for rows in raw_duplicates.values():
            examples.append(" / ".join(
                f"{row.get('店铺')}:{row.get('广告活动')}" for row in rows
            ))
        raise FeishuApiError(
            "所选店铺的广告活动名不能作为唯一键，已停止写入：" + "; ".join(examples[:10])
        )


def parse_sheet_date(value: Any) -> date | None:
    """兼容飞书 API 返回的显示日期文本和 Excel/Sheets 日期序列号。"""
    text = cell_value(value)
    match = DATE_PATTERN.match(text)
    if match:
        return date(*map(int, match.groups()[:3]))
    try:
        serial = float(value)
    except (TypeError, ValueError):
        return None
    if 30_000 <= serial <= 80_000:
        return date(1899, 12, 30) + timedelta(days=int(serial))
    return None


def sheet_values(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    column_count: int | None = None,
    include_headers: bool = True,
    include_activity_column: bool = True,
    header_rows: int = 20,
) -> list[list[Any]]:
    def read_range(cell_range: str) -> list[list[Any]]:
        result = feishu_request(
            f"/sheets/v2/spreadsheets/{spreadsheet_token}/values/{quote(cell_range, safe='')}",
            token=token,
        )
        return result.get("data", {}).get("valueRange", {}).get("values", [])

    # 宽模板的全部非空区域可能超过飞书读取接口 10 MB 限制；只读取业务必需范围。
    activity_column = read_range(f"{sheet_id}!A:B") if include_activity_column else []
    if not include_headers:
        return [list(row) for row in activity_column]
    header_end = column_name(column_count - 1) if column_count else "ZZ"
    headers = read_range(f"{sheet_id}!A1:{header_end}{header_rows}")
    row_count = max(len(activity_column), len(headers))
    values: list[list[Any]] = [list(row) for row in activity_column]
    # 每行必须是独立列表；不能用 [[""]] * n，否则关闭 A 列读取时
    # 多行会共享同一对象，最后一行会覆盖日期标题行。
    values.extend([[""] for _ in range(row_count - len(values))])
    for row_index, row in enumerate(headers):
        if len(values[row_index]) < len(row):
            values[row_index].extend([""] * (len(row) - len(values[row_index])))
        values[row_index][:len(row)] = row
    return values


def find_last_date_block(values: list[list[Any]]) -> tuple[int, int, date]:
    candidates: list[tuple[int, int, date]] = []
    for row_index, row in enumerate(values[:20]):
        for column_index, value in enumerate(row):
            parsed_date = parse_sheet_date(value)
            if parsed_date:
                candidates.append((row_index, column_index, parsed_date))
    if not candidates:
        samples = [
            f"{column_name(column_index)}{row_index + 1}={cell_value(value)!r}"
            for row_index, row in enumerate(values[:20])
            for column_index, value in enumerate(row)
            if re.search(r"20\d{2}", cell_value(value))
        ][:10]
        suffix = f"；检测到的日期样例：{', '.join(samples)}" if samples else ""
        raise FeishuApiError(f"模板前 20 行没有找到可识别的日期标题{suffix}")
    return max(candidates, key=lambda item: (item[2], item[1]))


def find_rightmost_prepared_block(
    values: list[list[Any]], report_day: date,
) -> tuple[int, int, date]:
    """找到人工复制到最右侧的五列区块，严格防止覆盖历史数据。"""
    candidates: list[tuple[int, int, date]] = []
    for row_index, row in enumerate(values[:20]):
        for column_index, value in enumerate(row):
            parsed_date = parse_sheet_date(value)
            if parsed_date:
                candidates.append((row_index, column_index, parsed_date))
    if not candidates:
        raise FeishuApiError("页签前20行没有可识别的日期区块。")
    candidates.sort(key=lambda item: item[1])
    target = candidates[-1]
    # 已经写成当天时允许幂等重跑；否则必须是与前一块同日期的相邻复制块。
    if target[2] != report_day:
        if len(candidates) < 2:
            raise FeishuApiError("未找到人工复制的最后五列。")
        previous = candidates[-2]
        if target[0] != previous[0] or target[1] != previous[1] + 5 or target[2] != previous[2]:
            raise FeishuApiError(
                "最右侧五列不是前一日期区块的相邻副本，已停止以避免覆盖错误列。"
                f"右侧区块 {column_name(target[1])}:{column_name(target[1] + 4)}"
                f"（{target[2]}），前一区块 "
                f"{column_name(previous[1])}:{column_name(previous[1] + 4)}（{previous[2]}）；"
                "请先将最右侧完整五列复制到右侧相邻五列，保留原日期后重跑。"
            )
    return target


def find_activity_rows(
    values: list[list[Any]], campaign_names: set[str], activity_region_end: int, allow_missing: bool = False
) -> dict[str, int]:
    exact_matches: dict[str, list[int]] = defaultdict(list)
    compatible_matches: dict[str, list[int]] = defaultdict(list)
    exact_names = {exact_activity_name(name): name for name in campaign_names}
    names_by_normalized: dict[str, list[str]] = defaultdict(list)
    for name in campaign_names:
        names_by_normalized[normalize_activity_name(name)].append(name)
    # 只有规范化后仍唯一的名称才能兼容匹配。比如 GF/gf 两个不同活动，
    # 必须分别命中 A 列的精确名称，绝不能由大小写兼容规则猜测写入目标。
    compatible_names = {
        normalized: names[0]
        for normalized, names in names_by_normalized.items()
        if len(names) == 1
    }
    for row_index, row in enumerate(values):
        # 业务约定：仅以 A 列“广告活动”名称作为唯一匹配依据。
        value = row[0] if row else ""
        exact_name = exact_names.get(exact_activity_name(value))
        if exact_name:
            exact_matches[exact_name].append(row_index)
        compatible_name = compatible_names.get(normalize_activity_name(value))
        if compatible_name:
            compatible_matches[compatible_name].append(row_index)

    # 先采用唯一的精确匹配。仅当精确匹配不存在时，才兼容大小写、换行和横线差异。
    # 这样可区分模板里仅大小写不同、但 API 名称只与其中一行完全一致的情况。
    matches: dict[str, list[int]] = {}
    for name in campaign_names:
        exact_rows = exact_matches.get(name, [])
        matches[name] = exact_rows if exact_rows else compatible_matches.get(name, [])
    matches = {name: rows for name, rows in matches.items() if rows}

    duplicate = {name: rows for name, rows in matches.items() if len(set(rows)) != 1}
    missing = sorted(campaign_names - matches.keys())
    if duplicate or (missing and not allow_missing):
        parts: list[str] = []
        if missing:
            parts.append(f"模板未找到 {len(missing)} 个活动：{', '.join(missing[:10])}")
        if duplicate:
            locations = ", ".join(
                f"{name}（第{'、'.join(str(row + 1) for row in sorted(set(rows)))}行）"
                for name, rows in duplicate.items()
            )
            parts.append(f"模板中重复匹配 {len(duplicate)} 个活动：{locations}")
        if missing:
            samples = [cell_value(row[0]) for row in values if row and cell_value(row[0])][:8]
            if samples:
                parts.append(f"模板 A 列非空样例：{', '.join(samples)}")
        raise FeishuApiError("；".join(parts))

    # 每个活动块的首行是“预算”，下一行（蓝色指标行）是写入目标。
    if duplicate:
        # allow_missing 只允许跳过未找到的活动，绝不允许对重复名称猜测写入行。
        raise FeishuApiError("模板中存在重复活动名称，无法安全写入。")
    return {name: rows[0] + 1 for name, rows in matches.items()}


def assign_budget_rows(
    values: list[list[Any]], mappings: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    """按活动块内 B 列标签定位预算行；隐藏行仍占物理行号，不能用固定偏移。"""
    labels = {"预算烧完时间", "超预算时间", "预算耗尽时间"}
    resolved: list[tuple[dict[str, Any], int]] = []
    for report_row, location in mappings:
        start = int(location["row"]) - 2
        if start < 0 or start >= len(values) or not values[start]:
            raise FeishuApiError(f"无法定位活动块：{report_row['广告活动']}")
        if normalize_activity_name(values[start][0]) != normalize_activity_name(report_row["广告活动"]):
            raise FeishuApiError(f"活动行已移动，请重新扫描：{report_row['广告活动']}")
        end = next((
            i for i in range(start + 1, len(values))
            if (values[i] and cell_value(values[i][0]))
            or (len(values[i]) > 1 and cell_value(values[i][1]) == "预算")
        ), len(values))
        rows = [
            i + 1 for i in range(start + 1, end)
            if len(values[i]) > 1
            and re.sub(r"\s+", "", cell_value(values[i][1])).rstrip("：:") in labels
        ]
        if len(rows) != 1:
            raise FeishuApiError(
                f"活动“{report_row['广告活动']}”应有唯一的预算烧完时间标签，"
                f"实际找到 {len(rows)} 个；拒绝按固定行偏移写入。"
            )
        resolved.append((location, rows[0]))
    for location, budget_row in resolved:
        location["budget_row"] = budget_row


def budget_row_number(location: dict[str, Any]) -> int:
    row = location.get("budget_row")
    if not isinstance(row, int) or isinstance(row, bool) or row <= int(location["row"]):
        raise FeishuApiError("缺少已按标签确认的预算行，拒绝写入或校验。")
    return row


def collect_daily_report(
    client: LingxingClient,
    selected_sids: set[int],
    report_day: date,
    country_codes: set[str] | None = None,
    missing_report_campaigns: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """直接复用七日汇总口径，并返回窗口末尾缺日报的活动。"""
    source_rows, start_day, end_day = collect_report(
        client,
        selected_sids,
        country_codes=country_codes,
        end_date=report_day,
        missing_report_campaigns=missing_report_campaigns,
    )
    return [
        {
            "店铺": row["店铺"],
            "店铺ID": row["店铺ID"],
            "广告活动ID": row["广告活动ID"],
            "广告类型": row["广告类型"],
            "广告活动": row["广告活动"],
            "点击": int(row["点击"]),
            "出单": int(row["广告订单"]),
            "ACOS": row["ACOS数值"],
            "超预算时间": row["超预算时间"],
            "超预算时间原始值": row["超预算时间原始值"],
            "超预算时间来源": row["超预算时间来源"],
            "当天花费": row["当天花费"],
            "当天日期": row["当天日期"],
            "开始日期": start_day.isoformat(),
            "结束日期": end_day.isoformat(),
        }
        for row in source_rows
    ]


def insert_date_block(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    start_column: int,
    date_row: int,
    report_day: date,
    column_count: int,
) -> None:
    # ``insert_dimension_range`` 只能在现有网格范围内插入。宽模板的日期区块
    # 位于最右端时，先用 dimension_range 在末尾扩容，避免 endIndex 越界。
    required_column_count = start_column + 5
    if required_column_count > column_count:
        feishu_request(
            f"/sheets/v2/spreadsheets/{spreadsheet_token}/dimension_range",
            "POST",
            {"dimension": {
                "sheetId": sheet_id,
                "majorDimension": "COLUMNS",
                "length": required_column_count - column_count,
            }},
            token,
        )
    start = column_name(start_column)
    end = column_name(start_column + 4)
    # 与模板相同：第一行为合并日期标题，下一行为五个指标标题。
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/merge_cells",
        "POST",
        {"range": f"{sheet_id}!{start}{date_row + 1}:{end}{date_row + 1}", "mergeType": "MERGE_ALL"},
        token,
    )
    update_values(token, spreadsheet_token, {
        f"{sheet_id}!{start}{date_row + 1}": [[f"{report_day.year}/{report_day.month}/{report_day.day}"]],
        f"{sheet_id}!{start}{date_row + 2}:{end}{date_row + 2}": [list(METRIC_HEADERS)],
    })


def copy_block_format(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    source_start_column: int,
    target_start_column: int,
    row_count: int,
) -> None:
    """格式由飞书页面的格式刷复制；OpenAPI 不支持读取现有样式后复制。"""
    return


def verify_sheet_metrics(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    start_column: int,
    mappings: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    """回读七天指标及按标签定位的预算行，与本次 API 快照核对。"""
    if not mappings:
        return
    min_row = min(int(location["row"]) for _, location in mappings)
    max_row = max(budget_row_number(location) for _, location in mappings)
    start = column_name(start_column)
    end = column_name(start_column + 4)
    cell_range = f"{sheet_id}!{start}{min_row}:{end}{max_row}"
    result = feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/values/{quote(cell_range, safe='')}",
        token=token,
    )
    values = result.get("data", {}).get("valueRange", {}).get("values", [])

    def numeric_equal(actual: Any, expected: Any) -> bool:
        if expected == "/":
            return cell_value(actual) == "/"
        try:
            return abs(float(actual) - float(expected)) <= 1e-9
        except (TypeError, ValueError):
            return False

    errors: list[str] = []
    for report_row, location in mappings:
        row_number = int(location["row"])
        offset = row_number - min_row
        actual = list(values[offset]) if offset < len(values) else []
        actual += [""] * (5 - len(actual))
        expected = [
            report_row["点击"], report_row["出单"],
            "/" if report_row["ACOS"] is None else report_row["ACOS"],
        ]
        if not all(numeric_equal(a, e) for a, e in zip(actual[2:5], expected)):
            errors.append(
                f"{report_row['广告活动']}(第{row_number}行): 飞书={actual[2:5]}, API={expected}"
            )
        budget_offset = budget_row_number(location) - min_row
        budget_actual = values[budget_offset][0] if budget_offset < len(values) and values[budget_offset] else ""
        budget_expected, is_time, _ = budget_cell_value(report_row)
        budget_equal = (
            cell_value(budget_actual) == budget_expected if is_time
            else numeric_equal(budget_actual, budget_expected)
        )
        if not budget_equal:
            errors.append(
                f"{report_row['广告活动']}(第{budget_row_number(location)}行超预算时间/当天花费): "
                f"飞书={budget_actual!r}, API={budget_expected!r}"
            )
    if errors:
        raise FeishuApiError("写后回读校验失败：" + "; ".join(errors[:10]))


def update_values(token: str, spreadsheet_token: str, updates: dict[str, list[list[Any]]]) -> None:
    value_ranges: list[dict[str, Any]] = []
    for cell_range, values in updates.items():
        sheet_id, address = cell_range.split("!", 1)
        if ":" not in address:
            cell_range = f"{sheet_id}!{address}:{address}"
        value_ranges.append({"range": cell_range, "values": values})
    # 逐单元格写入会在宽工作簿中造成数百次网络往返；使用官方批量接口，
    # 同时保持每个活动的三个非连续指标单元格精确更新。
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/values_batch_update",
        "POST",
        {"valueRanges": value_ranges},
        token,
    )


def set_acos_percentage_style(
    token: str,
    spreadsheet_token: str,
    ranges: list[str],
) -> None:
    """ACOS 保持数值存储，在飞书中以百分比两位小数显示。"""
    if not ranges:
        return
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/styles_batch_update",
        "PUT",
        {"data": [{"ranges": ranges, "style": {"formatter": "0.00%"}}]},
        token,
    )


def set_count_integer_style(
    token: str,
    spreadsheet_token: str,
    ranges: list[str],
) -> None:
    """点击和广告订单必须按整数显示，避免人工复制区块继承百分比格式。"""
    if not ranges:
        return
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/styles_batch_update",
        "PUT",
        {"data": [{"ranges": ranges, "style": {"formatter": "0"}}]},
        token,
    )


def budget_cell_value(row: dict[str, Any]) -> tuple[Any, bool, bool]:
    """仅写 07:00–24:00 的预算时间，其他情况写当天花费；15:00 本身不标红。"""
    budget_time = row["超预算时间"]
    if budget_time:
        try:
            parsed = datetime.strptime(budget_time, "%H:%M")
        except (TypeError, ValueError) as error:
            raise FeishuApiError(f"无效的当天超预算时间：{budget_time!r}") from error
        # 旧日报快照也可能带有凌晨时间；写入和回读都必须遵守当前时段规则。
        if parsed.hour >= BUDGET_TIME_START_HOUR:
            return parsed.strftime("%H:%M"), True, parsed.hour < 15
    return row["当天花费"], False, False


def validate_budget_report(report: list[dict[str, Any]], report_day: date) -> None:
    """旧快照没有单日花费，必须重新取数，不能使用其七天花费替代。"""
    for row in report:
        if not {"超预算时间", "当天花费", "当天日期"} <= row.keys():
            raise FeishuApiError("数据快照缺少当天超预算时间/花费，请不带 --report-file 重新取数。")
        if row["当天日期"] != report_day.isoformat():
            raise FeishuApiError("单日数据日期与目标表格日期不一致，请重新获取该日期的数据。")
        budget_cell_value(row)


def write_budget_cells(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    start_column: int,
    mappings: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    """仅更新活动块内预算烧完时间标签对应行的区块最左侧单元格。"""
    updates: dict[str, list[list[Any]]] = {}
    groups: dict[tuple[bool, bool], list[str]] = defaultdict(list)
    for row, location in mappings:
        value, is_time, red = budget_cell_value(row)
        address = f"{column_name(start_column)}{budget_row_number(location)}"
        cell_range = f"{sheet_id}!{address}:{address}"
        updates[cell_range] = [[value]]
        groups[(is_time, red)].append(cell_range)
    if not updates:
        return
    # 先设格式再写值，避免时间被继承的金额/百分比格式转换；同时清除复制来的旧红底。
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/styles_batch_update",
        "PUT",
        {"data": [
            {"ranges": ranges, "style": {
                # Sheets 的格式枚举支持 #,##0.00，不接受裸 0.00（90204）。
                "formatter": "@" if is_time else "#,##0.00",
                "backColor": "#FF0000" if red else "#FFFFFF",
            }}
            for (is_time, red), ranges in groups.items()
        ]},
        token,
    )
    update_values(token, spreadsheet_token, updates)


def set_date_block_border_style(
    token: str,
    spreadsheet_token: str,
    sheet_id: str,
    start_column: int,
    row_count: int,
) -> None:
    """为整个五列日期区块设置模板式黑色内外全边框。"""
    start = column_name(start_column)
    end = column_name(start_column + 4)
    feishu_request(
        f"/sheets/v2/spreadsheets/{spreadsheet_token}/styles_batch_update",
        "PUT",
        {"data": [{
            "ranges": [f"{sheet_id}!{start}1:{end}{row_count}"],
            "style": {
                "borderType": "FULL_BORDER",
                "borderColor": "#000000",
            },
        }]},
        token,
    )


def resolve_open_id(token: str, mobile: str) -> str:
    result = feishu_request(
        "/contact/v3/users/batch_get_id?user_id_type=open_id",
        "POST",
        {"mobiles": [mobile]},
        token,
    )
    user_list = result.get("data", {}).get("user_list", [])
    if not user_list or not user_list[0].get("user_id"):
        raise FeishuApiError("无法通过 FEISHU_RECEIVER_PHONE 找到飞书用户；请确认手机号和通讯录权限。")
    return user_list[0]["user_id"]


def send_notification(
    token: str,
    open_id: str,
    report_day: date,
    spreadsheet_url: str,
    row_count: int,
    unmatched_names: list[str] | None = None,
    stopped_campaigns: list[dict[str, Any]] | None = None,
    start_day: date | None = None,
    fetched_at: datetime | None = None,
    verification_failures: list[tuple[str, str, str]] | None = None,
    precheck_failures: list[tuple[str, int, str]] | None = None,
) -> None:
    unmatched_names = unmatched_names or []
    stopped_campaigns = stopped_campaigns or []
    verification_failures = verification_failures or []
    precheck_failures = precheck_failures or []
    start_day = start_day or report_day - timedelta(days=6)
    unmatched_text = "无" if not unmatched_names else "\n" + "\n".join(f"- {name}" for name in unmatched_names)
    inactive_text = (
        "无"
        if not stopped_campaigns
        else "\n" + "\n".join(
            f"- {item['店铺']} / {item['广告活动']}：已停用{item['无数据天数']}天"
            "（连续未查询到日报）"
            for item in stopped_campaigns
        )
    )
    fetch_time_text = (
        f"数据获取时间：{fetched_at.strftime('%Y-%m-%d %H:%M:%S')}（UTC+8）\n"
        if fetched_at else ""
    )
    verification_warning = (
        "写后回读校验失败（写入结果未确认，请重点检查以下页签对应日期区块的数据）：\n"
        + "\n".join(
            f"- {title}（{block}）：{detail[:200]}"
            for title, block, detail in verification_failures
        ) + "\n"
        if verification_failures else ""
    )
    precheck_warning = (
        "预检未通过、未写入的页签：\n"
        + "\n".join(
            f"- {title}（{activity_count} 个活动）：{detail[:200]}"
            for title, activity_count, detail in precheck_failures
        ) + "\n"
        if precheck_failures else ""
    )
    has_warnings = bool(verification_failures or precheck_failures)
    content = {"text": (
        ("领星广告七天数据部分同步，存在待核对页签\n" if has_warnings else "领星广告七天数据已同步\n")
        +
        f"{fetch_time_text}"
        f"数据日期：{report_day.isoformat()}（UTC+8 执行日的上一日）\n"
        f"统计范围：{start_day.isoformat()} 至 {report_day.isoformat()}\n"
        f"{'已校验活动' if has_warnings else '写入活动'}：{row_count} 条\n"
        f"未匹配飞书A列：{len(unmatched_names)} 条：{unmatched_text}\n"
        f"已停用活动（本次播报）：{len(stopped_campaigns)} 条：{inactive_text}\n"
        f"{verification_warning}"
        f"{precheck_warning}"
        f"表格：{spreadsheet_url}"
    )}
    feishu_request(
        "/im/v1/messages?receive_id_type=open_id",
        "POST",
        {"receive_id": open_id, "msg_type": "text", "content": json.dumps(content, ensure_ascii=False)},
        token,
    )


def checkpoint_file(store_group: str, report_day: date, spreadsheet_token: str) -> Path:
    state_dir = Path(__file__).with_name("state")
    return state_dir / f"{store_group}_{report_day.isoformat()}_{spreadsheet_token}.json"


def load_checkpoint(store_group: str, report_day: date, spreadsheet_token: str) -> dict[str, Any]:
    path = checkpoint_file(store_group, report_day, spreadsheet_token)
    if not path.exists():
        return {
            "store_group": store_group,
            "report_day": report_day.isoformat(),
            "spreadsheet_token": spreadsheet_token,
            "completed_sheets": {},
            "notification_sent": False,
        }
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise FeishuApiError(f"无法读取断点文件 {path}：{error}") from error
    if (
        state.get("store_group") != store_group
        or state.get("report_day") != report_day.isoformat()
        or state.get("spreadsheet_token") != spreadsheet_token
    ):
        raise FeishuApiError(f"断点文件标识不一致，拒绝继续：{path}")
    state.setdefault("completed_sheets", {})
    state.setdefault("notification_sent", False)
    return state


def save_checkpoint(state: dict[str, Any]) -> None:
    path = checkpoint_file(
        str(state["store_group"]),
        date.fromisoformat(str(state["report_day"])),
        str(state["spreadsheet_token"]),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def stopped_campaigns_to_notify(
    missing_report_campaigns: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """仅播报第 1–6 天连续无日报的活动；第 7 天不再写入也不再播报。"""
    return [
        item for item in missing_report_campaigns
        if 1 <= int(item["无数据天数"]) < 7
    ]


def sheet_checkpoint_signature(
    mappings: list[tuple[dict[str, Any], dict[str, Any]]],
    start_column: int,
    date_row: int,
) -> dict[str, Any]:
    return {
        "budget_cell_version": 2,
        "start_column": start_column,
        "date_row": date_row,
        "activities": sorted(str(report_row["广告活动"]) for report_row, _ in mappings),
        "budget_rows": sorted(
            [str(row["广告活动"]), int(location["row"]), budget_row_number(location)]
            for row, location in mappings
        ),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="将领星指定店铺组的七天广告数据写入对应飞书电子表格")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        help="数据日期（YYYY-MM-DD），默认东八区当天的上一自然日",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验模板和活动匹配，不写入飞书、不发消息")
    parser.add_argument("--store-group", choices=STORE_GROUPS, default="two-stores", help="测试店铺组，默认 two-stores")
    parser.add_argument("--spreadsheet-url", help="覆盖店铺组默认的目标飞书电子表格链接")
    parser.add_argument("--allow-partial", action="store_true", help="仅同步模板 A 列中能匹配到的活动")
    parser.add_argument("--resume-start-column", help="补全已插入但尚未写入的日期区块起始列，例如 AAA")
    parser.add_argument("--scan-all-sheets", action="store_true", help="只扫描工作簿全部页签的 A 列匹配情况")
    parser.add_argument("--scan-output", type=Path, help="将全页签匹配诊断写入 JSON 文件")
    parser.add_argument("--sheet-offset", type=int, default=0, help="全页签扫描起始位置（从 0 开始）")
    parser.add_argument("--sheet-limit", type=int, help="本次全页签扫描的最大页签数")
    parser.add_argument("--sheet-id", action="append", help="指定扫描的工作表 ID；可重复提供以避免查询完整元信息")
    parser.add_argument("--write-all-sheets", action="store_true", help="将全工作簿 A 列唯一匹配的活动写入各自页签")
    parser.add_argument(
        "--prepared-block", action="store_true",
        help="使用人工在页签最右侧复制好的五列；全页签写入时自动启用",
    )
    parser.add_argument("--no-notify", action="store_true", help="写入后不发送飞书私聊（用于分批同步）")
    parser.add_argument("--notification-count", type=int, help="私聊中显示的总活动数；用于最后一个分批同步")
    parser.add_argument(
        "--receiver-env",
        choices=("FEISHU_RECEIVER_PHONE", "FEISHU_RECEIVER_PHONE1"),
        help="覆盖店铺组默认的私聊手机号环境变量名",
    )
    parser.add_argument("--report-file", type=Path, help="复用已保存的领星日报 JSON，避免分批时重复拉取")
    parser.add_argument("--save-report", type=Path, help="将本次领星日报保存为 JSON，供后续分批同步复用")
    parser.add_argument("--match-file", type=Path, action="append", help="复用先前只读扫描生成的匹配 JSON；可重复提供")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_dotenv(Path(__file__).with_name(".env"))
    profile = SYNC_PROFILES[args.store_group]
    receiver_env = args.receiver_env or profile["receiver_env"]
    # 全页签同步按业务约定只使用人工复制好的末尾五列，缺少副本时必须停止。
    use_prepared_block = args.prepared_block or args.write_all_sheets
    required = (
        "LINGXING_APP_ID", "LINGXING_APP_SECRET", "FEISHU_APP_ID", "FEISHU_APP_SECRET",
        receiver_env,
    ) + (() if args.spreadsheet_url else (profile["spreadsheet_env"],))
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        print(f".env 缺少配置：{', '.join(missing)}", file=sys.stderr)
        return 2

    fetch_started_at = datetime.now(SHANGHAI_TIMEZONE)
    report_day = args.date or (datetime.now(SHANGHAI_TIMEZONE).date() - timedelta(days=1))
    missing_report_campaigns: list[dict[str, Any]] = []
    try:
        if args.report_file:
            report = json.loads(args.report_file.read_text(encoding="utf-8"))
        else:
            lingxing = LingxingClient(os.environ["LINGXING_APP_ID"], os.environ["LINGXING_APP_SECRET"])
            report = collect_daily_report(
                lingxing,
                STORE_GROUPS[args.store_group]["sids"],
                report_day,
                STORE_GROUPS[args.store_group]["country_codes"],
                missing_report_campaigns=missing_report_campaigns,
            )
            if args.save_report:
                args.save_report.parent.mkdir(parents=True, exist_ok=True)
                temporary = args.save_report.with_suffix(".tmp")
                temporary.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
                temporary.replace(args.save_report)
        validate_budget_report(report, report_day)
        validate_unique_campaign_names(report)
        names = {row["广告活动"] for row in report}

        token = get_tenant_access_token(os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"])
        spreadsheet_url = args.spreadsheet_url or os.environ[profile["spreadsheet_env"]]
        spreadsheet_token, sheet_id = parse_spreadsheet_url(spreadsheet_url, token)
        stopped_to_notify = stopped_campaigns_to_notify(missing_report_campaigns)
        if stopped_to_notify:
            print(
                "窗口末尾连续无日报、将继续写入并播报："
                + "、".join(
                    f"{item['广告活动']}（{item['无数据天数']}天）"
                    for item in stopped_to_notify
                ),
                file=sys.stderr,
            )
        if args.scan_all_sheets or args.write_all_sheets:
            if args.sheet_id:
                all_sheets = [{"sheetId": item, "title": item} for item in args.sheet_id]
            elif args.store_group == "two-stores":
                # 两店铺工作簿较小，直接从飞书读取实时全页签清单。
                all_sheets = list_sheet_metadata(token, spreadsheet_token)
            else:
                all_sheets = [
                    {"sheetId": sheet_id, "title": title}
                    for sheet_id, title in KNOWN_FOUR_STORE_SHEETS
                ]
            selected_sheets = all_sheets[args.sheet_offset:]
            if args.sheet_limit is not None:
                selected_sheets = selected_sheets[:args.sheet_limit]
            # V2 metainfo 没有 hidden 字段，静态四店铺清单也可能过时。
            # 必须用 V3 单页元数据确认可见性，避免隐藏页签参与匹配、重复检测或写入。
            visible_sheets: list[dict[str, Any]] = []
            for sheet in selected_sheets:
                current_sheet_id = sheet.get("sheetId")
                if not current_sheet_id:
                    continue
                live_metadata = get_sheet_metadata(token, spreadsheet_token, current_sheet_id)
                if live_metadata["hidden"]:
                    print(f"跳过隐藏页签 {live_metadata.get('title', current_sheet_id)}", flush=True)
                    continue
                sheet.update(live_metadata)
                visible_sheets.append(sheet)
            selected_sheets = visible_sheets
            all_matches: dict[str, list[dict[str, Any]]] = defaultdict(list)
            layouts_by_sheet: dict[str, list[list[Any]]] = {}
            if args.match_file:
                allowed_sheet_ids = {sheet.get("sheetId") for sheet in selected_sheets}
                for match_file in args.match_file:
                    saved_matches = json.loads(match_file.read_text(encoding="utf-8")).get("matched", {})
                    for activity_name, locations in saved_matches.items():
                        all_matches[activity_name].extend(
                            location for location in locations
                            if location.get("sheet_id") in allowed_sheet_ids
                        )
            else:
                for sheet in selected_sheets:
                    current_sheet_id = sheet.get("sheetId")
                    if not current_sheet_id:
                        continue
                    column_count = int(sheet.get("columnCount") or sheet.get("grid_properties", {}).get("column_count") or 0)
                    values = sheet_values(token, spreadsheet_token, current_sheet_id, column_count or None, include_headers=False)
                    layouts_by_sheet[current_sheet_id] = values
                    matched_rows = find_activity_rows(
                        values,
                        names,
                        0,
                        allow_missing=True,
                    )
                    for activity_name, row_number in matched_rows.items():
                        all_matches[activity_name].append({
                            "sheet_id": current_sheet_id,
                            "sheet_title": sheet.get("title", current_sheet_id),
                            "row": row_number + 1,
                            "column_count": column_count,
                        })
            duplicates = {name: tabs for name, tabs in all_matches.items() if len(tabs) > 1}
            unmatched = sorted(names - all_matches.keys())
            if args.scan_output:
                args.scan_output.write_text(json.dumps({
                    "store_group": args.store_group,
                    "scanned_sheet_count": len(selected_sheets),
                    "sheet_offset": args.sheet_offset,
                    "matched": all_matches,
                    "unmatched": unmatched,
                    "duplicates": duplicates,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
            if duplicates:
                detail = "; ".join(f"{name}: {tabs}" for name, tabs in duplicates.items())
                raise FeishuApiError(f"活动跨页重复，无法安全写入：{detail}")
            print(f"本次扫描页签: {len(selected_sheets)}/{len(all_sheets)}")
            print(f"匹配活动: {len(all_matches)}；未匹配活动: {len(unmatched)}")
            if args.scan_all_sheets:
                return 0
            matches_by_sheet: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
            report_by_name = {row["广告活动"]: row for row in report}
            for name, locations in all_matches.items():
                if not locations:
                    continue
                matches_by_sheet[locations[0]["sheet_id"]].append((report_by_name[name], locations[0]))

            # 日常全页签同步必须先完成所有可写页签的只读预检，再允许第一个页签写入。
            # 单个页签的模板异常不应阻塞其他互不相关的页签；异常页签不进入
            # prepared_plans，因此后续写入阶段也不会触及它，留待人工修复后重跑。
            prepared_plans: dict[str, dict[str, Any]] = {}
            precheck_failures: list[tuple[str, int, str]] = []
            if use_prepared_block:
                for current_sheet_id, mappings in matches_by_sheet.items():
                    metadata = next(item for item in all_sheets if item.get("sheetId") == current_sheet_id)
                    title = metadata.get("title", current_sheet_id)
                    try:
                        row_count, column_count = get_sheet_grid_size(
                            token, spreadsheet_token, current_sheet_id, metadata=metadata,
                        )
                        values = sheet_values(
                            token, spreadsheet_token, current_sheet_id, column_count,
                            include_activity_column=not bool(args.match_file), header_rows=2,
                        )
                        date_row, target_column, current_date = find_rightmost_prepared_block(
                            values, report_day,
                        )
                        layout = layouts_by_sheet.get(current_sheet_id)
                        if layout is None:
                            layout = sheet_values(token, spreadsheet_token, current_sheet_id, include_headers=False)
                        assign_budget_rows(layout, mappings)
                        if any(budget_row_number(location) > row_count for _, location in mappings):
                            raise FeishuApiError("预算标签行超出工作表范围，无法写入超预算时间。")
                    except FeishuApiError as error:
                        detail = str(error)
                        precheck_failures.append((title, len(mappings), detail))
                        print(
                            f"页签“{title}”预检失败，已跳过：{detail}",
                            file=sys.stderr,
                        )
                        continue
                    prepared_plans[current_sheet_id] = {
                        "metadata": metadata,
                        "row_count": row_count,
                        "column_count": column_count,
                        "values": values,
                        "date_row": date_row,
                        "new_start_column": target_column,
                        "last_date": current_date,
                        "signature": sheet_checkpoint_signature(mappings, target_column, date_row),
                    }
                    print(
                        f"预检通过 {title}："
                        f"{column_name(target_column)}:{column_name(target_column + 4)} "
                        f"当前日期 {current_date}，{len(mappings)} 个活动"
                    )
                if precheck_failures:
                    skipped_activities = sum(activity_count for _, activity_count, _ in precheck_failures)
                    print(
                        f"预检跳过 {len(precheck_failures)} 个页签、{skipped_activities} 个活动；"
                        "其余预检通过的页签将继续同步。",
                        file=sys.stderr,
                    )
                if matches_by_sheet and not prepared_plans:
                    raise FeishuApiError("所有包含匹配活动的页签均未通过预检，未执行写入。")
            if args.dry_run:
                return 1 if precheck_failures else 0

            written_count = 0
            skipped_count = 0
            verification_failures: list[tuple[str, str, str]] = []
            checkpoint = load_checkpoint(args.store_group, report_day, spreadsheet_token)
            for current_sheet_id, mappings in matches_by_sheet.items():
                if use_prepared_block:
                    if current_sheet_id not in prepared_plans:
                        continue
                    plan = prepared_plans[current_sheet_id]
                    metadata = plan["metadata"]
                    row_count = int(plan["row_count"])
                    column_count = int(plan["column_count"])
                    values = plan["values"]
                    signature = plan["signature"]
                    completed = checkpoint["completed_sheets"].get(current_sheet_id)
                    if completed and all(completed.get(key) == value for key, value in signature.items()):
                        skipped_count += len(mappings)
                        print(
                            f"断点跳过已完成页签 {metadata.get('title', current_sheet_id)}："
                            f"{len(mappings)} 个活动"
                        )
                        continue
                else:
                    metadata = next(item for item in all_sheets if item.get("sheetId") == current_sheet_id)
                    row_count, column_count = get_sheet_grid_size(token, spreadsheet_token, current_sheet_id)
                    values = sheet_values(
                        token, spreadsheet_token, current_sheet_id, column_count,
                        include_activity_column=not bool(args.match_file), header_rows=2,
                    )
                last_start_column: int | None = None
                if use_prepared_block:
                    date_row = int(plan["date_row"])
                    new_start_column = int(plan["new_start_column"])
                    last_date = plan["last_date"]
                    update_values(token, spreadsheet_token, {
                        f"{current_sheet_id}!{column_name(new_start_column)}{date_row + 1}":
                            [[f"{report_day.year}/{report_day.month}/{report_day.day}"]],
                    })
                    # 人工复制会带入上一周指标；先清除整列旧值，再写入本次匹配结果。
                    clear_updates = {
                        f"{current_sheet_id}!{column_name(new_start_column + offset)}3:"
                        f"{column_name(new_start_column + offset)}{row_count}":
                            [[""] for _ in range(max(0, row_count - 2))]
                        for offset in (2, 3, 4)
                    }
                    update_values(token, spreadsheet_token, clear_updates)
                else:
                    try:
                        date_row, last_start_column, last_date = find_last_date_block(values)
                        new_start_column = last_start_column if last_date == report_day else last_start_column + 5
                    except FeishuApiError as error:
                        # 少数旧页签尚未建立任何日期区块；在网格最右侧安全地创建首个区块。
                        if "没有找到可识别的日期标题" not in str(error):
                            raise
                        date_row, last_date, new_start_column = 0, None, column_count
                    if last_date != report_day:
                        insert_date_block(
                            token, spreadsheet_token, current_sheet_id, new_start_column,
                            date_row, report_day, column_count,
                        )
                format_source_column = (
                    last_start_column if last_date != report_day
                    else new_start_column - 5
                )
                if format_source_column is not None and format_source_column >= 0:
                    copy_block_format(
                        token, spreadsheet_token, current_sheet_id, format_source_column,
                        new_start_column, row_count,
                    )
                updates: dict[str, list[list[Any]]] = {}
                for report_row, location in mappings:
                    row_number = int(location["row"])
                    # 写入数值而不是文本，避免绿色警告角标；ACOS 由模板百分比格式负责显示。
                    updates[f"{current_sheet_id}!{column_name(new_start_column + 2)}{row_number}"] = [[report_row["点击"]]]
                    updates[f"{current_sheet_id}!{column_name(new_start_column + 3)}{row_number}"] = [[report_row["出单"]]]
                    acos = "/" if report_row["ACOS"] is None else report_row["ACOS"]
                    updates[f"{current_sheet_id}!{column_name(new_start_column + 4)}{row_number}"] = [[acos]]
                update_values(token, spreadsheet_token, updates)
                write_budget_cells(token, spreadsheet_token, current_sheet_id, new_start_column, mappings)
                if not use_prepared_block:
                    set_date_block_border_style(
                        token, spreadsheet_token, current_sheet_id, new_start_column, row_count,
                    )
                set_count_integer_style(
                    token,
                    spreadsheet_token,
                    [
                        f"{current_sheet_id}!{column_name(new_start_column + offset)}{int(location['row'])}:"
                        f"{column_name(new_start_column + offset)}{int(location['row'])}"
                        for _, location in mappings
                        for offset in (2, 3)
                    ],
                )
                set_acos_percentage_style(
                    token,
                    spreadsheet_token,
                    [
                        f"{current_sheet_id}!{column_name(new_start_column + 4)}{int(location['row'])}:"
                        f"{column_name(new_start_column + 4)}{int(location['row'])}"
                        for _, location in mappings
                    ],
                )
                try:
                    verify_sheet_metrics(
                        token, spreadsheet_token, current_sheet_id, new_start_column, mappings,
                    )
                except FeishuApiError as error:
                    title = metadata.get("title", current_sheet_id)
                    block = f"{column_name(new_start_column)}:{column_name(new_start_column + 4)}"
                    verification_failures.append((title, block, str(error)))
                    print(
                        f"页签“{title}”写后回读校验失败，继续处理后续页签：{error}",
                        file=sys.stderr, flush=True,
                    )
                    # 未确认的页签不记录为完成，按相同数据日期重跑时仍会重新校验。
                    continue
                written_count += len(mappings)
                if use_prepared_block:
                    checkpoint["completed_sheets"][current_sheet_id] = {
                        **signature,
                        "sheet_title": metadata.get("title", current_sheet_id),
                        "activity_count": len(mappings),
                        "completed_at": datetime.now(SHANGHAI_TIMEZONE).isoformat(timespec="seconds"),
                    }
                    save_checkpoint(checkpoint)
                print(f"已写入页签 {metadata.get('title', current_sheet_id)}：{len(mappings)} 个活动，日期区块 {column_name(new_start_column)}:{column_name(new_start_column + 4)}")

            completed_count = written_count + skipped_count
            precheck_skipped_count = sum(activity_count for _, activity_count, _ in precheck_failures)
            precheck_suffix = (
                f"；预检跳过 {len(precheck_failures)} 个页签、{precheck_skipped_count} 个活动"
                if precheck_failures else ""
            )
            verification_suffix = (
                f"；回读校验失败 {len(verification_failures)} 个页签："
                + "、".join(title for title, _, _ in verification_failures)
                if verification_failures else ""
            )
            has_warnings = bool(verification_failures or precheck_failures)
            checkpoint["verification_failures"] = [
                {"sheet_title": title, "date_block": block, "detail": detail}
                for title, block, detail in verification_failures
            ]
            if has_warnings:
                checkpoint["notification_sent"] = False
                checkpoint.pop("notification_sent_at", None)
            save_checkpoint(checkpoint)
            if args.no_notify:
                print(
                    f"同步{'部分完成' if has_warnings else '成功'}，本次校验通过 {written_count} 个活动，"
                    f"断点跳过 {skipped_count} 个活动{precheck_suffix}{verification_suffix}；本批未发送私聊通知。"
                )
            else:
                if checkpoint.get("notification_sent") and not verification_failures:
                    print("断点记录显示完成通知已发送，本次不重复发送。")
                else:
                    open_id = resolve_open_id(token, os.environ[receiver_env])
                    send_notification(
                        token,
                        open_id,
                        report_day,
                        spreadsheet_url,
                        args.notification_count or completed_count,
                        unmatched_names=unmatched,
                        stopped_campaigns=stopped_to_notify,
                        start_day=report_day - timedelta(days=6),
                        fetched_at=fetch_started_at,
                        verification_failures=verification_failures,
                        precheck_failures=precheck_failures,
                    )
                    if not verification_failures and not precheck_failures:
                        checkpoint["notification_sent"] = True
                        checkpoint["notification_sent_at"] = datetime.now(SHANGHAI_TIMEZONE).isoformat(timespec="seconds")
                        save_checkpoint(checkpoint)
                    print(
                        f"同步{'部分完成' if has_warnings else '成功'}，本次校验通过 {written_count} 个活动，"
                        f"断点跳过 {skipped_count} 个活动{precheck_suffix}{verification_suffix}并发送私聊通知。"
                    )
            return 1 if has_warnings else 0
        sheet_id = resolve_sheet_id(token, spreadsheet_token, sheet_id)
        values = sheet_values(token, spreadsheet_token, sheet_id)
        date_row, last_start_column, last_date = find_last_date_block(values)
        target_rows = find_activity_rows(values, names, last_start_column, args.allow_partial)
        report_to_write = [row for row in report if row["广告活动"] in target_rows]
        if not report_to_write:
            raise FeishuApiError("模板中没有可写入的匹配活动。")
        budget_mappings = [(row, {"row": target_rows[row["广告活动"]] + 1}) for row in report_to_write]
        assign_budget_rows(values, budget_mappings)
        new_start_column = column_index(args.resume_start_column) if args.resume_start_column else last_start_column + 5
        print(f"数据日期: {report_day}; 模板最新日期: {last_date}; 将新增列: {column_name(new_start_column)}:{column_name(new_start_column + 4)}")
        print(f"活动匹配成功: {len(report_to_write)} 个；跳过未匹配活动: {len(report) - len(report_to_write)} 个；指标行使用活动块首行的下一行。")
        if args.dry_run:
            return 0

        insert_date_block(
            token,
            spreadsheet_token,
            sheet_id,
            new_start_column,
            date_row,
            report_day,
            column_count=len(values[0]) if values else new_start_column + 5,
        )
        updates: dict[str, list[list[Any]]] = {}
        for row in report_to_write:
            row_number = target_rows[row["广告活动"]] + 1
            # 写入显示文本，避免新增列继承上一个 ACoS 列的百分比格式后将点击/出单误显示为百分比。
            updates[f"{sheet_id}!{column_name(new_start_column + 2)}{row_number}"] = [[row["点击"]]]
            updates[f"{sheet_id}!{column_name(new_start_column + 3)}{row_number}"] = [[row["出单"]]]
            acos = "/" if row["ACOS"] is None else row["ACOS"]
            updates[f"{sheet_id}!{column_name(new_start_column + 4)}{row_number}"] = [[acos]]
        update_values(token, spreadsheet_token, updates)
        write_budget_cells(token, spreadsheet_token, sheet_id, new_start_column, budget_mappings)
        set_date_block_border_style(
            token, spreadsheet_token, sheet_id, new_start_column, len(values),
        )
        set_count_integer_style(
            token,
            spreadsheet_token,
            [
                f"{sheet_id}!{column_name(new_start_column + offset)}{target_rows[row['广告活动']] + 1}:"
                f"{column_name(new_start_column + offset)}{target_rows[row['广告活动']] + 1}"
                for row in report_to_write
                for offset in (2, 3)
            ],
        )
        set_acos_percentage_style(
            token,
            spreadsheet_token,
            [
                f"{sheet_id}!{column_name(new_start_column + 4)}{target_rows[row['广告活动']] + 1}:"
                f"{column_name(new_start_column + 4)}{target_rows[row['广告活动']] + 1}"
                for row in report_to_write
            ],
        )
        verify_sheet_metrics(token, spreadsheet_token, sheet_id, new_start_column, budget_mappings)
        open_id = resolve_open_id(token, os.environ[receiver_env])
        send_notification(
            token, open_id, report_day, spreadsheet_url, len(report_to_write),
            stopped_campaigns=stopped_to_notify,
            fetched_at=fetch_started_at,
        )
    except FeishuTransientError as error:
        print(f"飞书临时错误，等待自动断点续跑：{error}", file=sys.stderr)
        return TRANSIENT_FAILURE_EXIT_CODE
    except (LingxingApiError, FeishuApiError) as error:
        print(f"同步失败: {error}", file=sys.stderr)
        return 1
    print("同步成功，已写入飞书电子表格并发送私聊通知。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
