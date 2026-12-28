#!/usr/bin/env python3
"""pms-bug-workflow-trigger 共享库：凭据解析、加密配置、登录会话、脱敏。

凭据优先级：PMS_SESSION > PMS_COOKIE > 系统 keyring > 加密配置（账号密码只能网页录入）。
加密：Fernet + 由 machine-id + uid 派生的密钥，配置与密钥分离、均 0600。
换机/换用户不可解密，属于设计如此（不会被拷走即用）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

BASE_URL = (os.environ.get("PMS_BASE_URL") or "https://pms.uniontech.com").rstrip("/")
CONFIG_DIR = Path(os.path.expanduser("~/.config/pms-manager"))
CONFIG_PATH = CONFIG_DIR / "config.json"
KEY_PATH = CONFIG_DIR / "key"
CACHE_DIR = Path(os.path.expanduser("~/.cache/pms-manager"))
SESSION_PATH = CACHE_DIR / "session.json"

COOKIE_ENV = "PMS_COOKIE"
SESSION_ENV = "PMS_SESSION"  # 原始 zentaosid 或 "zentaosid=..."，优先级最高


LOGIN_RE = re.compile(r"user-login|name=['\"]account['\"]", re.IGNORECASE)
UA = "pms-bug-workflow-trigger/1.0"


class PmsError(RuntimeError):
    """可预期的业务错误：直接展示给用户，不打印栈。"""


class PmsAuthError(PmsError):
    """登录/凭据错误：只报一次，绝不重试。"""


# ---------------------------------------------------------------- 脱敏

def redact(text: str, *secrets: str) -> str:
    text = str(text)
    for secret in secrets:
        if secret and len(secret) >= 3:
            text = text.replace(secret, "[REDACTED]")
    return text


def mask(account: str) -> str:
    if not account:
        return ""
    return account if len(account) <= 8 else account[:4] + "***" + account[-2:]


# ---------------------------------------------------------------- 配置加密

def _machine_id() -> str:
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            value = Path(path).read_text().strip()
            if value:
                return value
        except OSError:
            continue
    return f"{os.uname().nodename}:{__import__('uuid').getnode()}"


def _fernet_key() -> bytes:
    material = f"{_machine_id()}:{os.getuid()}:pms-manager-v1".encode()
    return base64.urlsafe_b64encode(hashlib.sha256(material).digest())


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise PmsError(
            "缺少 cryptography，无法加密保存凭据。"
            "请先 pip install cryptography（不提供假加密兜底）"
        ) from None
    stored = None
    if KEY_PATH.exists():
        stored = KEY_PATH.read_text().strip().encode()
    if not stored:
        stored = _fernet_key()
        _write_private(KEY_PATH, stored.decode() + "\n")
    return Fernet(stored)


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


# ---------------------------------------------------------------- 系统 keyring

KEYRING_SERVICE = "pms-cli-skill-auth"  # 与 pms-cli 共用，互认已存密码
KEYRING_TTL_DAYS = 90
KEYRING_INDEX = CONFIG_DIR / "keyring.json"  # 只记账号名，不含密码


def _keyring():
    """可用则返回 keyring 模块，否则 None（未安装 / 无 SecretService 后端）。"""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / "bus"
        if bus.exists():
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    try:
        import keyring
        from keyring.backends import fail
        return None if isinstance(keyring.get_keyring(), fail.Keyring) else keyring
    except Exception:
        return None


def keyring_save(user, pw, base_url):
    kr = _keyring()
    if kr is None:
        return False
    now = time.time()
    fmt = "%Y-%m-%dT%H:%M:%S"
    payload = {"password": pw,
               "saved_at": time.strftime(fmt, time.localtime(now)),
               "expires_at": time.strftime(fmt, time.localtime(now + KEYRING_TTL_DAYS * 86400)),
               "schema_version": 1}
    try:
        kr.set_password(KEYRING_SERVICE, f"{base_url}:{user}", json.dumps(payload, ensure_ascii=False))
    except Exception:
        return False
    _write_private(KEYRING_INDEX, json.dumps({"base_url": base_url, "username": user}) + "\n")
    return True


def keyring_load(base_url):
    """返回 (user, pw)；账号取索引文件，否则 $USER（与 pms-cli 一致）。过期/缺失返回空。"""
    kr = _keyring()
    if kr is None:
        return "", ""
    user = ""
    try:
        idx = json.loads(KEYRING_INDEX.read_text())
        if idx.get("base_url") == base_url:
            user = idx.get("username") or ""
    except (OSError, ValueError, AttributeError):
        pass
    user = user or os.environ.get("USER", "")
    if not user:
        return "", ""
    try:
        raw = kr.get_password(KEYRING_SERVICE, f"{base_url}:{user}") or ""
    except Exception:
        return "", ""
    raw = raw.strip()
    if not raw:
        return "", ""
    try:
        data = json.loads(raw)
    except ValueError:
        return user, raw  # pms-cli 旧明文格式
    if not isinstance(data, dict) or not isinstance(data.get("password"), str):
        return "", ""
    expires = str(data.get("expires_at") or "")[:19]
    if expires and expires <= time.strftime("%Y-%m-%dT%H:%M:%S"):
        return "", ""
    return user, data["password"]


def keyring_clear(base_url):
    kr = _keyring()
    user, _ = keyring_load(base_url)
    if kr is None or not user:
        return False
    try:
        kr.delete_password(KEYRING_SERVICE, f"{base_url}:{user}")
    except Exception:
        return False
    KEYRING_INDEX.unlink(missing_ok=True)
    return True


def save_credentials(username: str, password: str, base_url: str = BASE_URL) -> Path | str:
    if not username or not password:
        raise PmsError("账号或密码为空，未保存")
    if keyring_save(username, password, base_url):
        CONFIG_PATH.unlink(missing_ok=True)  # 避免旧密码残留在低优先级
        return "keyring"
    token = _fernet().encrypt(password.encode()).decode()
    payload = {
        "base_url": base_url,
        "username": username,
        "password_enc": token,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _write_private(CONFIG_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return CONFIG_PATH


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError) as error:
        raise PmsError(f"配置文件损坏：{CONFIG_PATH}（{type(error).__name__}）") from None
    if not isinstance(data, dict):
        raise PmsError(f"配置文件格式异常：{CONFIG_PATH}")
    return data


def clear_credentials(purge_key: bool = False) -> list[str]:
    removed = []
    if keyring_clear(BASE_URL):
        removed.append(f"keyring:{KEYRING_SERVICE}")
    for path in (CONFIG_PATH, KEY_PATH if purge_key else None, SESSION_PATH):
        if path and path.exists():
            path.unlink()
            removed.append(str(path))
    return removed


# ---------------------------------------------------------------- 凭据解析

def resolve_credentials() -> tuple[str, str, str, str]:
    """返回 (source, username, password, base_url)。source: session / cookie / keyring / config。"""
    base = (os.environ.get("PMS_BASE_URL") or BASE_URL).rstrip("/")
    # 外部宿主注入的会话只做桥接：有值即赋给 PMS_SESSION
    if os.environ.get("MULTICA_PMS_SESSION", "").strip():
        os.environ[SESSION_ENV] = os.environ["MULTICA_PMS_SESSION"].strip()
    if os.environ.get(SESSION_ENV, "").strip():
        return "session", "", "", base

    if os.environ.get(COOKIE_ENV, "").strip():
        return "cookie", "", "", base

    kr_user, kr_pw = keyring_load(base)
    if kr_user and kr_pw:
        return "keyring", kr_user, kr_pw, base

    cfg = load_config()
    if cfg.get("username") and cfg.get("password_enc"):
        password = _fernet().decrypt(cfg["password_enc"].encode()).decode()
        return "config", cfg["username"], password, (cfg.get("base_url") or base).rstrip("/")

    raise PmsAuthError(
        "未找到 PMS 凭据。任选一种：\n"
        "  1) pms auth login        （浏览器录入，存 keyring；不可用则本地加密）\n"
        "  2) export PMS_SESSION=...（或 PMS_COOKIE，临时）"
    )


# ---------------------------------------------------------------- 会话

def new_session(base_url: str) -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # 内网 PMS，绕过桌面代理否则 TLS 会断
    session.headers["User-Agent"] = UA
    session.headers["Referer"] = base_url + "/"
    return session


def login(username: str, password: str, base_url: str = BASE_URL, timeout: int = 20) -> requests.Session:
    """登录一次；失败立即抛错，不重试（PMS 有失败锁定）。"""
    session = new_session(base_url)
    try:
        session.get(base_url + "/user-login.html", timeout=timeout)
        response = session.post(
            base_url + "/user-login.json",
            data={"account": username, "password": password, "keepLogin": "off", "referer": "/"},
            timeout=timeout,
        )
    except requests.RequestException as error:
        raise PmsAuthError(f"连接 PMS 失败：{type(error).__name__}（{base_url}）") from None
    payload = tolerant_json(response.text)
    if not isinstance(payload, dict):
        raise PmsAuthError(
            f"PMS 登录返回非 JSON（HTTP {response.status_code}，可能被网关/代理拦截或触发限流），首行："
            f"{redact(response.text[:120].replace(chr(10), ' '), password)}"
        )
    if payload.get("status") != "success":
        raise PmsAuthError(str(payload.get("reason") or "登录失败，请检查账号密码"))
    return session


def tolerant_json(text: str):
    """PMS 的 .json 路由 Content-Type 常为 text/html，且尾部可能带多余内容。"""
    text = (text or '').strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    start = text.find('{')
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except ValueError:
        return None


def load_cached_session(base_url: str, timeout: int = 20):
    """复用上次登录的 zentaosid，避免每次调用都登录（PMS 有限流/锁号风险）。"""
    if not SESSION_PATH.exists():
        return None
    try:
        data = json.loads(SESSION_PATH.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("base_url") != base_url:
        return None
    sid = data.get("zentaosid")
    if not sid:
        return None
    try:
        session = session_from_cookie(sid, base_url)
    except PmsAuthError:
        return None
    return session if _account_of(session, base_url, timeout) else None


def save_session(session: requests.Session, base_url: str, account: str) -> None:
    sid = session.cookies.get("zentaosid")
    if not sid:
        return
    payload = {"base_url": base_url, "account": account, "zentaosid": sid,
               "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    _write_private(SESSION_PATH, json.dumps(payload, ensure_ascii=False) + "\n")


def session_from_cookie(value: str, base_url: str = BASE_URL) -> requests.Session:
    value = value.strip()
    if "=" in value:
        match = re.search(r"zentaosid=([^;]+)", value)
        if not match:
            raise PmsAuthError(f"{COOKIE_ENV} 里没有 zentaosid")
        value = match.group(1).strip()
    if not value:
        raise PmsAuthError(f"{COOKIE_ENV} 为空")
    session = new_session(base_url)
    session.cookies.set("zentaosid", value, domain=url_for_cookie(base_url), path="/")
    return session


def url_for_cookie(base_url: str) -> str:
    without_scheme = re.sub(r"^https?://", "", base_url)
    return without_scheme.split("/")[0]


def ensure_logged_in(response: requests.Response) -> None:
    body = response.text if response.text else ""
    if LOGIN_RE.search(str(response.url)) or LOGIN_RE.search(body[:4000]):
        raise PmsAuthError("PMS 会话失效或无权访问，已跳转登录页")

def decode_envelope(payload: dict) -> tuple[str, object]:
    """解禅道双层 JSON：校验 status 与 md5，返回 (status, data)。"""
    if not isinstance(payload, dict):
        raise PmsError("PMS 返回结构异常（不是 JSON 对象）")
    status = payload.get("status")
    data = payload.get("data")
    md5 = payload.get("md5")
    if md5 and isinstance(data, str):
        if hashlib.md5(data.encode("utf-8")).hexdigest() != md5:
            raise PmsError("PMS 返回 md5 校验失败，已丢弃该响应")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            pass
    return str(status), data


def profile(session: requests.Session, base_url: str = BASE_URL, timeout: int = 20) -> dict:
    response = session.get(base_url + "/my-profile.json", timeout=timeout, allow_redirects=False)
    if response.is_redirect:
        raise PmsAuthError("PMS 会话无效（profile 被重定向到登录）")
    ensure_logged_in(response)
    payload = tolerant_json(response.text)
    if not isinstance(payload, dict):
        raise PmsAuthError("无法读取 PMS 个人信息（返回非 JSON）")
    status, data = decode_envelope(payload)
    if status != "success" or not isinstance(data, dict):
        raise PmsAuthError("无法读取 PMS 个人信息，会话可能已失效")
    return data


def open_session() -> tuple[requests.Session, str, str, str]:
    """按凭据优先级建立会话并校验身份。返回 (session, source, account, base_url)。"""
    source, username, password, base_url = resolve_credentials()
    if source in ("session", "cookie"):
        env = SESSION_ENV if source == "session" else COOKIE_ENV
        session = session_from_cookie(os.environ[env], base_url)
        account = _account_of(session, base_url) or "cookie-session"
        return session, source, account, base_url

    cached = load_cached_session(base_url)
    if cached is not None:
        return cached, source + "+cache", _account_of(cached, base_url) or username, base_url

    session = login(username, password, base_url)
    account = _account_of(session, base_url) or username
    if account != username or source != "cookie":
        save_session(session, base_url, account)
    return session, source, account, base_url


def _account_of(session: requests.Session, base_url: str, timeout: int = 20) -> str:
    try:
        data = profile(session, base_url, timeout)
    except (PmsError, ValueError, requests.RequestException):
        return ""
    user = data.get("user") if isinstance(data, dict) else None
    if isinstance(user, dict):
        return str(user.get("account") or "")
    return ""


def emit(payload: object, as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload)


def fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------- 只读路由

def query_json(session: requests.Session, base_url: str, route: str, timeout: int = 60):
    """GET 一个页面 JSON 路由，返回解包后的 data。"""
    path = route if route.startswith("/") else "/" + route
    if path.endswith(".html"):
        path = path[:-5] + ".json"
    elif not path.endswith(".json"):
        path += ".json"
    response = session.get(base_url + path, timeout=timeout, allow_redirects=False)
    if response.is_redirect:
        raise PmsAuthError(f"{path} 被重定向（{response.headers.get('Location', '')}），会话可能失效")
    ensure_logged_in(response)
    payload = tolerant_json(response.text)
    if not isinstance(payload, dict):
        raise PmsError(f"{path} 返回非 JSON（{len(response.text)}b）")
    status, data = decode_envelope(payload)
    if status not in ("success", "None"):
        raise PmsError(f"{path} 返回 status={status}")
    return data


def html_to_text(raw: str) -> str:
    """把 PMS 富文本粗略转成可读文本：保留段落换行，去掉表格样式噪音。"""
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", raw)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", " | ", text)
    text = re.sub(r"<[^>]+>", "", text)
    import html as _html
    text = _html.unescape(text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
