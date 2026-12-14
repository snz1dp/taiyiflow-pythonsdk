#!/usr/bin/env python3
"""通过 8585 端口（xeai SSO 服务直连）获取用户登录会话令牌，用于网关联调。

完整 SSO 流程：
  1. POST /tool/jwt_access_token  用 RSA 私钥签发 JWT 请求令牌（后台调用凭证）
  2. POST /token?type=web         用 JWT 请求令牌为 root 签发 Web 请求登录令牌
  3. POST /sso?websso_token=...   用 Web 请求登录令牌创建用户登录会话 access_token

会话 access_token 即 ssoauth 插件接受的 SSO 令牌，可访问网关 composer 路由。
令牌有时效（idle_duration），过期需重新签发；本脚本每次现签现用。

目标地址均为本机内部服务（127.0.0.1），不涉及外部网络。
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import yaml

XEAIR = "http://127.0.0.1:8585/xeai"
GATEWAY = "http://127.0.0.1:80"
CONFIG = Path.home() / ".snz1dp/config/global.yaml"
# 联调临时令牌文件（非持久凭证），供 TAIYIFLOW_IT_TOKEN_FILE 热更新读取。
TOKEN_FILE = Path("/tmp/it-sso-access-token.txt")  # noqa: S108


def get_rsa_key() -> str:
    cfg = yaml.safe_load(CONFIG.read_text())
    return cfg["appgateway"]["jwt"]["rsakey"]


def issue_jwt_request_token(client: httpx.Client, rsa_key: str, live_seconds: int = 600) -> str:
    """步骤 1：用 RSA 私钥签发 JWT 请求令牌（含 'Bearer ' 前缀）。"""
    resp = client.post(
        f"{XEAIR}/tool/jwt_access_token",
        json={"private_key": rsa_key, "live_seconds": live_seconds, "type": "header"},
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 0:
        raise RuntimeError(f"签发 JWT 请求令牌失败: {body.get('message')}")
    return body["data"]["access_token"]


def issue_web_login_token(client: httpx.Client, jwt_token: str, user: str = "root") -> str:
    """步骤 2：用 JWT 请求令牌为指定用户签发 Web 请求登录令牌。"""
    resp = client.post(
        f"{XEAIR}/token",
        params={"type": "web", "user": user, "idtype": "uname"},
        headers={"Authorization": jwt_token},
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 0:
        raise RuntimeError(f"签发 Web 登录令牌失败: {body.get('message')}")
    return body["data"]


def create_session(client: httpx.Client, jwt_token: str, user: str = "root") -> dict:
    """步骤 3：用 Web 请求登录令牌创建用户登录会话，返回 {access_token, userid, ...}。"""
    web = issue_web_login_token(client, jwt_token, user)
    resp = client.post(f"{XEAIR}/sso", params={"websso_token": web})
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 0:
        raise RuntimeError(f"创建会话失败: {body.get('message')}")
    return body["data"]


def fetch_session_token(user: str = "root") -> str:
    """完整流程：返回可用于网关 ssoauth 的用户登录会话 access_token。"""
    with httpx.Client(timeout=15.0) as client:
        jwt_token = issue_jwt_request_token(client, get_rsa_key())
        session = create_session(client, jwt_token, user)
    return session["access_token"]


def verify_composer(token: str) -> tuple[int, str]:
    """用会话令牌访问网关 composer 路由，返回 (状态码, 响应片段)。"""
    url = f"{GATEWAY}/taiyi/composer/api/v1/config"
    with httpx.Client(timeout=12.0, follow_redirects=False) as client:
        resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        return resp.status_code, ("redirect->login" if "login" in loc else loc[:80])
    return resp.status_code, resp.text[:200]


def main() -> int:
    user = sys.argv[1] if len(sys.argv) > 1 else "root"
    token = fetch_session_token(user)
    print(f"会话 access_token (user={user}): {token}")
    status, body = verify_composer(token)
    print(f"composer /api/v1/config -> {status}: {body}")
    # 写入令牌文件供 SDK 联调使用（TAIYIFLOW_IT_TOKEN_FILE）；联调临时令牌，非持久凭证。
    TOKEN_FILE.write_text(token)
    print(f"已写入 {TOKEN_FILE}")
    return 0 if status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
