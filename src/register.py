"""
OpenRouter 全自动注册脚本
用法: uv run python src/register.py [--solver yescaptcha|selfhost] [--solver-api URL] [--count N]
"""

import argparse
import asyncio
import json
import os
import random
import re
import string
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).parent))
from mail_sdk.client import AsyncMailClient

load_dotenv()

# ── 配置 ──────────────────────────────────────────────────────────────────────
YESCAPTCHA_KEY = os.environ["YESCAPTCHA_CLIENT_KEY"]

CLERK_BASE   = "https://clerk.openrouter.ai/v1"
CLERK_PARAMS = {"__clerk_api_version": "2025-11-10", "_clerk_js_version": "5.125.7"}
TURNSTILE_SITEKEY  = "0x4AAAAAAAWXJGBD7bONzLBd"
TURNSTILE_PAGE_URL = "https://openrouter.ai/sign-up"

CLERK_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://openrouter.ai",
    "Referer": "https://openrouter.ai/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/146.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

ACCOUNTS_FILE = Path("accounts.json")

# solver 配置（由 argparse 在 __main__ 里写入）
SOLVER: str = "yescaptcha"
SOLVER_API: str = ""
# ─────────────────────────────────────────────────────────────────────────────


def gen_password(length: int = 14) -> str:
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pwd = "".join(random.choices(chars, k=length))
        if (any(c.isupper() for c in pwd)
                and any(c.islower() for c in pwd)
                and any(c.isdigit() for c in pwd)
                and any(c in "!@#$%^&*" for c in pwd)):
            return pwd


# ── 临时邮箱 ──────────────────────────────────────────────────────────────────

async def create_temp_mailbox(mail_client: AsyncMailClient) -> str:
    """返回 email address"""
    return await mail_client.generate_email()


async def poll_for_verify_link(
    mail_client: AsyncMailClient,
    address: str,
    timeout: int = 90,
    interval: int = 5,
) -> str:
    """轮询邮箱，返回 Clerk 验证链接"""
    deadline = asyncio.get_event_loop().time() + timeout
    seen_ids: set = set()

    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(interval)
        emails = await mail_client.get_emails(address)

        for msg in emails:
            if msg.id in seen_ids:
                continue
            seen_ids.add(msg.id)

            body = (msg.body_html or msg.body_text
                    or msg.raw.get("content", "")
                    or msg.raw.get("html_content", ""))
            link = _extract_verify_link(body)
            if link:
                return link

        print("  [mail] 等待验证邮件...", flush=True)

    raise TimeoutError("等待验证邮件超时（90s）")


def _extract_verify_link(body: str) -> str | None:
    if not body:
        return None
    # 反转义 HTML 实体
    body = body.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    patterns = [
        r'href=["\']?(https://clerk\.openrouter\.ai/v1/verify\?[^"\'>\s]+)',
        r'(https://clerk\.openrouter\.ai/v1/verify\?[^\s"\'<>]+)',
    ]
    for pat in patterns:
        m = re.search(pat, body)
        if m:
            return m.group(1)


# ── CAPTCHA Solvers ───────────────────────────────────────────────────────────

async def solve_turnstile(client: httpx.AsyncClient) -> str:
    if SOLVER == "selfhost":
        return await _solve_selfhost(client)
    return await _solve_yescaptcha(client)


async def _solve_yescaptcha(client: httpx.AsyncClient) -> str:
    yc = "https://api.yescaptcha.com"
    resp = await client.post(f"{yc}/createTask", json={
        "clientKey": YESCAPTCHA_KEY,
        "task": {
            "type": "TurnstileTaskProxyless",
            "websiteURL": TURNSTILE_PAGE_URL,
            "websiteKey": TURNSTILE_SITEKEY,
        },
    }, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errorId"):
        raise RuntimeError(f"YesCaptcha createTask: {data}")

    task_id = data["taskId"]
    print(f"  [captcha] task_id={task_id}", flush=True)

    for _ in range(40):
        await asyncio.sleep(3)
        r = await client.post(f"{yc}/getTaskResult", json={
            "clientKey": YESCAPTCHA_KEY,
            "taskId": task_id,
        }, timeout=30)
        r.raise_for_status()
        result = r.json()
        if result.get("status") == "ready":
            token = result["solution"]["token"]
            print(f"  [captcha] 成功，token 长度={len(token)}", flush=True)
            return token
        if result.get("errorId"):
            raise RuntimeError(f"YesCaptcha error: {result}")

    raise TimeoutError("YesCaptcha 超时")


async def _solve_selfhost(client: httpx.AsyncClient) -> str:
    """调用自托管 Turnstile solver（D3vin 风格 API）"""
    base = SOLVER_API.rstrip("/")

    # 1. 提交任务
    resp = await client.get(
        f"{base}/turnstile",
        params={"url": TURNSTILE_PAGE_URL, "sitekey": TURNSTILE_SITEKEY},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("errorId"):
        raise RuntimeError(f"Selfhost createTask error: {data}")

    task_id = data["taskId"]
    print(f"  [captcha] selfhost task_id={task_id}", flush=True)

    # 2. 轮询结果
    for _ in range(60):
        await asyncio.sleep(3)
        r = await client.get(f"{base}/result", params={"id": task_id}, timeout=15)
        r.raise_for_status()
        result = r.json()

        if result.get("errorId"):
            raise RuntimeError(f"Selfhost solver error: {result}")
        if result.get("status") == "ready":
            token = result["solution"]["token"]
            print(f"  [captcha] 成功，token 长度={len(token)}", flush=True)
            return token
        # status == "processing" 继续等

    raise TimeoutError("Selfhost solver 超时")


# ── Clerk API ─────────────────────────────────────────────────────────────────

async def clerk_get(path: str, session: httpx.AsyncClient) -> dict:
    r = await session.get(
        f"{CLERK_BASE}{path}", params=CLERK_PARAMS, headers=CLERK_HEADERS, timeout=20
    )
    r.raise_for_status()
    return r.json()


async def clerk_post(path: str, data: dict, session: httpx.AsyncClient) -> dict:
    r = await session.post(
        f"{CLERK_BASE}{path}",
        params=CLERK_PARAMS,
        headers=CLERK_HEADERS,
        data=data,
        timeout=20,
    )
    body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text}
    if r.status_code >= 400:
        raise RuntimeError(f"POST {path} {r.status_code}: {json.dumps(body, ensure_ascii=False)}")
    return body


def _extract_signup_id(resp: dict) -> str:
    """从 Clerk 响应中提取 sign_up id"""
    if "response" in resp and isinstance(resp["response"], dict):
        sid = resp["response"].get("id")
        if sid:
            return sid
    if "client" in resp:
        sid = resp["client"].get("sign_up", {}).get("id")
        if sid:
            return sid
    raise KeyError(f"无法从响应中找到 sign_up id: {list(resp.keys())}")


# ── OpenRouter API Key 创建 ────────────────────────────────────────────────────

# Next.js Server Action ID（从页面 JS bundle 中提取，部署更新时可能变化）
_OR_KEY_ACTION = "40063f16a7a727a0489c7b189ff9d4de2b7fc1ff29"
_OR_KEYS_STATE_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(user)%22%2C%7B%22children%22%3A%5B"
    "%22(workspace)%22%2C%7B%22children%22%3A%5B%22workspaces%22%2C%7B%22children"
    "%22%3A%5B%5B%22workspaceId%22%2C%22default%22%2C%22d%22%5D%2C%7B%22children"
    "%22%3A%5B%22keys%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull"
    "%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%5D%7D"
    "%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D%7D%2Cnull%2Cnull%2Ctrue%5D"
)
_OR_HEADERS = {
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Origin": "https://openrouter.ai",
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/146.0.0.0 Safari/537.36"
    ),
}


async def create_api_key(session_id: str, clerk_client: httpx.AsyncClient) -> str:
    """注册完成后创建 OpenRouter API Key，返回 sk-or-v1-... 字符串"""

    # 1. 获取短期 JWT（60s 有效）
    token_resp = await clerk_post(
        f"/client/sessions/{session_id}/tokens",
        {"organization_id": ""},
        clerk_client,
    )
    jwt = token_resp["jwt"]

    async with httpx.AsyncClient(follow_redirects=True, verify=False) as or_client:
        # 2. 设置 Clerk session cookie
        or_client.cookies.set("__session", jwt, domain="openrouter.ai")
        or_client.cookies.set("__client_uat", "1", domain="openrouter.ai")

        # 3. GET keys 页面（RSC）拿 workspaceId
        rsc_resp = await or_client.get(
            "https://openrouter.ai/workspaces/default/keys",
            params={"_rsc": "1"},
            headers={
                **_OR_HEADERS,
                "accept": "*/*",
                "rsc": "1",
                "next-router-state-tree": _OR_KEYS_STATE_TREE,
                "referer": "https://openrouter.ai/",
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            },
            timeout=20,
        )
        workspace_id = _parse_workspace_id(rsc_resp.text)
        print(f"  workspace_id: {workspace_id}", flush=True)

        # 4. POST 创建 Key（Next.js Server Action）
        key_name = "Default"
        body = json.dumps([{
            "name": key_name,
            "limit": None,
            "usageLimitType": None,
            "includeBYOKInLimit": False,
            "expiresAt": None,
            "workspaceId": workspace_id,
            "creatorUserId": "$undefined",
        }])
        key_resp = await or_client.post(
            "https://openrouter.ai/workspaces/default/keys",
            content=body,
            headers={
                **_OR_HEADERS,
                "accept": "text/x-component",
                "content-type": "text/plain;charset=UTF-8",
                "next-action": _OR_KEY_ACTION,
                "next-router-state-tree": _OR_KEYS_STATE_TREE,
                "referer": "https://openrouter.ai/workspaces/default/keys",
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            },
            timeout=20,
        )
        return _parse_api_key(key_resp.text)


def _parse_workspace_id(rsc_text: str) -> str:
    m = re.search(r'"workspaceId"\s*:\s*"([0-9a-f-]{36})"', rsc_text)
    if m:
        return m.group(1)
    raise RuntimeError("无法从 RSC 响应中解析 workspaceId")


def _parse_api_key(rsc_text: str) -> str:
    m = re.search(r'"key"\s*:\s*"(sk-or-v1-[a-f0-9]+)"', rsc_text)
    if m:
        return m.group(1)
    raise RuntimeError(f"无法从响应中解析 API Key: {rsc_text[:200]}")


# ── 主流程 ────────────────────────────────────────────────────────────────────

async def register_one() -> dict:
    password = gen_password()

    async with AsyncMailClient() as mail_client, \
               httpx.AsyncClient(follow_redirects=True, verify=False) as client:
        # 1. 创建临时邮箱
        print("[1] 创建临时邮箱...", flush=True)
        address = await create_temp_mailbox(mail_client)
        print(f"  邮箱: {address}", flush=True)

        # 2. 初始化 Clerk
        print("[2] 初始化 Clerk...", flush=True)
        await clerk_get("/environment", client)
        await clerk_get("/client", client)

        # 3. 解 CAPTCHA
        print("[3] 解 Turnstile CAPTCHA...", flush=True)
        captcha_token = await solve_turnstile(client)

        # 4. 提交注册
        print("[4] 提交注册...", flush=True)
        signup_resp = await clerk_post("/client/sign_ups", {
            "email_address": address,
            "password": password,
            "legal_accepted": "true",
            "locale": "zh-CN",
            "captcha_token": captcha_token,
            "captcha_widget_type": "smart",
        }, client)
        signup_id = _extract_signup_id(signup_resp)
        print(f"  sign_up id: {signup_id}", flush=True)

        # 5. 触发验证邮件
        print("[5] 触发验证邮件...", flush=True)
        redirect = (
            "https://openrouter.ai/sign-up#/verify"
            "?sign_up_force_redirect_url=https%3A%2F%2Fopenrouter.ai%2F%3F"
            "&sign_in_force_redirect_url=https%3A%2F%2Fopenrouter.ai%2F%3F"
        )
        await clerk_post(f"/client/sign_ups/{signup_id}/prepare_verification", {
            "strategy": "email_link",
            "redirect_url": redirect,
        }, client)

        # 6. 轮询邮件，提取验证链接
        print("[6] 等待验证邮件...", flush=True)
        verify_link = await poll_for_verify_link(mail_client, address)
        print(f"  验证链接: {verify_link[:80]}...", flush=True)

        # 7. 访问验证链接（触发 Clerk email_link 验证）
        print("[7] 验证邮箱...", flush=True)
        await client.get(verify_link, timeout=20)

        # 8. 获取 session
        print("[8] 获取 session...", flush=True)
        client_resp = await clerk_get("/client", client)
        sessions = (
            client_resp.get("response", {}).get("sessions")
            or client_resp.get("client", {}).get("sessions")
            or []
        )
        if not sessions:
            raise RuntimeError("验证后未找到 session，可能验证未成功")
        session_id = sessions[0]["id"]
        print(f"  session id: {session_id}", flush=True)

        # 9. touch session
        await clerk_post(f"/client/sessions/{session_id}/touch", {
            "active_organization_id": "",
            "intent": "select_session",
        }, client)

        # 10. 创建 API Key
        print("[9] 创建 API Key...", flush=True)
        api_key = await create_api_key(session_id, client)
        print(f"  API Key: {api_key[:20]}...", flush=True)

    result = {
        "email": address,
        "password": password,
        "session_id": session_id,
        "api_key": api_key,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return result


def save_account(account: dict) -> None:
    accounts: list = []
    if ACCOUNTS_FILE.exists():
        try:
            accounts = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        except Exception:
            accounts = []
    accounts.append(account)
    ACCOUNTS_FILE.write_text(json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8")


async def main(count: int = 1) -> None:
    for i in range(count):
        print(f"\n{'='*50}")
        print(f"注册第 {i+1}/{count} 个账号")
        print("="*50)
        try:
            account = await register_one()
            save_account(account)
            print(f"\n[OK] 注册成功")
            print(f"  Email:    {account['email']}")
            print(f"  Password: {account['password']}")
            print(f"  API Key:  {account.get('api_key', 'N/A')}")
        except Exception as e:
            print(f"\n[FAIL] 注册失败: {e}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OpenRouter 全自动注册")
    parser.add_argument("--count", type=int, default=1, help="注册账号数量 (默认 1)")
    parser.add_argument("--solver", choices=["yescaptcha", "selfhost"], default="yescaptcha",
                        help="CAPTCHA solver 类型 (默认 yescaptcha)")
    parser.add_argument("--solver-api", type=str, default="",
                        help="自托管 solver 的 API 地址，例如 http://127.0.0.1:5072")
    args = parser.parse_args()

    SOLVER = args.solver
    SOLVER_API = args.solver_api

    if SOLVER == "selfhost" and not SOLVER_API:
        print("[FAIL] --solver selfhost 需要同时指定 --solver-api", file=sys.stderr)
        sys.exit(1)

    asyncio.run(main(args.count))
