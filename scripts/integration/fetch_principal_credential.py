#!/usr/bin/env python3
"""获取协同主体的 tyac- 接入凭证（明文），用于协同 Worker 网关联调。

背景（对应联调项 #22）：
  协同 Worker 链路要求 assistant/agentbot 主体携带 tyac- 接入凭证，
  SSO 会话令牌不覆盖该链路。凭证明文只在签发/重置时返回一次，
  后端仅存 SHA-256 哈希（taiyiflow-dev: services/agent_principal/crud.py）。

获取方式（二选一，均走网关 composer 路由 + SSO 会话令牌）：
  - 首次签发：POST /api/v1/agents/client/principals/{id}/credential
    （已签发过时返回 409，需改用重置）
  - 重置：POST /api/v1/agents/client/principals/{id}/credential/reset
    （旧凭证立即失效并踢线）

用法：
  python fetch_principal_credential.py <principal_id> [--reset]

  不带 --reset 时先尝试签发；409 时提示改用 --reset。
  带 --reset 时直接重置（会踢掉该主体的旧凭证连接）。

凭证写入 /tmp/it-tyac-credential.txt 供 TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL
读取；终端只打印前 12 字符 hint，不回显明文。
目标地址为本机内部服务（127.0.0.1），不涉及外部网络。
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx

from fetch_sso_token import fetch_session_token, get_rsa_key, issue_jwt_request_token  # noqa: PLC0415

GATEWAY = "http://127.0.0.1:80/taiyi/composer"
CREDENTIAL_FILE = Path("/tmp/it-tyac-credential.txt")  # noqa: S108


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _token_from(body: dict) -> str | None:
    """兼容裸模型与 {code, data} 包封两种响应形态，取出 token 字段。"""
    token = body.get("token")
    if isinstance(token, str) and token:
        return token
    data = body.get("data")
    if isinstance(data, dict) and isinstance(data.get("token"), str):
        return data["token"]
    return None


def issue_credential(client: httpx.Client, principal_id: str, session_token: str) -> tuple[bool, str]:
    """尝试首次签发；返回 (是否成功, 明文或错误说明)。409 表示已签发过。"""
    url = f"{GATEWAY}/api/v1/agents/client/principals/{principal_id}/credential"
    resp = client.post(url, headers=_headers(session_token))
    if resp.status_code == 409:
        return False, "已签发过接入凭证（409），需使用 --reset 重置"
    resp.raise_for_status()
    token = _token_from(resp.json())
    if token is None:
        return False, f"签发响应缺少 token 字段: {resp.text[:200]}"
    return True, token


def reset_credential(client: httpx.Client, principal_id: str, session_token: str) -> str:
    """重置凭证，返回新明文（旧凭证立即失效并踢线）。"""
    url = f"{GATEWAY}/api/v1/agents/client/principals/{principal_id}/credential/reset"
    resp = client.post(url, headers=_headers(session_token))
    resp.raise_for_status()
    token = _token_from(resp.json())
    if token is None:
        raise RuntimeError(f"重置响应缺少 token 字段: {resp.text[:200]}")
    return token


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    principal_id = sys.argv[1]
    do_reset = "--reset" in sys.argv[2:]

    session_token = fetch_session_token("root")
    with httpx.Client(timeout=15.0) as client:
        if do_reset:
            token = reset_credential(client, principal_id, session_token)
            action = "重置"
        else:
            ok, result = issue_credential(client, principal_id, session_token)
            if not ok:
                print(result)
                return 1
            token = result
            action = "签发"

    if not token.startswith("tyac-"):
        print(f"异常：返回的凭证缺少 tyac- 前缀，拒绝写入")
        return 1
    CREDENTIAL_FILE.write_text(token)
    print(f"{action}成功：hint={token[:12]}（明文不回显），已写入 {CREDENTIAL_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
