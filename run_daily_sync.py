#!/usr/bin/env python3
"""由 macOS launchd 在 UTC+8 每天 14:55 启动两组领星飞书同步。"""

from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from get_lingxing_token import (
    LingxingTokenError,
    get_access_token,
    get_public_ip,
    load_dotenv,
)


PROJECT_DIR = Path(__file__).resolve().parent
SYNC_SCRIPT = PROJECT_DIR / "sync_lingxing_to_feishu.py"
LOCK_FILE = PROJECT_DIR / ".daily_sync.lock"
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")
SCHEDULE_HOUR = 14
SCHEDULE_MINUTE = 55
STORE_GROUPS = ("four-stores", "two-stores")
TRANSIENT_FAILURE_EXIT_CODE = 75
MAX_GROUP_RETRIES = 2
GROUP_RETRY_DELAYS = (10, 30)


def timestamp() -> str:
    return datetime.now(SHANGHAI_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %Z%z")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="执行四店铺和两店铺的每日飞书同步")
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略 14:55 时间校验，仅供人工测试或补跑",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="实时获取领星数据并预检飞书，但不写入或发送消息",
    )
    parser.add_argument(
        "--store-group",
        action="append",
        choices=STORE_GROUPS,
        help="只同步指定店铺组；可重复提供。省略时同步全部店铺组",
    )
    parser.add_argument(
        "--date",
        type=lambda value: datetime.strptime(value, "%Y-%m-%d").date(),
        help="覆盖数据日期（YYYY-MM-DD）；省略时为东八区当天的上一自然日",
    )
    parser.add_argument(
        "--wait-for-lock",
        action="store_true",
        help="等待已有同步结束后再执行；供机器人排队补写使用",
    )
    return parser.parse_args()


def shared_access_token(app_id: str, app_secret: str) -> str | None:
    """每轮启动前获取新令牌，避免长任务续跑时复用过期令牌。"""
    try:
        token_result = get_access_token(app_id, app_secret)
    except LingxingTokenError as error:
        print(f"[{timestamp()}] {error}", flush=True)
        if error.status == 403 and "not allowed" in error.detail.casefold():
            public_ip = get_public_ip()
            suffix = f"：{public_ip}" if public_ip else ""
            print(
                f"[{timestamp()}] 当前公网IP未加入领星开放平台白名单{suffix}。"
                "请在领星ERP开放接口后台更新IP白名单后重跑。",
                flush=True,
            )
        return None
    access_token = token_result.get("data", {}).get("access_token")
    if str(token_result.get("code")) != "200" or not access_token:
        print(f"[{timestamp()}] 领星令牌响应无有效access_token：{token_result.get('msg') or token_result.get('message')}", flush=True)
        return None
    return str(access_token)


def start_groups(
    groups: tuple[str, ...], report_day: date, dry_run: bool, access_token: str,
) -> list[tuple[str, subprocess.Popen[bytes]]]:
    child_environment = os.environ.copy()
    child_environment["LINGXING_ACCESS_TOKEN"] = access_token
    processes: list[tuple[str, subprocess.Popen[bytes]]] = []
    for store_group in groups:
        command = [
            sys.executable, "-u", "-B", str(SYNC_SCRIPT),
            "--store-group", store_group, "--date", report_day.isoformat(),
            "--write-all-sheets",
            "--save-report", str(PROJECT_DIR / "state" / f"daily-report-{store_group}_{report_day.isoformat()}.json"),
        ]
        if dry_run:
            command.append("--dry-run")
        print(f"[{timestamp()}] 开始同步 {store_group}", flush=True)
        processes.append((
            store_group,
            subprocess.Popen(command, cwd=PROJECT_DIR, env=child_environment),
        ))
    return processes


def wait_groups(
    processes: list[tuple[str, subprocess.Popen[bytes]]],
) -> tuple[list[tuple[str, int]], list[str]]:
    failures: list[tuple[str, int]] = []
    retryable: list[str] = []
    for store_group, process in processes:
        returncode = process.wait()
        if returncode == TRANSIENT_FAILURE_EXIT_CODE:
            retryable.append(store_group)
            print(f"[{timestamp()}] {store_group} 飞书临时错误，准备从断点续跑。", flush=True)
        elif returncode:
            failures.append((store_group, returncode))
            print(f"[{timestamp()}] {store_group} 同步失败，退出码 {returncode}；另一组不受影响。", flush=True)
        else:
            print(f"[{timestamp()}] {store_group} 同步完成", flush=True)
    return failures, retryable


def main() -> int:
    args = parse_args()
    now = datetime.now(SHANGHAI_TIMEZONE)
    # 业务口径固定为“东八区执行日的上一自然日”。在任务开始时只计算一次，
    # 再显式传给两组，避免第一组执行跨过美西午夜后第二组日期发生变化。
    report_day = args.date or (now.date() - timedelta(days=1))
    store_groups = tuple(args.store_group) if args.store_group else STORE_GROUPS
    print(f"[{timestamp()}] 每日同步任务启动", flush=True)
    print(f"[{timestamp()}] 本次统一数据日期：{report_day.isoformat()}（UTC+8 上一日）", flush=True)

    if not args.force and (now.hour, now.minute) != (SCHEDULE_HOUR, SCHEDULE_MINUTE):
        print(
            f"[{timestamp()}] 当前不是 UTC+8 14:55，为避免非计划时间取数，本次跳过。",
            flush=True,
        )
        return 0

    LOCK_FILE.touch(exist_ok=True)
    with LOCK_FILE.open("r+") as lock:
        try:
            lock_flags = fcntl.LOCK_EX if args.wait_for_lock else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, lock_flags)
        except BlockingIOError:
            print(f"[{timestamp()}] 已有同步任务正在运行，本次不重复启动。", flush=True)
            return 0

        # 两组共用一次令牌申请，避免同一秒重复请求领星鉴权接口。
        load_dotenv(PROJECT_DIR / ".env")
        app_id = os.getenv("LINGXING_APP_ID")
        app_secret = os.getenv("LINGXING_APP_SECRET")
        if not app_id or not app_secret:
            print(f"[{timestamp()}] .env 缺少 LINGXING_APP_ID 或 LINGXING_APP_SECRET。", flush=True)
            return 1
        access_token = shared_access_token(app_id, app_secret)
        if not access_token:
            return 1

        # 两组必须在 14:55 同时开始实时取数，不能让两店铺等待四店铺写完后再取数。
        failures, retryable = wait_groups(start_groups(store_groups, report_day, args.dry_run, access_token))
        for retry_number in range(1, MAX_GROUP_RETRIES + 1):
            if not retryable:
                break
            delay = GROUP_RETRY_DELAYS[retry_number - 1]
            print(
                f"[{timestamp()}] {', '.join(retryable)} 将在 {delay} 秒后第 {retry_number} 次断点续跑；"
                f"数据日期仍为 {report_day.isoformat()}。",
                flush=True,
            )
            time.sleep(delay)
            access_token = shared_access_token(app_id, app_secret)
            if not access_token:
                failures.extend((group, TRANSIENT_FAILURE_EXIT_CODE) for group in retryable)
                break
            resumed_groups = tuple(retryable)
            new_failures, retryable = wait_groups(
                start_groups(resumed_groups, report_day, args.dry_run, access_token)
            )
            failures.extend(new_failures)
        else:
            failures.extend((group, TRANSIENT_FAILURE_EXIT_CODE) for group in retryable)

    if failures:
        detail = "、".join(f"{group}(退出码{code})" for group, code in failures)
        print(f"[{timestamp()}] 每日同步结束，失败：{detail}", flush=True)
        return 1
    print(f"[{timestamp()}] 每日同步全部完成", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
