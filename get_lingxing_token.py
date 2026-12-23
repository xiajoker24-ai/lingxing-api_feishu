#!/usr/bin/env python3
"""请求领星 OpenAPI access_token。

使用方式：
  export LINGXING_APP_ID='ak_xxx'
  export LINGXING_APP_SECRET='xxx'
  python3 get_lingxing_token.py

也可将同名配置放入 .env 文件（该文件已被 .gitignore 忽略）。
"""

from __future__ import annotations

import json
import os
import random
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


TOKEN_ENDPOINT = "https://openapi.lingxing.com/api/auth-server/oauth/access-token"
TIMEOUT_SECONDS = 30
TOKEN_MAX_ATTEMPTS = 5
PUBLIC_IP_ENDPOINT = "https://toolbox.lingxing.com/api/getIp"


class LingxingTokenError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


def load_dotenv(path: Path) -> None:
    """加载简单的 KEY=VALUE .env 文件，且不覆盖已有环境变量。"""
    if not path.is_file():
        return

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def get_access_token(app_id: str, app_secret: str) -> dict:
    # 领星该鉴权接口使用 POST，参数以 Query String 传递。
    query = urlencode({"appId": app_id, "appSecret": app_secret})
    request = Request(f"{TOKEN_ENDPOINT}?{query}", method="POST")
    request.add_header("Accept", "application/json")

    for attempt in range(TOKEN_MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            transient = error.code in {408, 429, 500, 502, 503, 504}
            if not transient or attempt + 1 == TOKEN_MAX_ATTEMPTS:
                raise LingxingTokenError(
                    f"领星令牌请求失败：HTTP {error.code} {detail}",
                    status=error.code,
                    detail=detail,
                ) from error
        except (URLError, TimeoutError) as error:
            if attempt + 1 == TOKEN_MAX_ATTEMPTS:
                raise LingxingTokenError(f"领星令牌网络请求失败：{error}") from error
        delay = min(12.0, 1.5 * (2 ** attempt)) + random.uniform(0.1, 0.5)
        print(
            f"领星令牌临时错误，{delay:.1f} 秒后重试（{attempt + 2}/{TOKEN_MAX_ATTEMPTS}）",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(delay)
    raise LingxingTokenError("领星令牌请求重试耗尽。")


def get_public_ip() -> str | None:
    """使用领星官方IP查询接口获取白名单应配置的公网IP。"""
    try:
        request = Request(PUBLIC_IP_ENDPOINT, headers={"Accept": "application/json"})
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
        text = str(result.get("data") or "")
        return text.rsplit(":", 1)[-1].strip() or None
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return None


def main() -> int:
    load_dotenv(Path(__file__).with_name(".env"))
    app_id = os.getenv("LINGXING_APP_ID")
    app_secret = os.getenv("LINGXING_APP_SECRET")

    if not app_id or not app_secret:
        print("请设置 LINGXING_APP_ID 和 LINGXING_APP_SECRET，或在 .env 中配置。", file=sys.stderr)
        return 2

    try:
        result = get_access_token(app_id, app_secret)
    except LingxingTokenError as error:
        print(str(error), file=sys.stderr)
        if error.status == 403 and "not allowed" in error.detail.casefold():
            public_ip = get_public_ip()
            suffix = f"（当前公网IP：{public_ip}）" if public_ip else ""
            print(f"当前公网IP未加入领星开放平台白名单{suffix}。", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    # 领星接口的 code 在不同响应中可能是整数 200 或字符串 "200"。
    if str(result.get("code")) == "200" and result.get("data", {}).get("access_token"):
        return 0

    print("未获取到 access_token。请确认 AppId/AppSecret 和当前机器公网 IP 已加入白名单。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
