import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import uuid
import math
import random
import string
import secrets
import hashlib
import base64
import argparse
import threading
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs, urlencode, quote
from dataclasses import dataclass
from typing import Any, Dict, Optional
import urllib.parse
import urllib.request
import urllib.error

from curl_cffi import requests

# ==========================================
# mail.chatgpt.org.uk API (动态获取Token)
# ==========================================

MAIL_BASE = "https://mail.chatgpt.org.uk"

class Message:
    def __init__(self, data: dict):
        self.from_addr = data.get("from", "")
        self.subject = data.get("subject", "")
        self.body = data.get("body", "") or ""
        self.html_body = data.get("html", "") or ""

class EMail:
    def __init__(self, proxies: dict = None):
        self.s = requests.Session(proxies=proxies, impersonate="chrome")  # ← 关键修复：走代理 + chrome指纹
        self.s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Content-Type": "application/json"
        })
        # 创建随机邮箱（官方 2026 API）
        r = self.s.post("https://api.tempmail.lol/v2/inbox/create", json={})
        r.raise_for_status()
        data = r.json()
        self.address = data["address"]
        self.token = data["token"]
        print(f"[+] 生成邮箱: {self.address} (TempMail.lol)")
        print(f"[*] 自动轮询已启动（token 已保存）")

    def _get_messages(self):
        r = self.s.get(f"https://api.tempmail.lol/v2/inbox?token={self.token}")
        r.raise_for_status()
        return r.json().get("emails", [])

    def wait_for_message(self, timeout=600, filter_func=None):
        print("[*] 等待 OpenAI 验证码（TempMail.lol 轮询，最多 10 分钟）")
        start = time.time()
        while time.time() - start < timeout:
            msgs = self._get_messages()
            print(f"[*] 已轮询 {int(time.time()-start)} 秒，收到 {len(msgs)} 封邮件...")
            for msg_data in msgs:
                msg = Message(msg_data)
                if not filter_func or filter_func(msg):
                    print(f"[+] 收到匹配邮件: {msg.subject}")
                    return msg
            time.sleep(2)
        raise TimeoutError("[-] 10 分钟内未收到 OpenAI 验证码")

def get_email(proxies=None):
    inbox = EMail(proxies=proxies)
    return inbox.address, inbox

# ==========================================
# OAuth 授权与辅助函数
# ==========================================

AUTH_URL = "https://auth.openai.com/oauth/authorize"
TOKEN_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

DEFAULT_REDIRECT_URI = f"http://localhost:1455/auth/callback"
DEFAULT_SCOPE = "openid email profile offline_access"


def _b64url_no_pad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sha256_b64url_no_pad(s: str) -> str:
    return _b64url_no_pad(hashlib.sha256(s.encode("ascii")).digest())


def _random_state(nbytes: int = 16) -> str:
    return secrets.token_urlsafe(nbytes)


def _pkce_verifier() -> str:
    return secrets.token_urlsafe(64)


def _parse_callback_url(callback_url: str) -> Dict[str, str]:
    candidate = callback_url.strip()
    if not candidate:
        return {"code": "", "state": "", "error": "", "error_description": ""}

    if "://" not in candidate:
        if candidate.startswith("?"):
            candidate = f"http://localhost{candidate}"
        elif any(ch in candidate for ch in "/?#") or ":" in candidate:
            candidate = f"http://{candidate}"
        elif "=" in candidate:
            candidate = f"http://localhost/?{candidate}"

    parsed = urllib.parse.urlparse(candidate)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    fragment = urllib.parse.parse_qs(parsed.fragment, keep_blank_values=True)

    for key, values in fragment.items():
        if key not in query or not query[key] or not (query[key][0] or "").strip():
            query[key] = values

    def get1(k: str) -> str:
        v = query.get(k, [""])
        return (v[0] or "").strip()

    code = get1("code")
    state = get1("state")
    error = get1("error")
    error_description = get1("error_description")

    if code and not state and "#" in code:
        code, state = code.split("#", 1)

    if not error and error_description:
        error, error_description = error_description, ""

    return {
        "code": code,
        "state": state,
        "error": error,
        "error_description": error_description,
    }


def _jwt_claims_no_verify(id_token: str) -> Dict[str, Any]:
    if not id_token or id_token.count(".") < 2:
        return {}
    payload_b64 = id_token.split(".")[1]
    pad = "=" * ((4 - (len(payload_b64) % 4)) % 4)
    try:
        payload = base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii"))
        return json.loads(payload.decode("utf-8"))
    except Exception:
        return {}


def _decode_jwt_segment(seg: str) -> Dict[str, Any]:
    raw = (seg or "").strip()
    if not raw:
        return {}
    pad = "=" * ((4 - (len(raw) % 4)) % 4)
    try:
        decoded = base64.urlsafe_b64decode((raw + pad).encode("ascii"))
        return json.loads(decoded.decode("utf-8"))
    except Exception:
        return {}


def _to_int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _generate_password(length: int = 12) -> str:
    """生成指定长度的随机密码（包含大小写字母和数字）"""
    chars = string.ascii_letters + string.digits
    return ''.join(secrets.choice(chars) for _ in range(length))


def _post_form(url: str, data: Dict[str, str], timeout: int = 30) -> Dict[str, Any]:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.status != 200:
                raise RuntimeError(
                    f"token exchange failed: {resp.status}: {raw.decode('utf-8', 'replace')}"
                )
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        raise RuntimeError(
            f"token exchange failed: {exc.code}: {raw.decode('utf-8', 'replace')}"
        ) from exc


@dataclass(frozen=True)
class OAuthStart:
    auth_url: str
    state: str
    code_verifier: str
    redirect_uri: str


def generate_oauth_url(
    *, redirect_uri: str = DEFAULT_REDIRECT_URI, scope: str = DEFAULT_SCOPE
) -> OAuthStart:
    state = _random_state()
    code_verifier = _pkce_verifier()
    code_challenge = _sha256_b64url_no_pad(code_verifier)

    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "login",
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
    }
    auth_url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"
    return OAuthStart(
        auth_url=auth_url,
        state=state,
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
    )


def submit_callback_url(
    *,
    callback_url: str,
    expected_state: str,
    code_verifier: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
) -> str:
    cb = _parse_callback_url(callback_url)
    if cb["error"]:
        desc = cb["error_description"]
        raise RuntimeError(f"oauth error: {cb['error']}: {desc}".strip())

    if not cb["code"]:
        raise ValueError("callback url missing ?code=")
    if not cb["state"]:
        raise ValueError("callback url missing ?state=")
    if cb["state"] != expected_state:
        raise ValueError("state mismatch")

    token_resp = _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": cb["code"],
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )

    access_token = (token_resp.get("access_token") or "").strip()
    refresh_token = (token_resp.get("refresh_token") or "").strip()
    id_token = (token_resp.get("id_token") or "").strip()
    expires_in = _to_int(token_resp.get("expires_in"))

    claims = _jwt_claims_no_verify(id_token)
    email = str(claims.get("email") or "").strip()
    auth_claims = claims.get("https://api.openai.com/auth") or {}
    account_id = str(auth_claims.get("chatgpt_account_id") or "").strip()

    now = int(time.time())
    expired_rfc3339 = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + max(expires_in, 0))
    )
    now_rfc3339 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

    config = {
        "id_token": id_token,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "account_id": account_id,
        "last_refresh": now_rfc3339,
        "email": email,
        "type": "codex",
        "expired": expired_rfc3339,
    }

    return json.dumps(config, ensure_ascii=False, separators=(",", ":"))


# ==========================================
# 核心注册逻辑
# ==========================================

def get_parse_time() -> str:
    now = datetime.now(timezone(timedelta(hours=-5)))
    return now.strftime("%a %b %d %Y %H:%M:%S") + " GMT-0500 (Eastern Standard Time)"

def generate_pow(user_agent: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0") -> str:
    cores = [8, 12, 16, 24]
    screens = [3000, 4000, 3120]
    config = [
        random.choice(screens),
        get_parse_time(),
        4294705152,
        0,
        user_agent,
        "",
        "",
        "zh-CN",
        "zh-CN,zh;q=0.9,en;q=0.8",
        0,
        "navigator",
        "document",
        "window",
        time.perf_counter() * 1000,
        str(uuid.uuid4()),
        "",
        random.choice(cores),
        time.time() * 1000 - (time.perf_counter() * 1000),
    ]
    
    seed = format(random.random())
    diff = "0fffff"
    target_diff = bytes.fromhex(diff)
    diff_len = len(target_diff)
    seed_encoded = seed.encode()
    
    static_config_part1 = (json.dumps(config[:3], separators=(',', ':'), ensure_ascii=False)[:-1] + ',').encode()
    static_config_part2 = (',' + json.dumps(config[4:9], separators=(',', ':'), ensure_ascii=False)[1:-1] + ',').encode()
    static_config_part3 = (',' + json.dumps(config[10:], separators=(',', ':'), ensure_ascii=False)[1:]).encode()
    
    for i in range(500000):
        dynamic_json_i = str(i).encode()
        dynamic_json_j = str(i >> 1).encode()
        final_json_bytes = static_config_part1 + dynamic_json_i + static_config_part2 + dynamic_json_j + static_config_part3
        base_encode = base64.b64encode(final_json_bytes)
        hash_value = hashlib.sha3_512(seed_encoded + base_encode).digest()
        if hash_value[:diff_len] <= target_diff:
            return "gAAAAAC" + base_encode.decode()
    
    fallback = base64.b64encode(f'"{seed}"'.encode()).decode()
    return "wQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D" + fallback

def get_working_proxy(specified_proxy: Optional[str] = None) -> Any:
    if specified_proxy:
        return {"http": specified_proxy, "https": specified_proxy}
    
    candidate_ports = [7890, 10808, 10818]
    print("[*] 未指定代理，正在自动检测本地代理端口...")
    for port in candidate_ports:
        proxy_url = f"http://127.0.0.1:{port}"
        proxies = {"http": proxy_url, "https": proxy_url}
        try:
            # 测试代理连接
            resp = requests.get("https://cloudflare.com/cdn-cgi/trace", proxies=proxies, timeout=3, impersonate="chrome")
            if resp.status_code == 200:
                print(f"[*] 自动检测并使用可用代理: {proxy_url}")
                return proxies
        except:
            pass
    print("[-] 未检测到本地可用代理。")
    return None

def run(proxy: Optional[str]) -> Optional[str]:
    proxies = get_working_proxy(proxy)

    s = requests.Session(proxies=proxies, impersonate="chrome")

    try:
        trace = s.get("https://cloudflare.com/cdn-cgi/trace", timeout=10)
        trace = trace.text
        loc_re = re.search(r"^loc=(.+)$", trace, re.MULTILINE)
        loc = loc_re.group(1) if loc_re else None
        print(f"[*] 当前 IP 所在地: {loc}")
        if loc == "CN" or loc == "HK":
            raise RuntimeError("检查代理哦w - 所在地不支持")
    except Exception as e:
        print(f"[Error] 网络连接检查失败: {e}")
        return None

    email, inbox = get_email(proxies=proxies)
    print(f"[*] 成功获取邮箱: {email}")

    oauth = generate_oauth_url()
    url = oauth.auth_url

    try:
        resp = s.get(url, timeout=15)
        did = s.cookies.get("oai-did")
        print(f"[*] Device ID: {did}")

        pow_val = generate_pow()
        signup_body = f'{{"username":{{"value":"{email}","kind":"email"}},"screen_hint":"signup"}}'
        sen_req_body = f'{{"p":"{pow_val}","id":"{did}","flow":"authorize_continue"}}'

        sen_resp = requests.post(
            "https://sentinel.openai.com/backend-api/sentinel/req",
            headers={
                "origin": "https://sentinel.openai.com",
                "referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html?sv=20260219f9f6",
                "content-type": "text/plain;charset=UTF-8",
            },
            data=sen_req_body,
            proxies=proxies,
            impersonate="chrome",
            timeout=15,
        )

        if sen_resp.status_code != 200:
            print(f"[Error] Sentinel 异常拦截，状态码: {sen_resp.status_code}")
            return None

        sen_token = sen_resp.json()["token"]
        sentinel = f'{{"p": "{pow_val}", "t": "", "c": "{sen_token}", "id": "{did}", "flow": "authorize_continue"}}'

        signup_resp = s.post(
            "https://auth.openai.com/api/accounts/authorize/continue",
            headers={
                "referer": "https://auth.openai.com/create-account",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel,
            },
            data=signup_body,
        )
        print(f"[*] 提交注册表单状态: {signup_resp.status_code}")

        # 生成密码
        password = _generate_password()
        print(f"[*] 生成密码: {password}")

        # 提交密码和邮箱
        register_body = json.dumps({
            "password": password,
            "username": email
        })

        pwd_resp = s.post(
            "https://auth.openai.com/api/accounts/user/register",
            headers={
                "referer": "https://auth.openai.com/create-account/password",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel,
            },
            data=register_body,
        )
        print(f"[*] 提交密码状态: {pwd_resp.status_code}")

        # [修复] 注册流程中，服务器不会自动发送验证码，必须手动调用 /email-otp/send 接口
        # 否则后续 polling 将永远等不到验证码邮件
        otp_resp = s.get(
            "https://auth.openai.com/api/accounts/email-otp/send",
            headers={
                "referer": "https://auth.openai.com/create-account/password",
                "accept": "application/json",
            },
        )
        print(f"[*] 注册验证码发送状态: {otp_resp.status_code}")

        def otp_filter(obj):
            subj = getattr(obj, "subject", "") or ""
            return any(kw in subj.lower() for kw in ["openai", "验证码", "verification", "code", "otp"])
        try:
            print(f"[*] 正在等待邮箱 {email} 的注册验证码...")
            msg = inbox.wait_for_message(timeout=300, filter_func=otp_filter)
            code_match = re.search(r'\b(\d{6})\b', msg.body or msg.html_body or msg.subject or "")
            if not code_match:
                return None
            code = code_match.group(1)
            print(f"[*] 抓到啦! 注册验证码: {code}")
        except Exception as e:
            print(f"[Error] 等待注册验证码失败: {e}")
            return None
        if not code:
            return None

        code_body = f'{{"code":"{code}"}}'
        code_resp = s.post(
            "https://auth.openai.com/api/accounts/email-otp/validate",
            headers={
                "referer": "https://auth.openai.com/email-verification",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel,
            },
            data=code_body,
        )
        print(f"[*] 验证码校验状态: {code_resp.status_code}")

        create_account_body = '{"name":"Neo","birthdate":"2000-02-20"}'
        create_account_resp = s.post(
            "https://auth.openai.com/api/accounts/create_account",
            headers={
                "referer": "https://auth.openai.com/about-you",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel,
            },
            data=create_account_body,
        )
        create_account_status = create_account_resp.status_code
        print(f"[*] 账户创建状态: {create_account_status}")

        if create_account_status != 200:
            print(create_account_resp.text)
            return None

        print("[*] 注册完成，开始重新登录流程...")

        oauth = generate_oauth_url()
        s.get(oauth.auth_url, timeout=15)
        
        pow_val_login = generate_pow()
        sen_req_body_login = f'{{"p":"{pow_val_login}","id":"{did}","flow":"authorize_continue"}}'

        sen_resp_login = requests.post(
            "https://sentinel.openai.com/backend-api/sentinel/req",
            headers={
                "origin": "https://sentinel.openai.com",
                "referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html?sv=20260219f9f6",
                "content-type": "text/plain;charset=UTF-8",
            },
            data=sen_req_body_login,
            proxies=proxies,
            impersonate="chrome",
            timeout=15,
        )

        sen_token_login = sen_resp_login.json()["token"]
        sentinel_login = f'{{"p": "{pow_val_login}", "t": "", "c": "{sen_token_login}", "id": "{did}", "flow": "authorize_continue"}}'

        login_body = f'{{"username":{{"value":"{email}","kind":"email"}},"screen_hint":"login"}}'
        login_resp = s.post(
            "https://auth.openai.com/api/accounts/authorize/continue",
            headers={
                "referer": "https://auth.openai.com/log-in",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel_login,
            },
            data=login_body,
        )
        print(f"[*] 提交登录表单状态: {login_resp.status_code}")
        
        # 必须 GET 一次 continue_url 建立上下文
        continue_url = login_resp.json().get("continue_url", "https://auth.openai.com/log-in/password")
        s.get(continue_url)

        # 提交密码验证
        print("[*] 正在提交密码验证...")
        pw_resp = s.post(
            "https://auth.openai.com/api/accounts/password/verify",
            headers={
                "referer": "https://auth.openai.com/log-in/password",
                "accept": "application/json",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel_login,
            },
            json={"password": password}
        )
        print(f"[*] 密码验证状态: {pw_resp.status_code}")
        if pw_resp.status_code != 200:
            print(f"[*] 密码验证失败响应: {pw_resp.text}")
            return None

        # 触发登录 OTP（通过 GET email-verification 页面）
        print("[*] 触发设备登录验证码...")
        s.get("https://auth.openai.com/email-verification", headers={
            "referer": "https://auth.openai.com/log-in/password"
        })

        # 等待新的验证码（这里要确保获取到的是新的）
        # 旧代码可能直接拿到注册时的旧验证码，所以稍微等一下或者确保是最新的
        time.sleep(3)
        print(f"[*] 正在等待新的登录验证码...")
        try:
            otp2 = None
            for attempt in range(40):
                try:
                    msgs = inbox._get_messages()
                except Exception:
                    time.sleep(2)
                    continue
                all_codes = []
                for m_data in msgs:
                    m = Message(m_data)
                    body = m.body or m.html_body or m.subject or ""
                    codes = re.findall(r'\b(\d{6})\b', body)
                    if codes:
                        all_codes.append(codes[-1])
                new_codes = [c for c in all_codes if c != code]
                if new_codes:
                    otp2 = new_codes[-1]
                    break
                time.sleep(2)
            if not otp2:
                return None
            login_code = otp2
        except Exception as e:
            print(f"[Error] 等待登录验证码失败: {e}")
            return None
        
        # 验证 OTP
        print(f"[*] 提交登录验证码校验: {login_code}")
        user_login_resp = s.post(
            "https://auth.openai.com/api/accounts/email-otp/validate",
            headers={
                "referer": "https://auth.openai.com/email-verification",
                "accept": "application/json",
                "content-type": "application/json",
                # email-otp/validate 登录时可能不需要 sentinel，但也带着安全
                "openai-sentinel-token": sentinel_login,
            },
            json={"code": login_code}
        )
        print(f"[*] 登录状态 (email-otp/validate): {user_login_resp.status_code}")
        if user_login_resp.status_code != 200:
            print(f"[*] 登录失败响应: {user_login_resp.text}")
            return None

        auth_cookie = s.cookies.get("oai-client-auth-session")
        if not auth_cookie:
            print("[Error] 未能获取到授权 Cookie")
            return None

        auth_json = _decode_jwt_segment(auth_cookie.split(".")[0])
        workspaces = auth_json.get("workspaces") or []
        if not workspaces:
            print("[Error] 授权 Cookie 里没有 workspace 信息")
            return None
        workspace_id = str((workspaces[0] or {}).get("id") or "").strip()
        if not workspace_id:
            print("[Error] 无法解析 workspace_id")
            return None

        select_body = f'{{"workspace_id":"{workspace_id}"}}'
        select_resp = s.post(
            "https://auth.openai.com/api/accounts/workspace/select",
            headers={
                "referer": "https://auth.openai.com/sign-in-with-chatgpt/codex/consent",
                "content-type": "application/json",
                "openai-sentinel-token": sentinel_login,
            },
            data=select_body,
        )

        if select_resp.status_code != 200:
            print(f"[Error] 选择 workspace 失败，状态码: {select_resp.status_code}")
            print(select_resp.text)
            return None

        continue_url = str((select_resp.json() or {}).get("continue_url") or "").strip()
        if not continue_url:
            print("[Error] workspace/select 响应里缺少 continue_url")
            return None

        current_url = continue_url
        for _ in range(6):
            final_resp = s.get(current_url, allow_redirects=False, timeout=15)
            location = final_resp.headers.get("Location") or ""

            if final_resp.status_code not in [301, 302, 303, 307, 308]:
                break
            if not location:
                break

            next_url = urllib.parse.urljoin(current_url, location)
            if "code=" in next_url and "state=" in next_url:
                return submit_callback_url(
                    callback_url=next_url,
                    code_verifier=oauth.code_verifier,
                    redirect_uri=oauth.redirect_uri,
                    expected_state=oauth.state,
                )
            current_url = next_url

        print("[Error] 未能在重定向链中捕获到最终 Callback URL")
        return None

    except Exception as e:
        print(f"[Error] 运行时发生错误: {e}")
        return None


# ====================== 并发注册 ======================
CONCURRENT_WORKERS = 3  # 并发线程数

if __name__ == "__main__":
    PROXY_URL = "http://127.0.0.1:7890"   # ← 改成你的 US/JP 住宅代理
    OUTPUT_FILE = "accounts.json"

    print("\n[*] 开始自动化并发注册 OpenAI Codex 账号...")
    print(f"[*] 并发数: {CONCURRENT_WORKERS}")
    print("[*] 停止方法: Ctrl+C\n")

    # xxx3.py 的 run() 函数内部已经自带了 IP 检测逻辑，这里不需要再单独调用 check_ip
    proxies = get_working_proxy(None) # 如果你想强制指定可以传入 PROXY_URL

    counter = [0]  # 用列表包装以便在闭包中修改
    file_lock = threading.Lock()
    stop_event = threading.Event()

    def run_and_save():
        while not stop_event.is_set():
            try:
                # 传入 None 让它自动检测，或者传入 PROXY_URL
                config = run(None)
                if config and config.startswith("{"):
                    with file_lock:
                        counter[0] += 1
                        n = counter[0]
                        print(f"[+] 第 {n} 个账号注册成功！")
                        
                        try:
                            t_data = json.loads(config)
                            fname_email = t_data.get("email", "unknown").replace("@", "_")
                        except Exception:
                            fname_email = "unknown"

                        file_name = f"token_{fname_email}_{int(time.time())}.json"
                        with open(file_name, "w", encoding="utf-8") as f:
                            f.write(config)
                        
                        print(f"[*] 成功! Token 已保存至: {file_name}")
                else:
                    print(f"[-] 注册未成功: {(config or '')[:200]}")
            except Exception as e:
                print(f"[-] 本次失败: {e}，3秒后重试...")
                time.sleep(3)
            # 控制提交速率，避免邮箱 API 429
            time.sleep(2)

    try:
        with ThreadPoolExecutor(max_workers=CONCURRENT_WORKERS) as pool:
            futures = [pool.submit(run_and_save) for _ in range(CONCURRENT_WORKERS)]
            # 阻塞等待，Ctrl+C 触发 KeyboardInterrupt
            for f in futures:
                f.result()
    except KeyboardInterrupt:
        print("\n[*] 收到 Ctrl+C，正在优雅退出...")
        stop_event.set()
