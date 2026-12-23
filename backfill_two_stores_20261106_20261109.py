#!/usr/bin/env python3
"""两店铺 2026-11-06 至 11-09 补录：从左到右覆盖最右侧二十列，不校验复制关系。"""
from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import sync_lingxing_to_feishu as sync
from get_lingxing_token import LingxingTokenError, get_access_token, load_dotenv

ROOT = Path(__file__).resolve().parent
GROUP = "two-stores"
DAYS = tuple(date(2026, 11, 6) + timedelta(days=i) for i in range(4))
STATE_DIR = ROOT / "state" / "backfill-two-stores-20261106-20261109"


def select_block(values, report_day):
    """仅按完整指标标题定位右侧四个连续区块；不要求日期相同或存在复制关系。"""
    if report_day not in DAYS:
        raise sync.FeishuApiError("本脚本只允许补录 2026-11-06 至 2026-11-09。")
    expected = tuple(sync.cell_value(v).casefold() for v in sync.METRIC_HEADERS)
    blocks = []
    for r, row in enumerate(values[:20]):
        if r == 0:
            continue
        for col in range(2, len(row) - 4):
            if tuple(sync.cell_value(v).casefold() for v in row[col:col + 5]) == expected:
                blocks.append((r - 1, col))
    if not blocks:
        raise sync.FeishuApiError("没有找到完整的五列指标标题，拒绝猜测写入范围。")
    right = max(col for _, col in blocks)
    candidates = [(r, c) for r, c in blocks if c == right]
    if len(candidates) != 1:
        raise sync.FeishuApiError("最右侧指标标题行不唯一，无法确定写入范围。")
    date_row, _ = candidates[0]
    if any(sync.cell_value(v) for v in values[date_row + 1][right + 5:]):
        raise sync.FeishuApiError("右侧还有不完整指标标题，拒绝回退覆盖较早区块。")
    if any(sync.parse_sheet_date(v) for v in values[date_row][right + 5:]):
        raise sync.FeishuApiError("右侧还有日期区块但指标标题不完整，拒绝覆盖较早区块。")
    starts = [right - 15 + 5 * i for i in range(4)]
    if starts[0] < 2 or any((date_row, col) not in blocks for col in starts):
        raise sync.FeishuApiError("最右侧二十列必须包含四个连续完整的五列指标区块。")
    col = starts[DAYS.index(report_day)]
    old = values[date_row][col] if col < len(values[date_row]) else None
    return date_row, col, sync.parse_sheet_date(old)


def report_file(day):
    candidates = [ROOT / "state" / f"daily-report-{GROUP}_{day.isoformat()}.json",
                  STATE_DIR / f"report-{day.isoformat()}.json"]
    return next((p for p in candidates if p.is_file()), None)


def checkpoint_file(group, day, book):
    return STATE_DIR / f"{group}_{day.isoformat()}_{book}.json"


def worker(day, dry_run=False):
    if day not in DAYS:
        raise ValueError("不支持的补录日期")
    selected = report_file(day)
    argv = [str(ROOT / "sync_lingxing_to_feishu.py"), "--store-group", GROUP,
            "--date", day.isoformat(), "--write-all-sheets", "--no-notify"]
    if selected:
        print(f"{day} 复用日报快照：{selected}", flush=True)
        argv.extend(["--report-file", str(selected)])
    else:
        print(f"{day} 没有快照，将实时取数；接口最近一次超预算时间不属于该日时填当天花费。", flush=True)
        argv.extend(["--save-report", str(STATE_DIR / f"report-{day.isoformat()}.json")])
    if dry_run:
        argv.append("--dry-run")
    original = (sync.find_rightmost_prepared_block, sync.checkpoint_file, sys.argv)
    try:
        sync.find_rightmost_prepared_block = select_block
        sync.checkpoint_file = checkpoint_file
        sys.argv = argv
        return sync.main()
    finally:
        sync.find_rightmost_prepared_block, sync.checkpoint_file, sys.argv = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只取数及预检，不写飞书、不发消息")
    parser.add_argument("--_worker", type=date.fromisoformat, choices=DAYS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args._worker:
        return worker(args._worker, args.dry_run)
    print("仅补两店铺：最右侧四个五列区块，从左到右写 11/06、11/07、11/08、11/09。", flush=True)
    print("覆盖这些区块的日期及指标；不插入列、不检查复制关系、不发送私聊。", flush=True)
    failures = []
    try:
        with (ROOT / ".daily_sync.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("已有同步任务运行，请等待结束后再执行。", flush=True)
                return 1
            load_dotenv(ROOT / ".env")
            for day in DAYS:
                environment = os.environ.copy()
                if report_file(day) is None:
                    # 每个日期开始前获取新令牌，避免长时间补录复用过期令牌。
                    try:
                        result = get_access_token(os.environ["LINGXING_APP_ID"], os.environ["LINGXING_APP_SECRET"])
                    except (KeyError, LingxingTokenError) as e:
                        print(f"{day} 鉴权失败：{e}；继续检查后续日期。", flush=True)
                        failures.append(day.isoformat())
                        continue
                    token = result.get("data", {}).get("access_token")
                    if str(result.get("code")) != "200" or not token:
                        print(f"{day} 没有取得有效令牌，跳过该日期。", flush=True)
                        failures.append(day.isoformat())
                        continue
                    environment["LINGXING_ACCESS_TOKEN"] = token
                command = [sys.executable, "-u", "-B", str(Path(__file__).resolve()), "--_worker", day.isoformat()]
                if args.dry_run:
                    command.append("--dry-run")
                process = subprocess.Popen(command, cwd=ROOT, env=environment)
                try:
                    code = process.wait()
                finally:
                    # 先停止子进程，再释放与定时任务共用的锁。
                    if process.poll() is None:
                        process.terminate()
                    process.wait()
                print(f"{day} {'预检' if args.dry_run else '补录'}退出码：{code}", flush=True)
                if code:
                    failures.append(day.isoformat())
            if failures:
                print("部分日期未全部完成：" + "、".join(failures) + "；相同命令可从独立断点继续。", flush=True)
                return 1
            print("四天两店铺" + ("预检通过。" if args.dry_run else "补录完成并回读通过。"), flush=True)
            return 0
    except KeyboardInterrupt:
        print("已中断，可使用相同命令续跑；续跑前请保持右侧二十列位置不变。", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
