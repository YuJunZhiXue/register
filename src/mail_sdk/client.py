"""
mail_sdk.client
~~~~~~~~~~~~~~~
同步 + 异步双模式 SDK，用于 mail.chatgpt.org.uk 临时邮箱服务。
使用 curl_cffi 模拟 Chrome TLS 指纹。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from curl_cffi.requests import AsyncSession, Session

BASE_URL = "https://mail.chatgpt.org.uk"
REFRESH_BUFFER = 120  # token 过期前多少秒触发刷新

_AUTH_RE = re.compile(r'window\.__BROWSER_AUTH\s*=\s*(\{[^;]+\})\s*;')

_CHROME_HEADERS = {
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9",
    "cache-control": "no-cache",
    "pragma": "no-cache",
    "content-type": "application/json",
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}

_PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "zh-CN,zh;q=0.9",
    "cache-control": "no-cache",
    "pragma": "no-cache",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
}


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class InboxAuth:
    token: str
    email: str
    expires_at: int

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at - REFRESH_BUFFER


@dataclass
class Email:
    id: str
    sender: str
    subject: str
    body_text: str = ""
    body_html: str = ""
    received_at: int = 0
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "Email":
        return cls(
            id=d.get("id", ""),
            sender=d.get("from", d.get("sender", "")),
            subject=d.get("subject", ""),
            body_text=d.get("body_text", d.get("text", d.get("body", ""))),
            body_html=d.get("body_html", d.get("html", "")),
            received_at=d.get("received_at", d.get("created_at", 0)),
            raw=d,
        )


# ---------------------------------------------------------------------------
# 公共逻辑（供同步/异步共用）
# ---------------------------------------------------------------------------

def _parse_auth(html: str) -> InboxAuth:
    m = _AUTH_RE.search(html)
    if not m:
        raise RuntimeError("页面 HTML 中找不到 __BROWSER_AUTH")
    auth_data = json.loads(m.group(1))
    return InboxAuth(
        token=auth_data["token"],
        email=auth_data.get("email", ""),
        expires_at=int(auth_data.get("expires_at", 0)),
    )


def _sync_auth(current: InboxAuth | None, data: dict) -> InboxAuth | None:
    auth = data.get("auth")
    if not auth:
        return current
    return InboxAuth(
        token=auth["token"],
        email=auth.get("email", current.email if current else ""),
        expires_at=int(auth.get("expires_at", 0)),
    )


def _authed_headers(token: str) -> dict:
    return {**_CHROME_HEADERS, "referer": BASE_URL + "/", "x-inbox-token": token}


# ---------------------------------------------------------------------------
# 同步客户端
# ---------------------------------------------------------------------------

class MailClient:
    """
    同步临时邮箱客户端。

    示例::

        client = MailClient()
        email = client.generate_email()
        msg = client.wait_for_email(email, timeout=60)
        if msg:
            print(msg.subject, msg.body_text)
    """

    def __init__(self) -> None:
        self._session = Session(impersonate="chrome110")
        self._auth: InboxAuth | None = None

    def _bootstrap(self) -> None:
        resp = self._session.get(BASE_URL + "/", headers=_PAGE_HEADERS)
        resp.raise_for_status()
        self._auth = _parse_auth(resp.text)

    def _refresh(self, email: str) -> None:
        resp = self._session.post(
            BASE_URL + "/api/inbox-token",
            json={"email": email},
            headers={**_CHROME_HEADERS, "referer": BASE_URL + "/"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"inbox-token 失败: {data}")
        self._auth = _sync_auth(self._auth, data)

    def _ensure(self, email: str = "") -> None:
        if self._auth is None:
            self._bootstrap()
        if self._auth.is_expired() or (email and self._auth.email != email.lower()):
            self._refresh(email or self._auth.email)

    def _get(self, path: str, **kwargs) -> Any:
        self._ensure()
        headers = _authed_headers(self._auth.token)
        resp = self._session.get(BASE_URL + path, headers=headers, **kwargs)
        if resp.status_code in (401, 403):
            self._refresh(self._auth.email)
            resp = self._session.get(BASE_URL + path, headers=_authed_headers(self._auth.token), **kwargs)
        resp.raise_for_status()
        data = resp.json()
        self._auth = _sync_auth(self._auth, data)
        return data

    # 公开方法

    def generate_email(self) -> str:
        """生成一个随机临时邮箱地址。"""
        data = self._get("/api/generate-email")
        if not data.get("success"):
            raise RuntimeError(f"generate-email 失败: {data}")
        return data["data"]["email"]

    def get_inbox_token(self, email: str) -> InboxAuth:
        """获取/刷新指定邮箱的 inbox token。"""
        self._refresh(email)
        return self._auth

    def get_emails(self, email: str) -> list[Email]:
        """获取收件箱中的所有邮件。"""
        self._ensure(email)
        data = self._get("/api/emails", params={"email": email})
        if not data.get("success"):
            raise RuntimeError(f"emails 失败: {data}")
        return [Email.from_dict(e) for e in data["data"].get("emails", [])]

    def wait_for_email(
        self,
        email: str,
        *,
        timeout: float = 60.0,
        poll_interval: float = 3.0,
        skip: int = 0,
    ) -> Email | None:
        """轮询收件箱直到有新邮件或超时。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            emails = self.get_emails(email)
            if len(emails) > skip:
                return emails[0]
            time.sleep(poll_interval)
        return None

    def get_stats(self) -> dict:
        """获取服务统计数据。"""
        data = self._get("/api/stats")
        return data.get("data", data)


# ---------------------------------------------------------------------------
# 异步客户端
# ---------------------------------------------------------------------------

class AsyncMailClient:
    """
    异步临时邮箱客户端（基于 asyncio）。

    示例::

        async with AsyncMailClient() as client:
            email = await client.generate_email()
            msg = await client.wait_for_email(email, timeout=60)
            if msg:
                print(msg.subject, msg.body_text)
    """

    def __init__(self) -> None:
        self._session: AsyncSession | None = None
        self._auth: InboxAuth | None = None

    async def __aenter__(self) -> "AsyncMailClient":
        self._session = AsyncSession(impersonate="chrome110")
        return self

    async def __aexit__(self, *_) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    def _get_session(self) -> AsyncSession:
        if self._session is None:
            self._session = AsyncSession(impersonate="chrome110")
        return self._session

    async def _bootstrap(self) -> None:
        resp = await self._get_session().get(BASE_URL + "/", headers=_PAGE_HEADERS)
        resp.raise_for_status()
        self._auth = _parse_auth(resp.text)

    async def _refresh(self, email: str) -> None:
        resp = await self._get_session().post(
            BASE_URL + "/api/inbox-token",
            json={"email": email},
            headers={**_CHROME_HEADERS, "referer": BASE_URL + "/"},
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"inbox-token 失败: {data}")
        self._auth = _sync_auth(self._auth, data)

    async def _ensure(self, email: str = "") -> None:
        if self._auth is None:
            await self._bootstrap()
        if self._auth.is_expired() or (email and self._auth.email != email.lower()):
            await self._refresh(email or self._auth.email)

    async def _get(self, path: str, **kwargs) -> Any:
        await self._ensure()
        headers = _authed_headers(self._auth.token)
        resp = await self._get_session().get(BASE_URL + path, headers=headers, **kwargs)
        if resp.status_code in (401, 403):
            await self._refresh(self._auth.email)
            resp = await self._get_session().get(BASE_URL + path, headers=_authed_headers(self._auth.token), **kwargs)
        resp.raise_for_status()
        data = resp.json()
        self._auth = _sync_auth(self._auth, data)
        return data

    # 公开方法

    async def generate_email(self) -> str:
        """生成一个随机临时邮箱地址。"""
        data = await self._get("/api/generate-email")
        if not data.get("success"):
            raise RuntimeError(f"generate-email 失败: {data}")
        return data["data"]["email"]

    async def get_inbox_token(self, email: str) -> InboxAuth:
        """获取/刷新指定邮箱的 inbox token。"""
        await self._refresh(email)
        return self._auth

    async def get_emails(self, email: str) -> list[Email]:
        """获取收件箱中的所有邮件。"""
        await self._ensure(email)
        data = await self._get("/api/emails", params={"email": email})
        if not data.get("success"):
            raise RuntimeError(f"emails 失败: {data}")
        return [Email.from_dict(e) for e in data["data"].get("emails", [])]

    async def wait_for_email(
        self,
        email: str,
        *,
        timeout: float = 60.0,
        poll_interval: float = 3.0,
        skip: int = 0,
    ) -> Email | None:
        """异步轮询收件箱直到有新邮件或超时。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            emails = await self.get_emails(email)
            if len(emails) > skip:
                return emails[0]
            await asyncio.sleep(poll_interval)
        return None

    async def get_stats(self) -> dict:
        """获取服务统计数据。"""
        data = await self._get("/api/stats")
        return data.get("data", data)
