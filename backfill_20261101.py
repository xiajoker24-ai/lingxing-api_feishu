#!/usr/bin/env python3
"""补写 2026-11-01 到现有最右侧五列数据区块，不检查复制关系。"""
from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import sync_lingxing_to_feishu as sync
from get_lingxing_token import get_access_token, load_dotenv, LingxingTokenError

ROOT = Path(__file__).resolve().parent
REPORT_DAY = date(2026, 11, 1)
GROUPS = ("four-stores", "two-stores")
STATE_DIR = ROOT / "state" / "backfill-20261101"


def rightmost_block(values, report_day):
    """按指标标题找现有最右侧区块；日期可不同或为空，不要求相邻副本。"""
    expected = tuple(sync.cell_value(v).casefold() for v in sync.METRIC_HEADERS)
    blocks = []
    for row_index, row in enumerate(values[:20]):
        if row_index == 0:
            continue
        for col in range(2, len(row) - 4):
            if tuple(sync.cell_value(v).casefold() for v in row[col:col + 5]) == expected:
                old = values[row_index - 1][col] if col < len(values[row_index - 1]) else None
                blocks.append((row_index - 1, col, sync.parse_sheet_date(old)))
    if not blocks:
        raise sync.FeishuApiError("未找到完整的五列指标标题，拒绝猜测写入位置。")
    right = max(block[1] for block in blocks)
    matches = [block for block in blocks if block[1] == right]
    if len(matches) != 1:
        raise sync.FeishuApiError("最右侧数据区块不唯一，无法确定日期标题行。")
    block = matches[0]
    date_row, col, _ = block
    if any(sync.cell_value(v) for v in values[date_row + 1][col + 5:]):
        raise sync.FeishuApiError("右侧还有不完整或无法识别的指标标题，拒绝回退覆盖较早区块。")
    if any(sync.parse_sheet_date(v) for v in values[date_row][col + 5:]):
        raise sync.FeishuApiError("右侧还有日期区块但指标标题不完整，拒绝覆盖较早区块。")
    return block


def report_file(group):
    """优先保留当日定时取数快照，避免事后 lastOverBudgetAt 改变。"""
    candidates = [
        ROOT / "state" / f"daily-report-{group}_{REPORT_DAY.isoformat()}.json",
        STATE_DIR / f"report-{group}.json",
    ]
    return next((p for p in candidates if p.is_file()), None)


def backfill_checkpoint(group, day, book):
    return STATE_DIR / f"{group}_{day.isoformat()}_{book}.json"


def worker(group, dry_run=False, refresh=False):
    selected = None if refresh else report_file(group)
    arguments = [str(ROOT / "sync_lingxing_to_feishu.py"),
                 "--store-group", group, "--date", REPORT_DAY.isoformat(),
                 "--write-all-sheets", "--no-notify"]
    if selected:
        print(f"{group} 使用快照：{selected}", flush=True)
        arguments.extend(["--report-file", str(selected)])
    else:
        print(f"{group} 实时获取 2026-11-01 日报；历史超预算时间以接口现存值为准。", flush=True)
        arguments.extend(["--save-report", str(STATE_DIR / f"report-{group}.json")])
    if dry_run:
        arguments.append("--dry-run")
    # 仅在本补录子进程中替换两个入口；正常定时脚本保持原有校验及断点。
    original = (sync.find_rightmost_prepared_block, sync.checkpoint_file, sys.argv)
    try:
        sync.find_rightmost_prepared_block = rightmost_block
        sync.checkpoint_file = backfill_checkpoint
        sys.argv = arguments
        return sync.main()
    finally:
        sync.find_rightmost_prepared_block, sync.checkpoint_file, sys.argv = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store-group", choices=GROUPS, action="append", help="省略时同步两组，可重复指定")
    parser.add_argument("--dry-run", action="store_true", help="只取数和预检，不写飞书，不发送消息")
    parser.add_argument("--refresh-report", action="store_true", help="放弃已有日报快照，重新实时取数")
    parser.add_argument("--_worker", choices=GROUPS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args._worker:
        return worker(args._worker, args.dry_run, args.refresh_report)
    groups = tuple(dict.fromkeys(args.store_group or GROUPS))
    print("补录日期：2026-11-01；覆盖各页签现有最右侧五列数据区块（包括日期）。", flush=True)
    print("跳过复制关系校验，保留活动匹配、预算标签定位、隐藏页签过滤和写后回读。", flush=True)
    processes = []
    try:
        with (ROOT / ".daily_sync.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("已有同步任务正在运行，请等待结束后再执行本脚本。", flush=True)
                return 1
            load_dotenv(ROOT / ".env")
            environment = os.environ.copy()
            if args.refresh_report or any(report_file(group) is None for group in groups):
                try:
                    result = get_access_token(os.environ["LINGXING_APP_ID"], os.environ["LINGXING_APP_SECRET"])
                except (KeyError, LingxingTokenError) as error:
                    print(f"获取领星令牌失败：{error}", flush=True)
                    return 1
                token = result.get("data", {}).get("access_token")
                if str(result.get("code")) != "200" or not token:
                    print("领星未返回有效令牌，未执行补录。", flush=True)
                    return 1
                environment["LINGXING_ACCESS_TOKEN"] = token
            failures = []
            try:
                for group in groups:
                    command = [sys.executable, "-u", "-B", str(Path(__file__).resolve()), "--_worker", group]
                    if args.dry_run:
                        command.append("--dry-run")
                    if args.refresh_report:
                        command.append("--refresh-report")
                    processes.append((group, subprocess.Popen(command, cwd=ROOT, env=environment)))
                for group, process in processes:
                    code = process.wait()
                    print(f"{group} 补录{'预检' if args.dry_run else ''}退出码：{code}", flush=True)
                    if code:
                        failures.append(group)
            finally:
                # 中断时先结束子进程，再释放与定时任务共用的锁。
                for _, process in processes:
                    if process.poll() is None:
                        process.terminate()
                for _, process in processes:
                    process.wait()
            return 1 if failures else 0
    except KeyboardInterrupt:
        print("补录已中断，可使用相同命令从独立断点继续。", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
