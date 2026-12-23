#!/usr/bin/env python3
"""修复旧版固定行偏移：仅搬回已完成日期区块内的预算时间/花费，默认只读。"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

import sync_lingxing_to_feishu as sync


def parse_old_budget_value(value):
    if isinstance(value, str) and ":" in value:
        parsed = datetime.strptime(value, "%H:%M")
        if parsed.hour < sync.BUDGET_TIME_START_HOUR:
            raise ValueError("旧单元格仅有凌晨超预算时间，缺少当天花费，不能按新规则推测写入")
        return {"超预算时间": parsed.strftime("%H:%M"), "当天花费": 0}
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError("原位置没有可确认的时间或当天花费")
    cost = float(value)
    if not math.isfinite(cost) or cost < 0:
        raise ValueError("原位置不是有效的当天花费")
    return {"超预算时间": "", "当天花费": cost}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, action="append", required=True)
    parser.add_argument("--apply", action="store_true", help="备份后更新预算标签行；不修改其他字段或发送消息")
    parser.add_argument("--sheet-id", action="append", help="仅处理已核查的页签 ID，可重复提供")
    parser.add_argument("--state-dir", type=Path, default=Path(
        "/Users/mailing/Library/Application Support/LingxingSync/state"))
    parser.add_argument("--output", type=Path, required=True, help="写入前的完整修复清单与回读结果")
    args = parser.parse_args()
    if args.output.exists():
        raise RuntimeError("输出备份文件已存在，请使用新的文件名。")
    sync.load_dotenv(Path(__file__).with_name(".env"))
    token = sync.get_tenant_access_token(os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"])
    lock_path = args.state_dir.parent / ".daily_sync.lock"
    with lock_path.open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        layouts = {}
        plans = []
        for group, profile in sync.SYNC_PROFILES.items():
            book, _ = sync.parse_spreadsheet_url(os.environ[profile["spreadsheet_env"]], token)
            for day in sorted(set(args.date)):
                state_path = args.state_dir / f"{group}_{day.isoformat()}_{book}.json"
                if not state_path.exists():
                    continue
                state = json.loads(state_path.read_text())
                if state.get("report_day") != day.isoformat() or state.get("spreadsheet_token") != book:
                    raise RuntimeError(f"断点标识不一致：{state_path}")
                for sid, entry in state.get("completed_sheets", {}).items():
                    if args.sheet_id and sid not in args.sheet_id:
                        continue
                    if entry.get("budget_cell_version") != 1:
                        continue
                    key = (book, sid)
                    if key not in layouts:
                        meta = sync.get_sheet_metadata(token, book, sid)
                        if meta["hidden"]:
                            layouts[key] = None
                        else:
                            layouts[key] = sync.sheet_values(token, book, sid,
                                meta["grid_properties"]["column_count"], header_rows=2)
                        print(f"已读取布局 {group} {sid}", flush=True)
                    values = layouts[key]
                    if values is None:
                        continue
                    names = set(entry["activities"])
                    found = sync.find_activity_rows(values, names, 0)
                    if set(found) != names:
                        raise RuntimeError(f"历史活动未全部定位，停止修复：{sid} {day} {sorted(names - set(found))}")
                    mappings = [({"广告活动": name}, {"row": row + 1}) for name, row in found.items()]
                    sync.assign_budget_rows(values, mappings)
                    mappings = [(r, loc) for r, loc in mappings if loc["budget_row"] != loc["row"] + 3]
                    if not mappings:
                        continue
                    column = int(entry["start_column"])
                    date_row = int(entry["date_row"])
                    if sync.parse_sheet_date(values[date_row][column]) != day:
                        raise RuntimeError(f"历史区块日期发生变化：{sid} {day}")
                    col = sync.column_name(column)
                    low = min(min(loc["row"] + 3, loc["budget_row"]) for _, loc in mappings)
                    high = max(max(loc["row"] + 3, loc["budget_row"]) for _, loc in mappings)
                    address = f"{sid}!{col}{low}:{col}{high}"
                    cells = sync.feishu_request(
                        f"/sheets/v2/spreadsheets/{book}/values/{quote(address, safe='')}", token=token,
                    ).get("data", {}).get("valueRange", {}).get("values", [])
                    def cell(row):
                        i = row - low
                        return cells[i][0] if i < len(cells) and cells[i] else None
                    for row, location in mappings:
                        old_row = location["row"] + 3
                        previous = cell(old_row)
                        row.update(parse_old_budget_value(previous))
                        plans.append({"group": group, "book": book, "sheet_id": sid,
                            "title": entry["sheet_title"], "date": day.isoformat(), "column": column,
                            "report": row, "location": location, "source": f"{sid}!{col}{old_row}",
                            "source_label": sync.cell_value(values[old_row - 1][1]), "source_value": previous,
                            "target": f"{sid}!{col}{location['budget_row']}",
                            "target_before": cell(location["budget_row"]), "verified": False})
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(plans, ensure_ascii=False, indent=2))
        print(f"完成只读预检，{len(plans)} 个预算单元格；清单：{args.output}", flush=True)
        if not args.apply:
            return 0
        for plan in plans:
            sync.write_budget_cells(token, plan["book"], plan["sheet_id"], plan["column"],
                                    [(plan["report"], plan["location"])])
            target = plan["target"]
            actual = sync.feishu_request(
                f"/sheets/v2/spreadsheets/{plan['book']}/values/{quote(target + ':' + target.split('!')[1], safe='')}",
                token=token,
            ).get("data", {}).get("valueRange", {}).get("values", [])
            value = actual[0][0] if actual and actual[0] else None
            expected, is_time, _ = sync.budget_cell_value(plan["report"])
            if not (sync.cell_value(value) == expected if is_time else value is not None and float(value) == expected):
                raise RuntimeError(f"修复回读不一致：{target}")
            plan["verified"] = True
            args.output.write_text(json.dumps(plans, ensure_ascii=False, indent=2))
            print(plan["date"], plan["report"]["广告活动"], target, repr(value), "回读通过", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
