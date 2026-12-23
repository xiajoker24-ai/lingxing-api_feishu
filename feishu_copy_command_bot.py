#!/usr/bin/env python3
"""接收飞书“已复制”指令，在 14:55 后补写对应店铺组当天的数据。

飞书事件订阅将 ``im.message.receive_v1`` 推送到本服务。每位允许的发送者
只能触发自己绑定的店铺组，且同一执行日、同一店铺组只会启动一次补写。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import threading
from datetime import date, datetime, time as clock_time, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from get_lingxing_token import load_dotenv
from sync_lingxing_to_feishu import (
    FeishuApiError,
    feishu_request,
    get_tenant_access_token,
    resolve_open_id,
)


PROJECT_DIR = Path(__file__).resolve().parent
STATE_DIR = PROJECT_DIR / "state"
RUNNER = PROJECT_DIR / "run_daily_sync.py"
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")
COMMAND_TEXT = "已复制"
EARLIEST_COMMAND_TIME = clock_time(14, 55)
MAX_REQUEST_BODY_BYTES = 1024 * 1024


class CommandError(RuntimeError):
    """用户可理解的指令拒绝原因。"""


def timestamp() -> str:
    return datetime.now(SHANGHAI_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S %Z%z")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8088, help="监听端口，默认 8088")
    parser.add_argument("--check-config", action="store_true", help="仅校验配置，不启动服务")
    parser.add_argument(
        "--resolve-receiver-open-ids",
        action="store_true",
        help="根据现有两个接收手机号生成 FEISHU_COPY_COMMAND_USERS 配置行",
    )
    return parser.parse_args()


def allowed_senders() -> dict[str, str]:
    """读取 ``open_id:store_group`` 形式的、逗号分隔的白名单。"""
    raw = os.getenv("FEISHU_COPY_COMMAND_USERS", "").strip()
    if not raw:
        raise CommandError(".env 缺少 FEISHU_COPY_COMMAND_USERS。")
    result: dict[str, str] = {}
    for item in raw.split(","):
        open_id, separator, store_group = item.strip().partition(":")
        if not separator or not open_id or store_group not in {"four-stores", "two-stores"}:
            raise CommandError(
                "FEISHU_COPY_COMMAND_USERS 格式必须为 open_id:four-stores,open_id:two-stores。"
            )
        if open_id in result:
            raise CommandError("FEISHU_COPY_COMMAND_USERS 中存在重复 open_id。")
        result[open_id] = store_group
    return result


def event_verification_token() -> str:
    token = os.getenv("FEISHU_EVENT_VERIFICATION_TOKEN", "").strip()
    if not token:
        raise CommandError(".env 缺少 FEISHU_EVENT_VERIFICATION_TOKEN。")
    return token


def state_path(execution_day: date, store_group: str) -> Path:
    return STATE_DIR / f"copy-command_{execution_day.isoformat()}_{store_group}.json"


def lock_path(execution_day: date, store_group: str) -> Path:
    return STATE_DIR / f"copy-command_{execution_day.isoformat()}_{store_group}.lock"


def load_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CommandError(f"无法读取补写状态文件 {path.name}：{error}") from error
    if not isinstance(value, dict):
        raise CommandError(f"补写状态文件 {path.name} 格式无效。")
    return value


def save_state(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def process_is_running(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def extract_text(event: dict[str, Any]) -> str:
    message = event.get("event", {}).get("message", {})
    if message.get("message_type") != "text":
        return ""
    try:
        content = json.loads(str(message.get("content", "{}")))
    except json.JSONDecodeError:
        return ""
    return str(content.get("text", "")).strip()


def sender_open_id(event: dict[str, Any]) -> str:
    sender = event.get("event", {}).get("sender", {})
    return str(sender.get("sender_id", {}).get("open_id", ""))


def send_text(open_id: str, text: str) -> None:
    """尽力回复指令发送者；发送失败不影响已经启动的补写。"""
    try:
        token = get_tenant_access_token(
            os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"]
        )
        feishu_request(
            "/im/v1/messages?receive_id_type=open_id",
            "POST",
            {"receive_id": open_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
            token,
        )
    except (KeyError, FeishuApiError) as error:
        print(f"[{timestamp()}] 机器人回复发送失败：{error}", file=sys.stderr, flush=True)


def run_and_record(
    process: subprocess.Popen[bytes], path: Path, state: dict[str, Any], open_id: str
) -> None:
    """等待子进程结束，将最终状态持久化并通知触发者。"""
    try:
        returncode = process.wait()
    except OSError as error:
        # 保留 running，避免在无法确认结果时不安全地再次写入。
        print(f"[{timestamp()}] 无法等待补写子进程 pid={process.pid}：{error}", file=sys.stderr, flush=True)
        return

    state["status"] = "completed" if returncode == 0 else "failed"
    state["finished_at"] = timestamp()
    state["returncode"] = returncode
    save_state(path, state)
    if returncode == 0:
        send_text(open_id, f"{state['store_group']} 当天数据已补写完成。")
    else:
        send_text(open_id, f"{state['store_group']} 补写失败（退出码 {returncode}），请联系开发人员查看日志。")


def start_fill(event: dict[str, Any]) -> str:
    now = datetime.now(SHANGHAI_TIMEZONE)
    if now.time() < EARLIEST_COMMAND_TIME:
        raise CommandError("请在当天 14:55 后完成复制并发送“已复制”。")

    open_id = sender_open_id(event)
    store_group = allowed_senders().get(open_id)
    if not store_group:
        raise CommandError("你不在补写授权名单中，指令未执行。")
    execution_day = now.date()
    path = state_path(execution_day, store_group)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with lock_path(execution_day, store_group).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = load_state(path)
        if previous:
            status = previous.get("status")
            if status == "completed":
                return f"{store_group} 今天已补写完成，无需重复执行。"
            if status == "running" and process_is_running(previous.get("pid")):
                return f"{store_group} 的补写正在进行中，请稍候。"
            if status == "running":
                # 上次服务在子进程结束前退出，无法确认最终写入结果；禁止自动重试。
                return f"{store_group} 存在一条未确认的补写任务，请联系开发人员核查后再处理。"

        report_day = execution_day - timedelta(days=1)
        command = [
            sys.executable, "-u", "-B", str(RUNNER), "--force",
            "--wait-for-lock", "--store-group", store_group, "--date", report_day.isoformat(),
        ]
        log_dir = PROJECT_DIR / "logs"
        log_dir.mkdir(exist_ok=True)
        log_file = (log_dir / "copy_command_fill.log").open("a", encoding="utf-8")
        process = subprocess.Popen(command, cwd=PROJECT_DIR, stdout=log_file, stderr=subprocess.STDOUT)
        log_file.close()
        state = {
            "execution_day": execution_day.isoformat(),
            "report_day": report_day.isoformat(),
            "store_group": store_group,
            "sender_open_id": open_id,
            "event_id": str(event.get("header", {}).get("event_id", "")),
            "status": "running",
            "pid": process.pid,
            "started_at": timestamp(),
        }
        save_state(path, state)
        watcher = threading.Thread(target=run_and_record, args=(process, path, state, open_id), daemon=True)
        watcher.start()
    return f"已收到“已复制”。正在补写 {store_group} 的当天数据，完成后会通知你。"


class EventHandler(BaseHTTPRequestHandler):
    server_version = "LingxingCopyCommandBot/1.0"

    def log_message(self, format: str, *args: object) -> None:
        print(f"[{timestamp()}] {format % args}", flush=True)

    def send_json(self, status: HTTPStatus, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > MAX_REQUEST_BODY_BYTES:
                raise CommandError("请求体大小无效。")
            payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
            if payload.get("token") != event_verification_token():
                raise CommandError("事件校验失败。")
            if payload.get("type") == "url_verification":
                self.send_json(HTTPStatus.OK, {"challenge": payload.get("challenge", "")})
                return
            if payload.get("header", {}).get("event_type") != "im.message.receive_v1":
                self.send_json(HTTPStatus.OK, {"code": 0})
                return
            if extract_text(payload) != COMMAND_TEXT:
                self.send_json(HTTPStatus.OK, {"code": 0})
                return
            message = start_fill(payload)
            send_text(sender_open_id(payload), message)
            self.send_json(HTTPStatus.OK, {"code": 0})
        except (CommandError, json.JSONDecodeError, ValueError) as error:
            print(f"[{timestamp()}] 已拒绝指令：{error}", file=sys.stderr, flush=True)
            # 仅在能可靠识别到授权发送者时回执，避免对伪造请求发送消息。
            try:
                open_id = sender_open_id(payload)  # type: ignore[has-type]
                if open_id and open_id in allowed_senders():
                    send_text(open_id, str(error))
            except (UnboundLocalError, CommandError):
                pass
            self.send_json(HTTPStatus.BAD_REQUEST, {"code": 1, "msg": str(error)})

    def do_GET(self) -> None:
        self.send_json(HTTPStatus.NOT_FOUND, {"code": 404, "msg": "POST event endpoint only"})


def main() -> int:
    args = parse_args()
    load_dotenv(PROJECT_DIR / ".env")
    if args.resolve_receiver_open_ids:
        try:
            token = get_tenant_access_token(
                os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"]
            )
            four_stores_user = resolve_open_id(token, os.environ["FEISHU_RECEIVER_PHONE"])
            two_stores_user = resolve_open_id(token, os.environ["FEISHU_RECEIVER_PHONE1"])
        except (KeyError, FeishuApiError) as error:
            print(f"无法解析接收人 open_id：{error}", file=sys.stderr)
            return 2
        print(
            "FEISHU_COPY_COMMAND_USERS="
            f"{four_stores_user}:four-stores,{two_stores_user}:two-stores"
        )
        return 0
    try:
        allowed = allowed_senders()
        event_verification_token()
        for key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
            if not os.getenv(key):
                raise CommandError(f".env 缺少 {key}。")
    except CommandError as error:
        print(error, file=sys.stderr)
        return 2
    if args.check_config:
        print(f"配置有效：{len(allowed)} 位授权用户。")
        return 0

    server = ThreadingHTTPServer((args.host, args.port), EventHandler)
    print(f"[{timestamp()}] 飞书复制指令机器人已监听 http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
