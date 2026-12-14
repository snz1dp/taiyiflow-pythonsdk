#!/usr/bin/env python3
"""协同 WS 握手探针（联调项 #22）：验证 tyac- 接入凭证能否通过网关建连。

用 CollaborationPlugin 以 tyac- 凭证建立协同连接，等待 connection.ready，
打印平台解析出的 principal_id 后关闭。凭证只经 X-Taiyi-Principal-Credential
头发送，不进入 URL 与日志。

环境变量：
  TAIYIFLOW_BASE_URL                网关 composer 地址
  TAIYIFLOW_API_KEY                 SSO 会话令牌（或 TAIYIFLOW_IT_TOKEN_FILE）
  TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL tyac- 接入凭证明文
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path


async def main() -> int:
    base_url = os.environ.get("TAIYIFLOW_BASE_URL", "").strip()
    token_file = os.environ.get("TAIYIFLOW_IT_TOKEN_FILE", "").strip()
    credential = os.environ.get("TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL", "").strip()
    if not base_url or not credential.startswith("tyac-"):
        print("需要 TAIYIFLOW_BASE_URL 与 tyac- 前缀的 TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL")
        return 2

    def _token() -> str:
        if token_file:
            try:
                return Path(token_file).read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return os.environ.get("TAIYIFLOW_API_KEY", "")

    from taiyiagent.collaboration.client import (  # noqa: PLC0415
        ROLE_COLLABORATION_WORKER,
        CollaborationPlugin,
    )

    plugin = CollaborationPlugin(
        base_url,
        access_token=_token,
        role=ROLE_COLLABORATION_WORKER,
        client_id="py-it-handshake-probe",
        device_id="py-it-handshake-probe-dev",
        credential_headers={"X-Taiyi-Principal-Credential": credential},
        client_type="assistant",
    )

    async def on_ready(payload: dict) -> None:
        print(f"connection.ready: principal_id={payload.get('principal_id')}")

    plugin.on_connection_ready(on_ready)

    def on_error(error: Exception) -> None:
        print(f"connection.error: {error}")

    def on_kicked(reason: str) -> None:
        print(f"connection.kicked: {reason}")

    plugin.on_connection_error(on_error)
    plugin.on_kicked(on_kicked)

    await plugin.start()
    try:
        deadline = asyncio.get_running_loop().time() + 20.0
        while not plugin.is_connected:
            if asyncio.get_running_loop().time() >= deadline:
                print(f"握手超时；last_connection_error={plugin.last_connection_error}")
                return 1
            await asyncio.sleep(0.1)
        print(f"握手成功：principal_id={plugin.principal_id}")
        return 0
    finally:
        await plugin.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
