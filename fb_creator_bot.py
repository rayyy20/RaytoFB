#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot for creating Facebook/Meta accounts.

Run (PowerShell):
    $env:TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    $env:OPERATOR_CHAT_ID="123456789"
    $env:HEADLESS="no"
    $env:TOR_PORT="9150"
    $env:TOR_CONTROL_PORT="9151"
    python fb_creator_bot.py

Proxy usage:
    Send proxies.txt as Document → auto-loaded, mode auto-switched
    /pool · /testproxy N · /setproxymode socks5|http|tor · /clearproxies
    /rotate — rotate current exit (Tor circuit or next proxy)

Proxy file format (one per line, # comments):
    host:port                      → HTTP (default for bare lines)
    host:port:user:pass            → HTTP with auth
    socks5://user:pass@host:port   → SOCKS5
    http://user:pass@host:port     → HTTP
"""
import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import socket
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.firefox.options import Options as FirefoxOptions


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("fb_creator_bot")


DEFAULT_TOR_PORT = 9050
DEFAULT_TOR_CONTROL_PORT = 9151
MAX_ACCOUNTS_PER_COMMAND = 10
DEFAULT_PARALLEL = 1
HTTP_TIMEOUT = 10
CODE_WAIT_AUTO_SEC = 40
CODE_WAIT_OPERATOR_SEC = 180
CODE_FRESH_DELAY_SEC = 6.0
POST_ROTATION_PAUSE_SEC = 15.0


@dataclass
class Config:
    tor_port: int = DEFAULT_TOR_PORT
    tor_control_port: int = DEFAULT_TOR_CONTROL_PORT
    firefox_binary: str | None = None
    headless: bool = True
    auto_rotate_after: int = 1
    proxy_mode: str = "tor"
    proxy_file: str | None = None

    def detect_headless(self) -> None:
        env = os.environ.get("HEADLESS", "auto").lower()
        if env in ("yes", "true", "1"):
            self.headless = True
        elif env in ("no", "false", "0"):
            self.headless = False
        else:
            has_display = bool(
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                or sys.platform == "win32" or sys.platform == "darwin"
            )
            self.headless = not has_display


_config = Config(
    tor_port=int(os.environ.get("TOR_PORT", str(DEFAULT_TOR_PORT))),
    tor_control_port=int(os.environ.get("TOR_CONTROL_PORT",
                                        str(DEFAULT_TOR_CONTROL_PORT))),
    firefox_binary=os.environ.get("FIREFOX_BINARY"),
)
_config.detect_headless()


def esc(v: Any) -> str:
    return html.escape(str(v))


# ==========================================================================
# Global bot context
# ==========================================================================

_MAIN_LOOP: asyncio.AbstractEventLoop | None = None
_ACTIVE_BOT: Bot | None = None
_ACTIVE_CHAT_ID: int | None = None

_pending_codes: dict[str, dict[str, Any]] = {}
_pending_lock = threading.Lock()


def _send_tg_sync(chat_id: int, text: str) -> None:
    if _ACTIVE_BOT is None or _MAIN_LOOP is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(
            _ACTIVE_BOT.send_message(chat_id, text, parse_mode=ParseMode.HTML),
            _MAIN_LOOP,
        )
    except Exception as exc:
        log.warning(f"send_tg_sync failed: {exc}")


# ==========================================================================
# Proxies
# ==========================================================================

@dataclass
class Proxy:
    host: str
    port: int
    username: str = ""
    password: str = ""
    scheme: str = "http"

    @property
    def has_auth(self) -> bool:
        return bool(self.username)

    def short(self) -> str:
        auth = f"{self.username[:3]}***@" if self.username else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    def curl_args(self) -> list[str]:
        if self.scheme == "socks5":
            if self.username:
                spec = (f"{self.username}:{self.password}@"
                        f"{self.host}:{self.port}")
            else:
                spec = f"{self.host}:{self.port}"
            return ["--socks5-hostname", spec]
        if self.username:
            url = (f"http://{self.username}:{self.password}@"
                   f"{self.host}:{self.port}")
        else:
            url = f"http://{self.host}:{self.port}"
        return ["--proxy", url]


def _parse_proxy_line(line: str) -> Proxy | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        scheme, rest = line.split("://", 1)
        scheme = scheme.lower().replace("socks5h", "socks5")
        if scheme not in ("socks5", "http", "https"):
            return None
        if scheme == "https":
            scheme = "http"
        if "@" in rest:
            auth, hostport = rest.rsplit("@", 1)
            if ":" in auth:
                user, pw = auth.split(":", 1)
            else:
                user, pw = auth, ""
        else:
            user, pw = "", ""
            hostport = rest
        if ":" not in hostport:
            return None
        host, port_s = hostport.rsplit(":", 1)
        try:
            return Proxy(host, int(port_s), user, pw, scheme)
        except ValueError:
            return None

    parts = line.split(":")
    if len(parts) == 2:
        try:
            return Proxy(parts[0], int(parts[1]), scheme="http")
        except ValueError:
            return None
    if len(parts) == 4:
        try:
            return Proxy(parts[0], int(parts[1]), parts[2], parts[3],
                         scheme="http")
        except ValueError:
            return None
    return None


def load_proxies_from_file(path: Path) -> list[Proxy]:
    out: list[Proxy] = []
    for line in path.read_text(encoding="utf-8",
                               errors="ignore").splitlines():
        p = _parse_proxy_line(line)
        if p:
            out.append(p)
    return out


class ProxyPool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proxies: list[Proxy] = []
        self._burned: set[int] = set()
        self._idx = 0
        self._current: Proxy | None = None

    def load(self, proxies: list[Proxy]) -> None:
        with self._lock:
            self._proxies = list(proxies)
            self._burned = set()
            self._idx = 0
            self._current = None

    def size(self) -> int:
        return len(self._proxies)

    def usable(self) -> int:
        return len([p for i, p in enumerate(self._proxies)
                    if i not in self._burned])

    def next(self) -> Proxy | None:
        with self._lock:
            if not self._proxies:
                return None
            n = len(self._proxies)
            for _ in range(n):
                i = self._idx
                self._idx = (self._idx + 1) % n
                if i not in self._burned:
                    self._current = self._proxies[i]
                    return self._current
            log.warning("all proxies burned — resetting burn set")
            self._burned.clear()
            self._idx = 0
            self._current = self._proxies[0]
            return self._current

    def mark_current_burned(self) -> None:
        with self._lock:
            if self._current is None:
                return
            try:
                i = self._proxies.index(self._current)
                self._burned.add(i)
            except ValueError:
                pass

    def current(self) -> Proxy | None:
        return self._current

    def first_n(self, n: int) -> list[Proxy]:
        with self._lock:
            return list(self._proxies[:n])


_proxy_pool = ProxyPool()


def _get_exit_ip_via_proxy(proxy: Proxy, timeout: float = 10.0) -> str:
    """Try http:// then https:// — HTTP CONNECT for HTTPS is often blocked
    on free proxies."""
    targets = ["http://ipinfo.io/json", "https://ipinfo.io/json"]
    for target in targets:
        try:
            cmd = ["curl", "-sS", "--max-time", str(int(timeout))]
            cmd += proxy.curl_args()
            cmd.append(target)
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout + 5)
            if r.returncode == 0:
                data = json.loads(r.stdout)
                ip = data.get("ip")
                if ip:
                    return str(ip)
        except Exception:
            continue
    return "?"


def _test_proxy(proxy: Proxy) -> tuple[bool, str]:
    """Try both schemes (http/socks5) and both target protocols.
    Auto-detect the correct scheme and update the proxy in place."""
    other = "socks5" if proxy.scheme == "http" else "http"
    schemes_to_try = [proxy.scheme, other]
    targets = ["http://ipinfo.io/json", "https://ipinfo.io/json"]

    last_err = "no response"
    for scheme in schemes_to_try:
        test_proxy = Proxy(proxy.host, proxy.port, proxy.username,
                           proxy.password, scheme)
        for target in targets:
            try:
                cmd = ["curl", "-sS", "--max-time", "12"]
                cmd += test_proxy.curl_args()
                cmd.append(target)
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   timeout=16)
                if r.returncode != 0:
                    err = r.stderr.strip()[:80]
                    last_err = f"[{scheme}] curl({r.returncode}): {err}"
                    continue
                data = json.loads(r.stdout)
                ip = data.get("ip", "?")
                country = data.get("country", "?")
                city = data.get("city", "?")
                org = (data.get("org", "?") or "?")[:40]
                if scheme != proxy.scheme:
                    proxy.scheme = scheme
                    log.info(f"scheme auto-detected: "
                             f"{proxy.short()} → {scheme}")
                via = "http" if target.startswith("http://") else "https"
                return (True, f"[{scheme}] {ip} ({city}, {country}) "
                              f"{org} · {via}")
            except subprocess.TimeoutExpired:
                last_err = f"[{scheme}] timeout"
                continue
            except json.JSONDecodeError:
                last_err = f"[{scheme}] non-json: {r.stdout[:60]}"
                continue
            except Exception as exc:
                last_err = f"[{scheme}] {str(exc)[:80]}"
                continue

    return (False, last_err)


# ==========================================================================
# Identity
# ==========================================================================

ALGERIAN_MALE_NAMES = [
    "Mohamed", "Ahmed", "Karim", "Youssef", "Sofiane", "Bilal", "Ayoub",
    "Anis", "Rayan", "Amine", "Reda", "Walid", "Youcef", "Adel", "Nabil",
    "Oussama", "Ilyes", "Yanis", "Rayane", "Zakaria", "Abdelkader",
    "Hichem", "Djamel", "Fares", "Salim",
]
ALGERIAN_FEMALE_NAMES = [
    "Fatima", "Amina", "Yasmina", "Nour", "Lina", "Sara", "Meriem", "Kenza",
    "Chaima", "Ikram", "Rania", "Manel", "Yasmine", "Selma", "Soumia", "Asma",
    "Khaoula", "Hana", "Rym", "Dalia", "Imene", "Nesrine", "Sirine",
    "Thiziri", "Lila", "Djamila",
]
ALGERIAN_LAST_NAMES = [
    "Benali", "Bouzid", "Mansouri", "Hamdi", "Cherif", "Belkacem", "Sellami",
    "Mebarki", "Khelifi", "Saidi", "Bensalem", "Boudiaf", "Zerrouki",
    "Bouzidi", "Chergui", "Brahimi", "Amrani", "Meziane", "Rahmani", "Ouali",
    "Saadi", "Belaid", "Haddad", "Ferhat", "Larbi",
]


def _gen_password() -> str:
    chars = string.ascii_letters + string.digits + "!@#$%"
    while True:
        pwd = "".join(random.choices(chars, k=12))
        if (any(c.islower() for c in pwd)
                and any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd)):
            return pwd


def gen_identity() -> dict[str, Any]:
    gender = random.choice(["male", "female"])
    first = random.choice(
        ALGERIAN_MALE_NAMES if gender == "male" else ALGERIAN_FEMALE_NAMES)
    return {
        "first_name": first,
        "last_name": random.choice(ALGERIAN_LAST_NAMES),
        "gender": gender,
        "password": _gen_password(),
        "birth_day": random.randint(1, 28),
        "birth_month": random.randint(1, 12),
        "birth_year": random.randint(1980, 2000),
    }


# ==========================================================================
# Temp email
# ==========================================================================

def _http_json(url: str, *, method: str = "GET",
               data: dict | None = None, headers: dict | None = None,
               timeout: float = HTTP_TIMEOUT) -> Any:
    h = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    if headers:
        h.update(headers)
    body = json.dumps(data).encode("utf-8") if data is not None else None
    if body is not None:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _pick_domain(domains: Any) -> str | None:
    if isinstance(domains, dict):
        items = (domains.get("hydra:member") or domains.get("public")
                 or domains.get("domains") or domains.get("data") or [])
    elif isinstance(domains, list):
        items = domains
    else:
        items = []
    if not items:
        return None
    first = items[0]
    return (first.get("domain") or first.get("name")
            if isinstance(first, dict) else str(first) or None)


def _neverla() -> dict[str, str] | None:
    try:
        d = _pick_domain(_http_json("https://mail.neverla.web.id/v1/domains"))
        if not d:
            return None
        u = "".join(random.choices(string.ascii_lowercase + string.digits,
                                   k=10))
        return {"address": f"{u}@{d}", "password": "", "token": "",
                "provider": "neverla"}
    except Exception as exc:
        log.warning(f"neverla failed: {exc}")
        return None


def _mailtm(base: str) -> dict[str, str] | None:
    try:
        d = _pick_domain(_http_json(f"{base}/domains"))
        if not d:
            return None
        u = "".join(random.choices(string.ascii_lowercase + string.digits,
                                   k=10))
        addr = f"{u}@{d}"
        pw = _gen_password()
        _http_json(f"{base}/accounts", method="POST",
                   data={"address": addr, "password": pw})
        tok = _http_json(f"{base}/token", method="POST",
                         data={"address": addr, "password": pw})
        return {"address": addr, "password": pw,
                "token": tok.get("token", "") if isinstance(tok, dict) else "",
                "provider": base}
    except Exception as exc:
        log.warning(f"{base} failed: {exc}")
        return None


def _guerrilla() -> dict[str, str] | None:
    try:
        data = _http_json("https://api.guerrillamail.com/ajax.php"
                          "?f=get_email_address&lang=en&ip=127.0.0.1"
                          "&agent=Mozilla_5.0")
        if not isinstance(data, dict) or not data.get("email_addr"):
            return None
        return {"address": str(data["email_addr"]), "password": "",
                "token": str(data.get("sid_token", "")),
                "provider": "guerrilla"}
    except Exception as exc:
        log.warning(f"guerrilla failed: {exc}")
        return None


def create_email() -> dict[str, str] | None:
    for fn in (_neverla,
               lambda: _mailtm("https://api.mail.tm"),
               lambda: _mailtm("https://api.mail.gw"),
               _guerrilla):
        info = fn()
        if info:
            return info
    return None


# ==========================================================================
# Facebook message filtering + robust code extraction
# ==========================================================================

def _is_facebook_message(msg: dict) -> bool:
    sender_parts: list[str] = []
    for k in ("from", "sender", "from_address", "replyTo", "address",
              "mail_from", "from_name"):
        v = msg.get(k)
        if isinstance(v, str):
            sender_parts.append(v.lower())
        elif isinstance(v, dict):
            sender_parts.extend(str(vv).lower() for vv in v.values()
                                if isinstance(vv, str))
    sender = " ".join(sender_parts)

    if sender:
        if any(p in sender for p in
               ("facebookmail.com", "facebook.com", "meta.com",
                "facebook", "meta")):
            return True
        return False

    subj = str(msg.get("subject", "") or "").lower()
    if any(p in subj for p in ("facebook", "meta", "confirmation code",
                               "security code", "confirm your account")):
        return True
    text = " ".join(str(v) for v in msg.values()
                    if isinstance(v, str)).lower()
    return ("facebookmail.com" in text
            or "facebook, inc." in text
            or "meta platforms" in text)


def _extract_code_from_text(text: str) -> str | None:
    if not text:
        return None
    text = html.unescape(text)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", " ", text)
    text = re.sub(r"\b\d{1,4}[/\-.]\d{1,2}[/\-.]\d{1,4}\b", " ", text)
    text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text)
    text = re.sub(r"\b\d{7,}\b", " ", text)
    text = re.sub(
        r"(?<!\d)(?:\d[\s\-]){3,}\d(?!\d)",
        lambda m: re.sub(r"[\s\-]+", "", m.group(0)),
        text,
    )
    text = re.sub(r"[\s\u00A0]+", " ", text)
    text = re.sub(r"(?:menlo\s+park|willow\s+road)[^\d]{0,20}\d{5}",
                  " ", text, flags=re.I)
    text = re.sub(r"\b94025\b", " ", text)

    EXCLUDE = {
        "94025", "94301", "94304", "10001", "10002",
        "2024", "2025", "2026", "2027", "2028", "2029", "2030",
    }

    def clean(c: str) -> str | None:
        if not c or c in EXCLUDE:
            return None
        if len(c) == 4 and c.startswith(("19", "20")):
            return None
        return c

    for m in re.finditer(
        r"(?:code|رمز|pin|verification|confirmation)\s*(?:is|:|-)?\s*"
        r"([0-9]{4,6})\b",
        text, re.I
    ):
        c = clean(m.group(1))
        if c:
            return c

    for m in re.finditer(
        r"(?:enter|use|type|digits?)\s*(?:the\s*)?(?:5|6)?\s*(?:-\s*)?"
        r"(?:digit\s*)?(?:code\s*)?[:#-]?\s*([0-9]{5,6})\b",
        text, re.I
    ):
        c = clean(m.group(1))
        if c:
            return c

    candidates: list[tuple[int, str]] = []
    for m in re.finditer(r"(?<!\d)(\d{5,6})(?!\d)", text):
        c = clean(m.group(1))
        if c:
            candidates.append((m.start(), c))
    if candidates:
        candidates.sort(key=lambda x: (0 if len(x[1]) == 5 else 1, x[0]))
        return candidates[0][1]

    return None


def _message_fingerprint(msg: Any) -> str:
    if isinstance(msg, dict):
        for key in ("id", "messageId", "mail_id", "_id", "uid", "uuid"):
            if msg.get(key):
                return f"id:{msg[key]}"
        parts = []
        for key in ("subject", "body", "text", "date",
                    "createdAt", "receivedAt", "from", "sender"):
            if msg.get(key):
                parts.append(str(msg[key])[:200])
        if parts:
            return "hash:" + hashlib.sha1(
                "|".join(parts).encode("utf-8", errors="ignore")
            ).hexdigest()[:16]
    elif isinstance(msg, str):
        return "str:" + hashlib.sha1(
            msg[:500].encode("utf-8", errors="ignore")).hexdigest()[:16]
    return "unknown"


def _message_timestamp(msg: dict) -> float:
    for key in ("date", "createdAt", "created_at", "receivedAt",
                "received_at", "internalDate", "timestamp", "time"):
        v = msg.get(key)
        if v is None:
            continue
        if isinstance(v, (int, float)):
            return float(v) / 1000 if v > 1e12 else float(v)
        if isinstance(v, str):
            for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                        "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(v, fmt).timestamp()
                except ValueError:
                    continue
            try:
                return datetime.fromisoformat(
                    v.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
    return 0.0


def _walk_json_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_walk_json_strings(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_walk_json_strings(v))
    return out


def _neverla_fetch_messages(addr: str, timeout: float) -> list[dict]:
    candidates = [
        f"https://mail.neverla.web.id/v1/inbox/{addr}",
        f"https://mail.neverla.web.id/v1/messages?address={addr}",
        f"https://mail.neverla.web.id/v1/messages/{addr}",
        f"https://mail.neverla.web.id/v1/emails/{addr}",
        f"https://mail.neverla.web.id/api/messages?email={addr}",
        f"https://mail.neverla.web.id/api/inbox/{addr}",
    ]
    for url in candidates:
        try:
            r = _http_json(url, timeout=timeout)
        except urllib.error.HTTPError:
            continue
        except Exception:
            continue
        msgs: list[dict] | None = None
        if isinstance(r, list):
            msgs = [m for m in r if isinstance(m, dict)]
        elif isinstance(r, dict):
            for key in ("messages", "inbox", "emails", "data", "items",
                        "hydra:member", "results"):
                v = r.get(key)
                if isinstance(v, list):
                    msgs = [m for m in v if isinstance(m, dict)]
                    break
            if msgs is None and any(
                    k in r for k in ("body", "text", "subject", "html")):
                msgs = [r]
        if msgs is not None:
            return msgs
    return []


def _extract_code_from_message(msg: dict) -> str | None:
    for key in ("subject", "text", "body", "html"):
        v = msg.get(key)
        if isinstance(v, str) and v:
            c = _extract_code_from_text(v)
            if c:
                return c
    parts = []
    for key in ("subject", "body", "text", "html", "content",
                "snippet", "preview", "message"):
        v = msg.get(key)
        if isinstance(v, str) and v:
            parts.append(v)
    if not parts:
        return None
    return _extract_code_from_text("\n".join(parts))


def snapshot_inbox(email_info: dict[str, str]) -> set[str]:
    provider = email_info.get("provider", "")
    if "neverla" in provider:
        addr = email_info.get("address", "")
        if not addr:
            return set()
        msgs = _neverla_fetch_messages(addr, timeout=8.0)
        fb_msgs = [m for m in msgs if _is_facebook_message(m)]
        snaps = {_message_fingerprint(m) for m in fb_msgs}
        log.info(f"snapshot: {len(snaps)} FB message(s) "
                 f"(total {len(msgs)})")
        return snaps
    return set()


def _fetch_code_mailtm(info: dict[str, str], before: set[str],
                       tried: set[str], timeout: float) -> str | None:
    base = info.get("provider", "")
    token = info.get("token", "")
    if not base or not token:
        return None
    try:
        r = _http_json(f"{base}/messages?page=1",
                       headers={"Authorization": f"Bearer {token}"},
                       timeout=timeout)
        items = []
        if isinstance(r, dict):
            items = r.get("hydra:member") or r.get("messages") or []
        elif isinstance(r, list):
            items = r
        for msg in items:
            mid = msg.get("id") if isinstance(msg, dict) else None
            if not mid:
                continue
            full = _http_json(f"{base}/messages/{mid}",
                              headers={"Authorization": f"Bearer {token}"},
                              timeout=timeout)
            text = " ".join(_walk_json_strings(full))
            code = _extract_code_from_text(text)
            if code and code not in tried:
                return code
    except Exception as exc:
        log.warning(f"fetch code {base}: {exc}")
    return None


def _fetch_code_guerrilla(info: dict[str, str], before: set[str],
                          tried: set[str], timeout: float) -> str | None:
    token = info.get("token", "")
    if not token:
        return None
    try:
        r = _http_json(
            "https://api.guerrillamail.com/ajax.php"
            f"?f=check_email&seq=0&sid_token={token}", timeout=timeout)
        mails = r.get("list") if isinstance(r, dict) else []
        for m in (mails or [])[:10]:
            mid = m.get("mail_id")
            if not mid:
                continue
            full = _http_json(
                "https://api.guerrillamail.com/ajax.php"
                f"?f=fetch_email&email_id={mid}&sid_token={token}",
                timeout=timeout)
            text = " ".join(_walk_json_strings(full))
            code = _extract_code_from_text(text)
            if code and code not in tried:
                return code
    except Exception as exc:
        log.warning(f"fetch code guerrilla: {exc}")
    return None


def _fetch_code_neverla(info: dict[str, str], before: set[str],
                        tried: set[str], timeout: float) -> str | None:
    addr = info.get("address", "")
    if not addr:
        return None
    msgs = _neverla_fetch_messages(addr, timeout=timeout)
    if not msgs:
        return None

    fb_msgs = [m for m in msgs if _is_facebook_message(m)]
    if not fb_msgs:
        log.info("neverla: no facebook messages yet "
                 f"(total={len(msgs)}, ignored non-FB)")
        return None

    new_fb = [m for m in fb_msgs if _message_fingerprint(m) not in before]
    old_fb = [m for m in fb_msgs if _message_fingerprint(m) in before]

    new_fb.sort(key=_message_timestamp, reverse=True)
    old_fb.sort(key=_message_timestamp, reverse=True)

    log.info(f"neverla: {len(new_fb)} new FB, {len(old_fb)} old FB")
    for i, m in enumerate(new_fb[:3]):
        subj = str(m.get("subject", ""))[:60]
        frm = (str(m.get("from", "") or m.get("sender", "") or ""))[:40]
        ts = _message_timestamp(m)
        body_snip = ""
        for k in ("text", "body", "html", "content", "snippet"):
            v = m.get(k)
            if isinstance(v, str) and v:
                body_snip = re.sub(r"<[^>]+>", " ", v)[:200]
                body_snip = re.sub(r"\s+", " ", body_snip).strip()
                break
        log.info(f"  FB#{i}: from={frm!r} subj={subj!r} ts={ts} "
                 f"body={body_snip!r}")

    ordered = new_fb + old_fb
    for m in ordered:
        code = _extract_code_from_message(m)
        if code and code not in tried:
            log.info(f"neverla FB code: {code} "
                     f"(new={_message_fingerprint(m) not in before})")
            return code
    return None


def _has_action_needed_email(email_info: dict[str, str],
                             before: set[str]) -> bool:
    if "neverla" not in email_info.get("provider", ""):
        return False
    addr = email_info.get("address", "")
    if not addr:
        return False
    msgs = _neverla_fetch_messages(addr, timeout=6.0)
    for m in msgs:
        if not _is_facebook_message(m):
            continue
        if _message_fingerprint(m) in before:
            continue
        subj = str(m.get("subject", "")).lower()
        frm = (str(m.get("from", "") or m.get("sender", "") or "")).lower()
        if "action needed" in subj or "security@facebookmail.com" in frm:
            return True
    return False


def fetch_new_code(email_info: dict[str, str], before: set[str],
                   tried: set[str], timeout: float = 15.0) -> str | None:
    provider = email_info.get("provider", "")
    if "mail.tm" in provider or "mail.gw" in provider:
        return _fetch_code_mailtm(email_info, before, tried, timeout)
    if "guerrilla" in provider:
        return _fetch_code_guerrilla(email_info, before, tried, timeout)
    if "neverla" in provider:
        return _fetch_code_neverla(email_info, before, tried, timeout)
    for fn in (_fetch_code_neverla, _fetch_code_mailtm,
               _fetch_code_guerrilla):
        c = fn(email_info, before, tried, timeout)
        if c:
            return c
    return None


def wait_for_code(email_info: dict[str, str], chat_id: int | None,
                  before: set[str] | None = None,
                  tried: set[str] | None = None) -> str | None:
    if before is None:
        before = set()
    if tried is None:
        tried = set()
    time.sleep(CODE_FRESH_DELAY_SEC)
    deadline = time.monotonic() + CODE_WAIT_AUTO_SEC
    while time.monotonic() < deadline:
        code = fetch_new_code(email_info, before, tried, timeout=8.0)
        if code:
            log.info(f"auto code for {email_info['address']}: {code}")
            return code
        time.sleep(3.0)
    if chat_id is None or _ACTIVE_BOT is None:
        return None
    ev = threading.Event()
    slot = {"event": ev, "code": None, "chat_id": chat_id}
    with _pending_lock:
        _pending_codes[email_info["address"]] = slot
    _send_tg_sync(
        chat_id,
        f"📩 <b>رمز التحقق مطلوب</b>\n"
        f"البريد: <code>{esc(email_info['address'])}</code>\n"
        f"افتح صندوق البريد، وانسخ الرمز (5-6 أرقام) وأرسله هنا كرسالة.\n"
        f"البوت ينتظر {CODE_WAIT_OPERATOR_SEC} ثانية..."
    )
    try:
        ev.wait(timeout=CODE_WAIT_OPERATOR_SEC)
    finally:
        with _pending_lock:
            _pending_codes.pop(email_info["address"], None)
    return slot["code"]


# ==========================================================================
# Tor helpers
# ==========================================================================

def _tor_port_check(port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
    finally:
        s.close()


def _get_tor_ip(port: int) -> str:
    try:
        r = subprocess.run(
            ["curl", "-sS", "--max-time", "10", "--socks5-hostname",
             f"127.0.0.1:{port}", "https://ipinfo.io/json"],
            capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            return str(data.get("ip", "?"))
    except Exception:
        pass
    return "?"


def _tor_test(port: int) -> str:
    try:
        _tor_port_check(port)
    except OSError as exc:
        return f"❌ tor port <code>{port}</code>: {esc(exc)}"
    try:
        r = subprocess.run(
            ["curl", "-sS", "--max-time", "15", "--socks5-hostname",
             f"127.0.0.1:{port}", "https://ipinfo.io/json"],
            capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return f"❌ curl: {esc(r.stderr.strip()[:200])}"
        data = json.loads(r.stdout)
        ip = esc(data.get("ip", "?"))
        ctl_status = _check_control_port(_config.tor_control_port)
        return (f"✅ tor active. exit IP: <code>{ip}</code>\n"
                f"control port <code>{_config.tor_control_port}</code>: "
                f"{ctl_status}")
    except Exception as exc:
        return f"❌ {esc(exc)}"


def _check_control_port(port: int) -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.connect(("127.0.0.1", port))
        sock.close()
    except OSError as exc:
        return f"❌ not reachable ({exc})"
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.connect(("127.0.0.1", port))
        sock.sendall(b"AUTHENTICATE\r\n")
        time.sleep(0.3)
        resp = sock.recv(256).decode("utf-8", errors="replace")
        sock.close()
        if resp.startswith("250"):
            return "✅ auth ok (rotation available)"
        return f"⚠️ auth failed: {esc(resp[:60])}"
    except Exception as exc:
        return f"⚠️ {esc(exc)}"


def _read_tor_resp(sock: socket.socket, timeout: float = 3.0) -> str:
    sock.settimeout(timeout)
    chunks: list[bytes] = []
    while True:
        try:
            data = sock.recv(1024)
        except socket.timeout:
            break
        if not data:
            break
        chunks.append(data)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        lines = text.split("\r\n")
        if lines and (lines[-1].startswith("250 ")
                      or lines[-1].startswith("5")):
            break
        if len(text) > 4096:
            break
    return b"".join(chunks).decode("utf-8", errors="replace")


def tor_new_circuit(control_port: int) -> tuple[bool, str]:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect(("127.0.0.1", control_port))
    except OSError as exc:
        return (False, f"control port {control_port} unreachable: {exc}")
    try:
        sock.sendall(b"AUTHENTICATE\r\n")
        time.sleep(0.3)
        resp = _read_tor_resp(sock)
        if not resp.startswith("250"):
            return (False, f"auth failed: {resp[:100]}")
        sock.sendall(b"SIGNAL NEWNYM\r\n")
        time.sleep(0.3)
        resp = _read_tor_resp(sock)
        try:
            sock.sendall(b"QUIT\r\n")
        except Exception:
            pass
        if not resp.startswith("250"):
            return (False, f"NEWNYM failed: {resp[:100]}")
        return (True, "newnym sent")
    except Exception as exc:
        return (False, f"error: {exc}")
    finally:
        try:
            sock.close()
        except Exception:
            pass


def rotate_tor_circuit(control_port: int,
                       socks_port: int) -> tuple[bool, str, str]:
    ip_before = _get_tor_ip(socks_port)
    ok, msg = tor_new_circuit(control_port)
    if not ok:
        return (False, msg, ip_before)
    for _ in range(3):
        time.sleep(4.0)
        ip_after = _get_tor_ip(socks_port)
        if ip_after != ip_before and ip_after != "?":
            return (True, f"{msg}, IP {ip_before} → {ip_after}", ip_after)
    return (True, f"{msg}, IP unchanged ({ip_before})",
            _get_tor_ip(socks_port))


def _get_current_exit_ip() -> str:
    if _config.proxy_mode == "tor":
        return _get_tor_ip(_config.tor_port)
    proxy = _proxy_pool.current()
    if proxy is None:
        return "?"
    return _get_exit_ip_via_proxy(proxy)


def _preflight_check(config: Config) -> str | None:
    if config.proxy_mode == "tor":
        try:
            _tor_port_check(config.tor_port)
        except OSError as exc:
            return f"❌ tor port <code>{config.tor_port}</code>: {esc(exc)}"
        return None
    if _proxy_pool.size() == 0:
        return ("❌ no proxies loaded — send proxies.txt as Document "
                "(📎 → File) or use <code>/proxyfile</code>")
    if _proxy_pool.usable() == 0:
        return ("⚠️ all proxies burned — <code>/clearproxies</code> "
                "then re-send file")
    return None


def _rotate_current_exit(config: Config) -> tuple[bool, str, str]:
    if config.proxy_mode == "tor":
        return rotate_tor_circuit(config.tor_control_port, config.tor_port)
    old = _proxy_pool.current()
    _proxy_pool.mark_current_burned()
    nxt = _proxy_pool.next()
    if nxt is None:
        return (False, "no next proxy in pool", "?")
    new_ip = _get_exit_ip_via_proxy(nxt)
    old_str = old.short() if old else "?"
    return (True, f"proxy {old_str} → {nxt.short()}", new_ip)


# ==========================================================================
# JS helpers
# ==========================================================================

JS_HELPERS = r"""
window.__fb = window.__fb || {};

window.__fb.norm = function(s) {
    return (s || '').replace(/[\s\u00A0]+/g, ' ').trim().toLowerCase();
};

window.__fb.walk = function(selector) {
    const out = [];
    const seen = new Set();
    const rec = (root) => {
        if (!root) return;
        try {
            root.querySelectorAll(selector).forEach(e => {
                if (!seen.has(e)) { seen.add(e); out.push(e); }
            });
        } catch (e) {}
        try {
            root.querySelectorAll('*').forEach(e => {
                if (e.shadowRoot) rec(e.shadowRoot);
            });
        } catch (e) {}
    };
    rec(document);
    return out;
};

window.__fb.visible = function(el, allowOpacity) {
    try {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        if (r.width <= 0 || r.height <= 0) return false;
        if (s.visibility === 'hidden' || s.display === 'none') return false;
        if (!allowOpacity && s.opacity === '0') return false;
        return true;
    } catch (e) { return false; }
};

window.__fb.clickReal = function(el) {
    try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
    try { el.focus(); } catch (e) {}
    const box = el.getBoundingClientRect();
    const cx = box.left + box.width / 2;
    const cy = box.top + box.height / 2;
    const opts = {bubbles: true, cancelable: true, view: window,
                  clientX: cx, clientY: cy, button: 0};
    try { el.dispatchEvent(new PointerEvent('pointerdown', opts)); } catch (e) {}
    try { el.dispatchEvent(new MouseEvent('mousedown', opts)); } catch (e) {}
    try { el.dispatchEvent(new PointerEvent('pointerup', opts)); } catch (e) {}
    try { el.dispatchEvent(new MouseEvent('mouseup', opts)); } catch (e) {}
    try { el.click(); } catch (e) {}
    try { el.dispatchEvent(new MouseEvent('click', opts)); } catch (e) {}
};

window.__fb.dismissErrorModal = function() {
    const buttons = window.__fb.walk('button')
        .concat(window.__fb.walk('[role="button"]'))
        .concat(window.__fb.walk('[aria-label="OK"]'))
        .concat(window.__fb.walk('[aria-label="Close"]'));
    for (const el of buttons) {
        if (!window.__fb.visible(el)) continue;
        const t = ((el.textContent || '') + ' '
            + (el.getAttribute('aria-label') || '')).trim().toLowerCase();
        if (t === 'ok' || t === 'close' || t === '×' || t === 'x'
            || t === 'got it' || t === 'dismiss') {
            window.__fb.clickReal(el);
            return 'clicked:' + t;
        }
    }
    for (const d of window.__fb.walk('[role="dialog"], [aria-modal="true"]')) {
        if (!window.__fb.visible(d)) continue;
        const bs = d.querySelectorAll('button, [role="button"]');
        for (const b of bs) {
            if (window.__fb.visible(b)) {
                window.__fb.clickReal(b);
                return 'dialog_btn:' + (b.textContent || '').trim().slice(0,20);
            }
        }
    }
    return 'no_modal';
};

window.__fb.inputs = function() {
    const list = window.__fb.walk('input').concat(window.__fb.walk('textarea'));
    return list.filter(el => {
        const t = (el.type || '').toLowerCase();
        if (['hidden','checkbox','radio','submit','button','file'].includes(t)) return false;
        return window.__fb.visible(el);
    });
};

window.__fb.info = function(el) {
    return window.__fb.norm([
        el.placeholder || '',
        el.getAttribute('aria-label') || '',
        el.name || '',
        el.id || '',
        el.type || '',
        el.getAttribute('data-testid') || '',
    ].join(' '));
};

window.__fb.textOf = function(el) {
    return window.__fb.norm(el ? (el.textContent || '') : '');
};

window.__fb.setValue = function(el, value) {
    try { el.focus(); } catch (e) {}
    try {
        const proto = el.tagName === 'TEXTAREA'
            ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        setter.call(el, value);
    } catch (e) {
        el.value = value;
    }
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    el.dispatchEvent(new Event('blur', {bubbles: true}));
};

window.__fb.findByLabel = function(labelText) {
    const lt = window.__fb.norm(labelText);
    const inputs = window.__fb.inputs();
    for (const el of inputs) {
        if (window.__fb.info(el).indexOf(lt) !== -1) {
            return {el: el, how: 'attr'};
        }
    }
    for (const el of inputs) {
        if (el.id) {
            try {
                const lbl = document.querySelector('label[for="' + el.id + '"]');
                if (lbl && window.__fb.textOf(lbl).indexOf(lt) !== -1) {
                    return {el: el, how: 'label'};
                }
            } catch (e) {}
        }
    }
    for (const el of inputs) {
        let p = el.parentElement;
        for (let i = 0; i < 3 && p; i++, p = p.parentElement) {
            const txt = window.__fb.norm(p.textContent || '');
            if (txt.length > 150) break;
            if (txt.indexOf(lt) !== -1) {
                return {el: el, how: 'parent' + i};
            }
        }
    }
    return null;
};

window.__fb.fillField = function(keywords, value, position) {
    for (const kw of keywords) {
        const found = window.__fb.findByLabel(kw);
        if (found) {
            window.__fb.setValue(found.el, value);
            return 'ok_' + found.how + ':' + kw;
        }
    }
    if (position !== null && position !== undefined) {
        const inputs = window.__fb.inputs();
        if (position >= 0 && position < inputs.length) {
            window.__fb.setValue(inputs[position], value);
            return 'ok_pos:' + position;
        }
    }
    return 'not_found';
};

window.__fb.fillByType = function(typeAttr, value) {
    const inputs = window.__fb.inputs().filter(el =>
        (el.type || '').toLowerCase() === typeAttr);
    if (!inputs.length) return 'not_found';
    window.__fb.setValue(inputs[0], value);
    return 'ok_type:' + typeAttr;
};

window.__fb.fillCode = function(code) {
    const inputs = window.__fb.inputs();
    let target = null;
    for (const el of inputs) {
        const info = window.__fb.info(el);
        if (info.indexOf('code') !== -1 || info.indexOf('رمز') !== -1
            || el.inputMode === 'numeric' || el.maxLength === 6
            || el.maxLength === 5) {
            target = el;
            break;
        }
    }
    if (!target && inputs.length > 0) target = inputs[0];
    if (!target) return 'no_input';
    window.__fb.setValue(target, code);
    return 'ok:' + window.__fb.info(target).slice(0, 40);
};

window.__fb.getCodeValue = function() {
    const inputs = window.__fb.inputs();
    let target = null;
    for (const el of inputs) {
        const info = window.__fb.info(el);
        if (info.indexOf('code') !== -1 || info.indexOf('رمز') !== -1
            || el.inputMode === 'numeric' || el.maxLength === 5
            || el.maxLength === 6) {
            target = el;
            break;
        }
    }
    if (!target && inputs.length > 0) target = inputs[0];
    return target ? (target.value || '') : '';
};

window.__fb.focusCodeInput = function() {
    const inputs = window.__fb.inputs();
    let target = null;
    for (const el of inputs) {
        const info = window.__fb.info(el);
        if (info.indexOf('code') !== -1 || info.indexOf('رمز') !== -1
            || el.inputMode === 'numeric' || el.maxLength === 5
            || el.maxLength === 6) {
            target = el;
            break;
        }
    }
    if (!target && inputs.length > 0) target = inputs[0];
    if (!target) return 'no_input';
    try {
        const setter = Object.getOwnPropertyDescriptor(
            HTMLInputElement.prototype, 'value').set;
        setter.call(target, '');
        target.dispatchEvent(new Event('input', {bubbles: true}));
    } catch (e) {}
    target.focus();
    return 'ok';
};

window.__fb.clickDidntGetCode = function() {
    const buttons = window.__fb.walk('button')
        .concat(window.__fb.walk('[role="button"]'))
        .concat(window.__fb.walk('a'));
    const prefer = ["didn't get", "did not get", "resend", "send again",
                    "لم تستلم", "أعد إرسال"];
    for (const el of buttons) {
        if (!window.__fb.visible(el)) continue;
        const t = ((el.textContent || '') + ' '
            + (el.getAttribute('aria-label') || '')).toLowerCase();
        if (prefer.some(w => t.indexOf(w) !== -1)) {
            window.__fb.clickReal(el);
            return 'ok:' + t.slice(0, 40);
        }
    }
    return 'not_found';
};

window.__fb.clickContinue = function() {
    const candidates = window.__fb.walk('button')
        .concat(window.__fb.walk('input[type="submit"]'))
        .concat(window.__fb.walk('[role="button"]'));
    const prefer = ['continue','confirm','verify','next','submit',
                    'متابعة','تأكيد','تحقق'];
    for (const el of candidates) {
        if (!window.__fb.visible(el)) continue;
        const text = ((el.textContent || '') + ' '
            + (el.getAttribute('aria-label') || '') + ' '
            + (el.value || '')).toLowerCase();
        if (prefer.some(w => text.indexOf(w) !== -1)) {
            el.scrollIntoView({block: 'center'});
            window.__fb.clickReal(el);
            return 'ok:' + text.trim().slice(0, 40);
        }
    }
    return 'not_found';
};

window.__fb.dropdownTriggers = function() {
    const all = window.__fb.walk('*');
    const triggers = [];
    const seen = new Set();
    for (const el of all) {
        if (seen.has(el)) continue;
        if (!window.__fb.visible(el)) continue;
        const tag = (el.tagName || '').toLowerCase();
        if (['script','style','html','body','input','textarea','label'].includes(tag)) continue;
        const own = window.__fb.norm(el.textContent || '');
        if (own.length === 0 || own.length > 60) continue;
        let childHasText = false;
        for (const c of el.children) {
            if (window.__fb.norm(c.textContent || '') === own) {
                childHasText = true;
                break;
            }
        }
        if (childHasText) continue;
        const role = (el.getAttribute('role') || '').toLowerCase();
        const haspop = (el.getAttribute('aria-haspopup') || '').toLowerCase();
        const expanded = el.getAttribute('aria-expanded');
        const aria = window.__fb.norm(el.getAttribute('aria-label') || '');
        const ph = window.__fb.norm(el.getAttribute('placeholder') || '');
        let isPointer = false;
        try {
            const cs = getComputedStyle(el);
            isPointer = cs.cursor === 'pointer';
        } catch (e) {}
        const looksLikeTrigger = (
            tag === 'select' || role === 'combobox' ||
            haspop === 'listbox' || haspop === 'true' ||
            expanded !== null || el.hasAttribute('tabindex') ||
            isPointer || tag === 'button'
        );
        if (!looksLikeTrigger) continue;
        seen.add(el);
        const r = el.getBoundingClientRect();
        triggers.push({
            el: el, text: own, aria: aria, ph: ph, role: role,
            tag: tag, w: Math.round(r.width), h: Math.round(r.height),
            top: Math.round(r.top)
        });
    }
    return triggers;
};

window.__fb.openDropdown = function(keywords, excludeTexts) {
    const kws = keywords.map(k => window.__fb.norm(k));
    const excl = (excludeTexts || []).map(k => window.__fb.norm(k));
    const triggers = window.__fb.dropdownTriggers();
    let best = null;
    for (const t of triggers) {
        const full = (t.text + ' ' + t.aria + ' ' + t.ph).trim();
        if (excl.some(e => e && full.indexOf(e) !== -1 && !kws.some(k => full === k))) continue;
        for (const kw of kws) {
            if (t.text === kw || t.aria === kw) { best = t; break; }
        }
        if (best) break;
    }
    if (!best) {
        for (const t of triggers) {
            const full = (t.text + ' ' + t.aria + ' ' + t.ph).trim();
            if (kws.some(kw => full.indexOf(kw) !== -1)) { best = t; break; }
        }
    }
    if (!best) {
        return JSON.stringify({
            ok: false, reason: 'trigger_not_found',
            triggers: triggers.slice(0, 20).map(t =>
                `${t.tag}/${t.role} "${t.text}" aria="${t.aria}" ${t.w}x${t.h}`)
        });
    }
    window.__fb.lastTrigger = best.el;
    window.__fb.clickReal(best.el);
    return JSON.stringify({ok: true, clicked: best.text, tag: best.tag});
};

window.__fb.visibleOptions = function() {
    const out = [];
    const seen = new Set();
    const push = (el, source) => {
        if (!el || seen.has(el)) return;
        if (!window.__fb.visible(el, true)) return;
        const t = window.__fb.norm(el.textContent || '');
        if (!t || t.length > 60) return;
        for (const c of el.children) {
            if (window.__fb.norm(c.textContent || '') === t) return;
        }
        if (window.__fb.lastTrigger === el) return;
        seen.add(el);
        out.push({el: el, text: t, source: source});
    };
    for (const el of window.__fb.walk("[role='option']")) push(el, 'role_option');
    for (const el of window.__fb.walk("[role='listbox'] *, [role='menu'] *")) {
        if (window.__fb.visible(el, true)) {
            const t = window.__fb.norm(el.textContent || '');
            if (t && t.length <= 40) push(el, 'listbox');
        }
    }
    for (const el of window.__fb.walk("li")) push(el, 'li');
    for (const el of window.__fb.walk("div, span")) {
        if (!window.__fb.visible(el, true)) continue;
        try {
            const cs = getComputedStyle(el);
            if (cs.cursor !== 'pointer') continue;
        } catch (e) { continue; }
        const t = window.__fb.norm(el.textContent || '');
        if (t && t.length <= 40) push(el, 'pointer');
    }
    return out;
};

window.__fb.pickOpenOption = function(values, texts, containsMode) {
    const vals = (values || []).map(v => window.__fb.norm(String(v)));
    const txts = (texts || []).map(v => window.__fb.norm(String(v)));
    const opts = window.__fb.visibleOptions();
    for (const o of opts) {
        if (vals.includes(o.text) || txts.includes(o.text)) {
            window.__fb.clickReal(o.el);
            return JSON.stringify({ok: true, matched: o.text, via: o.source});
        }
    }
    for (const o of opts) {
        for (const v of vals.concat(txts)) {
            if (v && (o.text.startsWith(v) || o.text.indexOf(v) !== -1)) {
                window.__fb.clickReal(o.el);
                return JSON.stringify({ok: true, matched: o.text, via: o.source, partial: true});
            }
        }
    }
    return JSON.stringify({ok: false, reason: 'no_match',
        sample: opts.slice(0, 15).map(o => o.text)});
};

window.__fb.nativeSelectBirthday = function(m, d, y) {
    const selects = window.__fb.walk('select')
        .filter(s => window.__fb.visible(s));
    if (selects.length < 3) return 'too_few_selects:' + selects.length;
    const pick = (s, values, texts) => {
        const norm = x => (x || '').trim().toLowerCase();
        for (const v of values) {
            if (!v) continue;
            for (const opt of s.options) {
                if (norm(opt.value) === norm(v)) {
                    s.value = opt.value;
                    s.dispatchEvent(new Event('input', {bubbles: true}));
                    s.dispatchEvent(new Event('change', {bubbles: true}));
                    return opt.text;
                }
            }
        }
        for (const t of texts) {
            if (!t) continue;
            const tl = norm(t);
            for (const opt of s.options) {
                if (norm(opt.text) === tl) {
                    s.value = opt.value;
                    s.dispatchEvent(new Event('input', {bubbles: true}));
                    s.dispatchEvent(new Event('change', {bubbles: true}));
                    return opt.text;
                }
            }
        }
        return null;
    };
    const months = ['January','February','March','April','May','June',
                    'July','August','September','October','November','December'];
    const mName = months[m - 1];
    const mAbbr = mName.slice(0, 3);
    const monthSel = selects[0], daySel = selects[1], yearSel = selects[2];
    const mr = pick(monthSel, [String(m), String(m).padStart(2,'0'), mName, mName.toLowerCase(), mAbbr, mAbbr.toLowerCase()], [mName, mAbbr, String(m)]);
    const dr = pick(daySel, [String(d), String(d).padStart(2,'0')], [String(d)]);
    const yr = pick(yearSel, [String(y)], [String(y)]);
    return 'native m=' + (mr||'x') + ' d=' + (dr||'x') + ' y=' + (yr||'x');
};

window.__fb.submitForm = function() {
    const candidates = []
        .concat(window.__fb.walk('button'))
        .concat(window.__fb.walk('input[type="submit"]'))
        .concat(window.__fb.walk('[role="button"]'));
    const prefer = ['submit','create account','sign up','signup',
                    'get started','next','متابعة','إنشاء حساب','تسجيل'];
    for (const el of candidates) {
        if (!window.__fb.visible(el)) continue;
        const text = ((el.textContent || '') + ' '
            + (el.getAttribute('aria-label') || '') + ' '
            + (el.value || '')).toLowerCase();
        if (prefer.some(w => text.indexOf(w) !== -1)) {
            el.scrollIntoView({block: 'center'});
            window.__fb.clickReal(el);
            return 'ok:' + text.trim().slice(0, 40);
        }
    }
    return 'not_found';
};

window.__fb.formReady = function() {
    return window.__fb.inputs().length;
};

window.__fb.dismissPopups = function() {
    const labels = ['allow all cookies','accept all',
                    'only allow essential cookies',
                    'decline optional cookies','not now'];
    for (const b of window.__fb.walk('button')
            .concat(window.__fb.walk('[role="button"]'))) {
        if (!window.__fb.visible(b)) continue;
        const t = (b.textContent || '').trim().toLowerCase();
        if (labels.some(l => t.indexOf(l) !== -1)) {
            window.__fb.clickReal(b);
            return 'clicked:' + t;
        }
    }
    return 'none';
};

window.__fb.dumpInputs = function() {
    return window.__fb.inputs().map((e, i) => {
        const p = e.parentElement;
        const pt = p ? window.__fb.norm(p.textContent || '').slice(0, 60) : '';
        return `[${i}] type=${e.type} ph="${(e.placeholder||'').slice(0,30)}" `
            + `aria="${(e.getAttribute('aria-label')||'').slice(0,30)}" `
            + `name="${e.name}" id="${e.id}" parent="${pt}"`;
    });
};
"""


def _inject_js(driver) -> bool:
    try:
        driver.execute_script(JS_HELPERS)
        return bool(driver.execute_script(
            "return typeof window.__fb === 'object'"))
    except Exception as exc:
        log.warning(f"js inject failed: {exc}")
        return False


def _js(driver, script: str, *args) -> Any:
    try:
        return driver.execute_script(script, *args)
    except Exception as exc:
        log.warning(f"js error: {type(exc).__name__}: {str(exc)[:120]}")
        return None


def _visible_text(driver) -> str:
    try:
        return (driver.execute_script(
            "return document.body ? (document.body.innerText || '') : ''"
        ) or "").lower()
    except Exception:
        return ""


def _is_human_checkpoint(driver) -> bool:
    try:
        url = driver.current_url.lower()
        body = _visible_text(driver)[:3000]
        if "/check" in url and any(p in body for p in (
                "confirm you're human", "confirm you’re human",
                "use your profile", "takes about a minute")):
            return True
        if any(p in body for p in (
                "confirm you're human", "confirm you’re human",
                "confirm you are human", "use your profile")):
            return True
        return False
    except Exception:
        return False


def _is_captcha(driver) -> bool:
    try:
        url = driver.current_url.lower()
        if ("captcha" in url or "/checkpoint" in url
                or "/check/" in url):
            return True
        if _is_human_checkpoint(driver):
            return True
        body = _visible_text(driver)[:2500]
        return any(p in body for p in (
            "security code", "enter the characters you see",
            "confirm your identity", "we need to verify",
            "please confirm your identity"))
    except Exception:
        return False


def _check_c_user_cookie(driver) -> str | None:
    try:
        for c in driver.get_cookies():
            if c.get("name") == "c_user" and c.get("value"):
                return str(c["value"])
    except Exception:
        pass
    return None


def _wait_for_c_user(driver, timeout: float = 6.0) -> str | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = _check_c_user_cookie(driver)
        if v:
            return v
        time.sleep(0.5)
    return None


def build_firefox(config: Config) -> webdriver.Firefox:
    opts = FirefoxOptions()
    if config.firefox_binary:
        opts.binary_location = config.firefox_binary
    if config.headless:
        opts.add_argument("-headless")

    if config.proxy_mode == "tor":
        opts.set_preference("network.proxy.type", 1)
        opts.set_preference("network.proxy.socks", "127.0.0.1")
        opts.set_preference("network.proxy.socks_port", config.tor_port)
        opts.set_preference("network.proxy.socks_version", 5)
        opts.set_preference("network.proxy.socks_remote_dns", True)
    else:
        proxy = _proxy_pool.next()
        if proxy is None:
            raise RuntimeError(
                "no proxies in pool — send proxies.txt as Document or "
                "use /proxyfile")
        log.info(f"using proxy: {proxy.short()}")
        opts.set_preference("network.proxy.type", 1)
        if proxy.scheme == "socks5":
            opts.set_preference("network.proxy.socks", proxy.host)
            opts.set_preference("network.proxy.socks_port", proxy.port)
            opts.set_preference("network.proxy.socks_version", 5)
            opts.set_preference("network.proxy.socks_remote_dns", True)
            if proxy.username:
                opts.set_preference("network.proxy.socks_username",
                                    proxy.username)
                opts.set_preference("network.proxy.socks_password",
                                    proxy.password)
        else:
            opts.set_preference("network.proxy.http", proxy.host)
            opts.set_preference("network.proxy.http_port", proxy.port)
            opts.set_preference("network.proxy.ssl", proxy.host)
            opts.set_preference("network.proxy.ssl_port", proxy.port)

    opts.set_preference("dom.webdriver.enabled", False)
    opts.set_preference("useAutomationExtension", False)
    opts.set_preference("intl.accept_languages", "en-US,en")
    opts.set_preference("privacy.trackingprotection.enabled", False)

    for pref, val in [
        ("browser.shell.checkDefaultBrowser", False),
        ("browser.shell.skipDefaultBrowserCheck", True),
        ("browser.shell.pinPromptShown", True),
        ("browser.aboutwelcome.enabled", False),
        ("browser.startup.homepage_override.mstone", "ignore"),
        ("datareporting.policy.dataSubmissionPolicyBypassNotification", True),
        ("toolkit.telemetry.reportingpolicy.firstRun", False),
    ]:
        try:
            opts.set_preference(pref, val)
        except Exception:
            pass

    driver = webdriver.Firefox(options=opts)
    driver.set_page_load_timeout(60)
    try:
        driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    except Exception:
        pass
    return driver


def _wait_form_ready(driver, timeout: float = 25.0) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        if _is_captcha(driver):
            return (False, "captcha")
        _inject_js(driver)
        n = _js(driver, "return window.__fb.formReady()") or 0
        if n and n != last:
            log.info(f"form inputs visible: {n}")
            last = n
        if n > 0:
            return (True, "ok")
        time.sleep(0.4)
    return (False, "timeout")


def _open_and_pick(driver, trigger_keywords: list[str],
                   option_values: list[str], option_texts: list[str],
                   exclude_texts: list[str] | None = None) -> tuple[bool, str]:
    res_raw = _js(driver,
                  "return window.__fb.openDropdown(arguments[0], "
                  "arguments[1])",
                  trigger_keywords, exclude_texts or [])
    try:
        res = json.loads(res_raw) if res_raw else {}
    except Exception:
        res = {"ok": False, "reason": "bad_json", "raw": str(res_raw)[:100]}
    if not res.get("ok"):
        return (False, f"open_fail:{res.get('reason')} "
                       f"{str(res.get('triggers',''))[:150]}")
    clicked = res.get("clicked", "?")
    time.sleep(0.35)
    deadline = time.monotonic() + 4.0
    last_sample = ""
    while time.monotonic() < deadline:
        pick_raw = _js(driver,
                       "return window.__fb.pickOpenOption("
                       "arguments[0], arguments[1], false)",
                       option_values, option_texts)
        try:
            pick = json.loads(pick_raw) if pick_raw else {}
        except Exception:
            pick = {}
        if pick.get("ok"):
            return (True, f"picked:{pick.get('matched')} ({pick.get('via')})")
        last_sample = str(pick.get("sample", ""))[:200]
        time.sleep(0.25)
    return (False,
            f"no_option (trigger='{clicked}', sample={last_sample})")


def _fill_birthday(driver, identity: dict) -> tuple[bool, str]:
    _inject_js(driver)
    nat_raw = _js(driver,
                  "return window.__fb.nativeSelectBirthday("
                  "arguments[0], arguments[1], arguments[2])",
                  identity["birth_month"], identity["birth_day"],
                  identity["birth_year"])
    if nat_raw and str(nat_raw).startswith("native m="):
        if ("m=x" not in str(nat_raw)
                and "d=x" not in str(nat_raw)
                and "y=x" not in str(nat_raw)):
            log.info(f"birthday (native): {nat_raw}")
            return (True, str(nat_raw))
    months = ["January", "February", "March", "April", "May", "June",
              "July", "August", "September", "October", "November", "December"]
    m = identity["birth_month"]
    d = identity["birth_day"]
    y = identity["birth_year"]
    m_name = months[m - 1]
    m_abbr = m_name[:3]
    ok_m, why_m = _open_and_pick(
        driver, ["month", "birthday month", "mm"],
        [str(m), f"{m:02d}", m_name.lower(), m_abbr.lower()],
        [m_name, m_abbr, str(m)], exclude_texts=["birthday"])
    log.info(f"birthday month: {ok_m} ({why_m})")
    if not ok_m:
        return (False, f"month:{why_m}")
    time.sleep(random.uniform(0.3, 0.5))
    ok_d, why_d = _open_and_pick(
        driver, ["day", "birthday day", "dd"],
        [str(d), f"{d:02d}"], [str(d)], exclude_texts=["birthday"])
    log.info(f"birthday day: {ok_d} ({why_d})")
    if not ok_d:
        return (False, f"day:{why_d}")
    time.sleep(random.uniform(0.3, 0.5))
    ok_y, why_y = _open_and_pick(
        driver, ["year", "birthday year", "yyyy"],
        [str(y)], [str(y)], exclude_texts=["birthday"])
    log.info(f"birthday year: {ok_y} ({why_y})")
    if not ok_y:
        return (False, f"year:{why_y}")
    time.sleep(random.uniform(0.3, 0.5))
    return (True, f"m={m_name} d={d} y={y}")


def _fill_gender(driver, identity: dict) -> tuple[bool, str]:
    _inject_js(driver)
    male = identity["gender"] == "male"
    rv = "1" if male else "2"
    res = _js(driver,
              "for (const r of window.__fb.walk("
              "\"input[name='sex'][value='\" + arguments[0] + \"']\")) {"
              "  if (window.__fb.visible(r)) { window.__fb.clickReal(r); "
              "return 'ok_radio'; }"
              "} return 'not_found';", rv)
    if str(res) == "ok_radio":
        log.info("gender: ok_radio")
        return (True, "radio")
    values = (["male", "man", "m", "1"] if male
              else ["female", "woman", "f", "2"])
    texts = ["Male", "Man"] if male else ["Female", "Woman"]
    ok_g, why_g = _open_and_pick(
        driver, ["select your gender", "gender"],
        values, texts, exclude_texts=[])
    log.info(f"gender pick: {ok_g} ({why_g})")
    if not ok_g:
        return (False, why_g)
    time.sleep(random.uniform(0.4, 0.7))
    return (True, why_g)


def _fill_form(driver, identity: dict, email: str) -> tuple[bool, str]:
    _inject_js(driver)
    dump = _js(driver, "return window.__fb.dumpInputs()") or []
    log.info("visible inputs:")
    for line in dump:
        log.info(f"  {line}")
    r = _js(driver,
            "return window.__fb.fillField("
            "arguments[0], arguments[1], arguments[2])",
            ["first name", "firstname", "given name",
             "الاسم الأول", "الاسم"],
            identity["first_name"], 0)
    log.info(f"fill first: {r}")
    if not str(r).startswith("ok"):
        return (False, f"first_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))
    r = _js(driver,
            "return window.__fb.fillField("
            "arguments[0], arguments[1], arguments[2])",
            ["last name", "lastname", "surname", "family name",
             "اللقب", "اسم العائلة"],
            identity["last_name"], 1)
    log.info(f"fill last: {r}")
    if not str(r).startswith("ok"):
        return (False, f"last_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))
    ok, why = _fill_birthday(driver, identity)
    if not ok:
        return (False, f"birthday:{why}")
    time.sleep(random.uniform(0.3, 0.6))
    ok, why = _fill_gender(driver, identity)
    if not ok:
        return (False, f"gender:{why}")
    time.sleep(random.uniform(0.3, 0.6))
    r = _js(driver,
            "return window.__fb.fillField("
            "arguments[0], arguments[1], arguments[2])",
            ["mobile number", "email", "reg_email", "phone", "contact",
             "البريد", "الهاتف"],
            email, 2)
    log.info(f"fill email: {r}")
    if not str(r).startswith("ok"):
        r2 = _js(driver,
                 "return window.__fb.fillByType("
                 "arguments[0], arguments[1])",
                 "email", email)
        log.info(f"fill email by type: {r2}")
        if not str(r2).startswith("ok"):
            return (False, f"email:{r}")
    time.sleep(random.uniform(0.3, 0.6))
    r = _js(driver,
            "return window.__fb.fillField("
            "arguments[0], arguments[1], null)",
            ["re-enter email", "confirm email", "re-enter",
             "reg_email_confirmation"], email)
    log.info(f"fill confirm (optional): {r}")
    time.sleep(random.uniform(0.2, 0.4))
    r = _js(driver,
            "return window.__fb.fillByType("
            "arguments[0], arguments[1])",
            "password", identity["password"])
    log.info(f"fill password: {r}")
    if not str(r).startswith("ok"):
        r2 = _js(driver,
                 "return window.__fb.fillField("
                 "arguments[0], arguments[1], null)",
                 ["password", "reg_passwd", "كلمة السر", "كلمة المرور"],
                 identity["password"])
        log.info(f"fill password fallback: {r2}")
        if not str(r2).startswith("ok"):
            return (False, f"password:{r}")
    time.sleep(random.uniform(0.3, 0.6))
    return (True, "ok")


def _wait_outcome(driver, orig_url: str, orig_body: str,
                  timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.2)
        try:
            if driver.current_url != orig_url:
                return
        except Exception:
            pass
        cur = _visible_text(driver)[:800]
        if cur and cur != orig_body[:800]:
            return


def _wait_page_loaded(driver, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if driver.execute_script(
                    "return document.readyState") == "complete":
                return
        except Exception:
            pass
        time.sleep(0.3)


def _wait_confirm_outcome(driver, orig_url: str, orig_body: str,
                          timeout: float = 12.0) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.6)
        try:
            cur_url = driver.current_url
        except Exception:
            cur_url = orig_url
        cur_body = _visible_text(driver)
        if cur_url != orig_url:
            return (cur_url, cur_body)
        if cur_body and cur_body[:600] != orig_body[:600]:
            return (cur_url, cur_body)
    return (driver.current_url, _visible_text(driver))


def _classify_confirm_verification(cur_url: str,
                                   cur_body: str) -> tuple[bool, str]:
    url_low = cur_url.lower()
    body_low = cur_body.lower()
    if ("confirm you're human" in body_low
            or "confirm you’re human" in body_low
            or "confirm you are human" in body_low
            or "use your profile" in body_low
            or "/check/" in url_low):
        return (False, "human_checkpoint")
    if "/checkpoint" in url_low or "checkpoint" in url_low:
        return (False, "checkpoint_after_code")
    if "invalid or has expired" in body_low:
        return (False, "code_invalid_or_expired")
    if "confirmation code you entered is invalid" in body_low:
        return (False, "code_rejected")
    if "the code you entered is invalid" in body_low:
        return (False, "code_rejected")
    if "an error occurred during the account confirmation" in body_low:
        return (False, "confirmation_error")
    if "confirmemail" not in url_low:
        return (True, "url_changed")
    if "next=undefined" not in url_low and "next=" in url_low:
        if "sorry, this content isn't available" in body_low:
            return (True, "redirect_broken")
        if "enter the confirmation code" not in body_low:
            return (True, "body_changed")
    if "enter the confirmation code" in body_low:
        return (False, "still_on_form")
    return (False, "unknown")


VERIFY_PHRASES = (
    "confirm your account", "confirm your email", "we sent a code",
    "enter the code", "verify your email", "check your email",
    "6-digit code", "we sent a code to", "enter the 6-digit",
    "enter the confirmation code", "confirmation code",
)

REJECT_PHRASES = (
    "couldn't create an account", "couldn't create your account",
    "couldn’t create an account", "couldn’t create your account",
    "we can't create an account", "we can't create your account",
    "unable to create an account", "unable to create your account",
    "sorry, something went wrong",
    "an error occurred during your registration",
    "an error occurred, please try again",
    "this email is not allowed",
)


def _dismiss_modal(driver) -> str:
    _inject_js(driver)
    r = _js(driver, "return window.__fb.dismissErrorModal()")
    return str(r or "none")


def _fill_code_sendkeys(driver, code: str) -> str:
    _inject_js(driver)
    r = _js(driver, "return window.__fb.focusCodeInput()")
    log.info(f"focusCodeInput: {r}")
    if not str(r).startswith("ok"):
        return f"prep_failed:{r}"
    try:
        actions = ActionChains(driver)
        actions.send_keys(code)
        actions.perform()
        return "ok_sendkeys"
    except Exception as exc:
        return f"sendkeys_error:{exc}"


def _fill_code_robust(driver, code: str) -> str:
    dm = _dismiss_modal(driver)
    if dm and dm != "no_modal":
        log.info(f"dismiss modal: {dm}")
        time.sleep(0.8)
    _inject_js(driver)
    r1 = _js(driver, "return window.__fb.fillCode(arguments[0])", code)
    log.info(f"fillCode setValue: {r1}")
    if str(r1).startswith("ok"):
        val = _js(driver, "return window.__fb.getCodeValue()") or ""
        log.info(f"field value after setValue: {val!r} "
                 f"(expected {code!r})")
        if str(val) == code:
            return r1
        log.info("value mismatch — trying send_keys")
    r2 = _fill_code_sendkeys(driver, code)
    log.info(f"fillCode send_keys: {r2}")
    if str(r2).startswith("ok"):
        val = _js(driver, "return window.__fb.getCodeValue()") or ""
        log.info(f"field value after send_keys: {val!r}")
        if str(val) == code:
            return r2
    return f"both_failed:{r1},{r2}"


def _handle_confirm_page(driver, email_info: dict[str, str],
                         chat_id: int | None,
                         before_snapshot: set[str],
                         result: dict[str, Any]) -> bool:
    log.info(f"confirm-page detected. email={email_info['address']}")
    tried_codes: set[str] = set()
    last_reason = "no_attempt"

    code = wait_for_code(email_info, chat_id,
                         before=before_snapshot, tried=tried_codes)
    if not code:
        log.warning(f"no FB code obtained for {email_info['address']}")
        return False

    tried_codes.add(code)
    log.info(f"trying code {code} (attempt 1/2)")
    r = _fill_code_robust(driver, code)
    log.info(f"fillCode: {r}")
    if not str(r).startswith("ok"):
        return False
    time.sleep(random.uniform(0.7, 1.2))

    orig_url = driver.current_url
    orig_body = _visible_text(driver)
    _inject_js(driver)
    r2 = _js(driver, "return window.__fb.clickContinue()")
    log.info(f"clickContinue: {r2}")
    if not str(r2).startswith("ok"):
        return False

    cur_url, cur_body = _wait_confirm_outcome(
        driver, orig_url, orig_body, timeout=12.0)
    log.info(f"post-code url={cur_url[:120]}")
    log.info(f"post-code body[:400]={cur_body[:400]!r}")

    if _is_human_checkpoint(driver):
        log.info("human checkpoint page detected after code")
        result["status"] = "failed"
        result["reason"] = "human_checkpoint"
        result["url"] = cur_url
        result["email_verified"] = False
        return True

    if "checkpoint" in cur_url.lower():
        result["status"] = "failed"
        result["reason"] = "checkpoint_after_code"
        result["url"] = cur_url
        result["email_verified"] = False
        return True

    if _is_captcha(driver):
        result["status"] = "failed"
        result["reason"] = "captcha_after_code"
        result["url"] = cur_url
        result["email_verified"] = False
        return True

    verified, vreason = _classify_confirm_verification(cur_url, cur_body)
    log.info(f"verify check: {vreason} -> verified={verified}")
    last_reason = vreason

    if verified:
        c_user = _wait_for_c_user(driver, timeout=6.0)
        if c_user:
            result["c_user"] = c_user
        result["status"] = "created"
        result["url"] = cur_url
        result["email_verified"] = True
        return True

    dm = _dismiss_modal(driver)
    log.info(f"post-reject modal: {dm}")
    time.sleep(1.0)

    _inject_js(driver)
    dg = _js(driver, "return window.__fb.clickDidntGetCode()")
    log.info(f"clickDidntGetCode: {dg}")
    if str(dg).startswith("ok"):
        time.sleep(8.0)
        if _has_action_needed_email(email_info, before_snapshot):
            log.info("FB sent 'Action needed' — checkpoint required")
            c_user = _wait_for_c_user(driver, timeout=3.0)
            if c_user:
                result["c_user"] = c_user
            result["status"] = "failed"
            result["reason"] = "human_checkpoint"
            result["url"] = driver.current_url
            result["email_verified"] = False
            return True
        fresh = None
        for _ in range(3):
            fresh = fetch_new_code(email_info, before_snapshot,
                                   tried_codes, timeout=8.0)
            if fresh:
                break
            time.sleep(3.0)
    else:
        fresh = None
        for _ in range(2):
            time.sleep(2.0)
            fresh = fetch_new_code(email_info, before_snapshot,
                                   tried_codes, timeout=5.0)
            if fresh:
                break

    if _is_human_checkpoint(driver):
        log.info("human checkpoint page after 'didn't get code'")
        c_user = _wait_for_c_user(driver, timeout=3.0)
        if c_user:
            result["c_user"] = c_user
        result["status"] = "failed"
        result["reason"] = "human_checkpoint"
        result["url"] = driver.current_url
        result["email_verified"] = False
        return True

    if fresh and fresh not in tried_codes:
        tried_codes.add(fresh)
        log.info(f"trying fresh FB code {fresh} (attempt 2/2)")
        r = _fill_code_robust(driver, fresh)
        log.info(f"fillCode(2): {r}")
        if str(r).startswith("ok"):
            time.sleep(random.uniform(0.7, 1.2))
            orig_url = driver.current_url
            orig_body = _visible_text(driver)
            _inject_js(driver)
            r2 = _js(driver, "return window.__fb.clickContinue()")
            log.info(f"clickContinue(2): {r2}")
            if str(r2).startswith("ok"):
                cur_url, cur_body = _wait_confirm_outcome(
                    driver, orig_url, orig_body, timeout=12.0)
                log.info(f"post-code(2) url={cur_url[:120]}")
                log.info(f"post-code(2) body[:400]={cur_body[:400]!r}")
                if _is_human_checkpoint(driver):
                    c_user = _wait_for_c_user(driver, timeout=3.0)
                    if c_user:
                        result["c_user"] = c_user
                    result["status"] = "failed"
                    result["reason"] = "human_checkpoint"
                    result["url"] = cur_url
                    result["email_verified"] = False
                    return True
                if "checkpoint" in cur_url.lower():
                    result["status"] = "failed"
                    result["reason"] = "checkpoint_after_code"
                    result["url"] = cur_url
                    result["email_verified"] = False
                    return True
                if _is_captcha(driver):
                    result["status"] = "failed"
                    result["reason"] = "captcha_after_code"
                    result["url"] = cur_url
                    result["email_verified"] = False
                    return True
                verified2, vreason2 = _classify_confirm_verification(
                    cur_url, cur_body)
                log.info(f"verify check(2): {vreason2} -> "
                         f"verified={verified2}")
                last_reason = vreason2
                if verified2:
                    c_user = _wait_for_c_user(driver, timeout=6.0)
                    if c_user:
                        result["c_user"] = c_user
                    result["status"] = "created"
                    result["url"] = cur_url
                    result["email_verified"] = True
                    return True
    else:
        log.info("no fresh FB code for retry; failing fast so exit rotates")

    c_user = _wait_for_c_user(driver, timeout=3.0)
    if c_user:
        result["c_user"] = c_user
        result["status"] = "created"
        result["email_verified"] = False
        result["url"] = driver.current_url
        log.info(f"account exists but unverified "
                 f"(reason={last_reason}, c_user={c_user})")
    else:
        result["status"] = "failed"
        result["reason"] = f"code_rejected_{last_reason}"
        result["url"] = driver.current_url
        result["email_verified"] = False
    return True


def create_account(config: Config,
                   chat_id: int | None = None) -> dict[str, Any]:
    email_info = create_email()
    if not email_info:
        return {"status": "failed", "reason": "no_email"}
    identity = gen_identity()
    result: dict[str, Any] = {
        "email": email_info["address"],
        "email_password": email_info["password"],
        "email_provider": email_info.get("provider", "?"),
        "fb_password": identity["password"],
    }
    driver = None
    try:
        log.info(f"create: start {email_info['address']}")
        driver = build_firefox(config)
        log.info("create: firefox built")
        driver.get("https://www.facebook.com/reg/")
        log.info(f"create: navigated url={driver.current_url[:80]}")
        _inject_js(driver)
        _js(driver, "return window.__fb.dismissPopups()")
        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_on_load"
            return result
        ready, why = _wait_form_ready(driver, timeout=25.0)
        log.info(f"create: form_ready={ready} ({why})")
        if not ready:
            result["status"] = "failed"
            result["reason"] = "form_not_loaded"
            return result
        time.sleep(1.0)
        before_snapshot = snapshot_inbox(email_info)
        ok, why = _fill_form(driver, identity, email_info["address"])
        log.info(f"create: form_filled={ok} ({why})")
        if not ok:
            result["status"] = "failed"
            result["reason"] = f"fill_failed:{why}"
            return result
        orig_url = driver.current_url
        orig_body = _visible_text(driver)
        clicked = _js(driver, "return window.__fb.submitForm()")
        log.info(f"create: submit={clicked}")
        if not str(clicked).startswith("ok"):
            result["status"] = "failed"
            result["reason"] = "no_submit_button"
            return result
        _wait_outcome(driver, orig_url, orig_body, timeout=20.0)
        _wait_page_loaded(driver, timeout=10.0)
        time.sleep(2.0)
        cur_url = driver.current_url
        body_low = _visible_text(driver)
        log.info(f"create: post-submit url={cur_url[:120]}")
        log.info(f"create: post-submit body[:400]={body_low[:400]!r}")
        if _is_human_checkpoint(driver):
            c_user = _wait_for_c_user(driver, timeout=4.0)
            if c_user:
                result["c_user"] = c_user
            result["status"] = "failed"
            result["reason"] = "human_checkpoint"
            result["url"] = cur_url
            result["email_verified"] = False
            return result
        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_after_submit"
            result["url"] = cur_url
            return result
        if "checkpoint" in cur_url.lower():
            result["status"] = "failed"
            result["reason"] = "checkpoint"
            result["url"] = cur_url
            return result
        if any(p in body_low for p in VERIFY_PHRASES):
            if _handle_confirm_page(driver, email_info, chat_id,
                                    before_snapshot, result):
                return result
            result["status"] = "pending"
            result["reason"] = "email_verification_required"
            result["url"] = cur_url
            return result
        c_user = _wait_for_c_user(driver, timeout=6.0)
        if c_user:
            result["c_user"] = c_user
            result["status"] = "created"
            result["url"] = cur_url
            return result
        if any(p in body_low for p in REJECT_PHRASES):
            log.info(f"create: rejection body[:400]={body_low[:400]!r}")
            result["status"] = "failed"
            result["reason"] = "fb_rejected"
            result["url"] = cur_url
            return result
        result["status"] = "pending"
        result["reason"] = "unknown_state"
        result["url"] = cur_url
        return result
    except WebDriverException as exc:
        result["status"] = "failed"
        result["reason"] = f"webdriver: {str(exc)[:80]}"
        return result
    except Exception as exc:
        result["status"] = "failed"
        result["reason"] = (f"exception: {type(exc).__name__}: "
                            f"{str(exc)[:80]}")
        return result
    finally:
        log.info(f"create: done {email_info['address']} "
                 f"status={result.get('status')} "
                 f"reason={result.get('reason', '')} "
                 f"c_user={result.get('c_user', '')} "
                 f"email_verified={result.get('email_verified')}")
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


# ==========================================================================
# Bot
# ==========================================================================

@dataclass
class Job:
    chat_id: int
    total: int
    completed: int = 0
    succeeded: int = 0
    pending: int = 0
    failed: int = 0
    results: list[dict] = field(default_factory=list)
    cancelled: bool = False
    status_message: Message | None = None
    last_edit: float = 0.0
    rotations: int = 0


_active_job: Job | None = None


def _summary(job: Job) -> str:
    rot = f" / 🔄 {job.rotations}" if job.rotations else ""
    return (f"🚀 <b>creating accounts</b>\n\n"
            f"progress: <b>{job.completed}</b> / <b>{job.total}</b>\n"
            f"✅ created: <b>{job.succeeded}</b>\n"
            f"⏳ pending: <b>{job.pending}</b>\n"
            f"❌ failed: <b>{job.failed}</b>{rot}")


async def _edit(job: Job, force: bool = False) -> None:
    if job.status_message is None:
        return
    now = time.monotonic()
    if not force and now - job.last_edit < 2.5:
        return
    try:
        await job.status_message.edit_text(_summary(job),
                                           parse_mode=ParseMode.HTML)
        job.last_edit = now
    except Exception:
        pass


def _fmt(r: dict) -> str:
    st = r.get("status", "?")
    email = esc(r.get("email", "?"))
    pw = str(r.get("fb_password", "?"))[:10]
    epw = str(r.get("email_password", "") or "")
    prov = esc(r.get("email_provider", "?"))
    cu = str(r.get("c_user", "") or "")
    ev = r.get("email_verified")
    reason = str(r.get("reason", "") or "")
    if st == "created":
        line = f"  ✅ <code>{email}</code> / pw <code>{esc(pw)}...</code>"
        if ev is True:
            line += " ✓ verified"
        elif ev is False:
            tag = " ⚠️ unverified"
            if "human" in reason or "checkpoint" in reason:
                tag += " ⛔ checkpoint"
            line += tag
        if cu:
            line += f" / c_user <code>{esc(cu)}</code>"
    elif st == "pending":
        line = (f"  ⏳ <code>{email}</code> / pw "
                f"<code>{esc(pw)}...</code> ({esc(reason)})")
        if cu:
            line += f" / c_user <code>{esc(cu)}</code>"
    else:
        reason_disp = esc(reason or "unknown")
        if "human" in reason or "checkpoint" in reason:
            reason_disp += " ⛔"
        return f"  ❌ {reason_disp}"
    if epw:
        line += f"\n     inbox pw <code>{esc(epw[:10])}...</code> ({prov})"
    else:
        line += f"\n     inbox: <code>{prov}</code> (email only)"
    return line


async def _final(job: Job) -> None:
    if job.status_message is None:
        return
    lines = ["✅ <b>job complete</b>", "", f"total: {job.total}",
             f"✅ created: <b>{job.succeeded}</b>",
             f"⏳ pending: <b>{job.pending}</b>",
             f"❌ failed: <b>{job.failed}</b>"]
    if job.rotations:
        lines.append(f"🔄 rotations: <b>{job.rotations}</b>")
    if job.results:
        lines += ["", "<b>samples (first 5):</b>"]
        for r in job.results[:5]:
            lines.append(_fmt(r))
    try:
        await job.status_message.edit_text("\n".join(lines),
                                           parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def _notify(chat_id: int | None, text: str) -> None:
    if chat_id is None or _ACTIVE_BOT is None:
        return
    try:
        await _ACTIVE_BOT.send_message(chat_id, text,
                                       parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def _run_job(job: Job, n: int, config: Config) -> None:
    loop = asyncio.get_running_loop()
    ip_start = await asyncio.to_thread(_get_current_exit_ip)
    mode_str = config.proxy_mode
    log.info(f"[BATCH] starting {n}, mode={mode_str}, IP={ip_start}")
    await _notify(
        job.chat_id,
        f"🌐 batch mode: <code>{esc(mode_str)}</code>\n"
        f"exit IP: <code>{esc(ip_start)}</code>"
    )
    consecutive_bad = 0
    with ThreadPoolExecutor(max_workers=min(n, DEFAULT_PARALLEL)) as pool:
        futures = [loop.run_in_executor(pool, create_account, config,
                                        job.chat_id)
                   for _ in range(n)]
        for coro in asyncio.as_completed(futures):
            if job.cancelled:
                for f in futures:
                    f.cancel()
                break
            try:
                result = await coro
            except asyncio.CancelledError:
                break
            except Exception as exc:
                result = {"status": "failed",
                          "reason": f"exception: {type(exc).__name__}"}
            job.completed += 1
            job.results.append(result)
            st = result.get("status")
            ev = result.get("email_verified")
            reason = str(result.get("reason", "") or "")
            if st == "created":
                job.succeeded += 1
            elif st == "pending":
                job.pending += 1
            else:
                job.failed += 1

            bad_for_rotation = (
                st != "created"
                or ev is False
                or "human" in reason
                or "checkpoint" in reason
            )
            if bad_for_rotation:
                consecutive_bad += 1
            else:
                consecutive_bad = 0
            await _edit(job)
            if consecutive_bad >= config.auto_rotate_after:
                log.info(f"[ROTATE] {consecutive_bad} bad — rotating exit")
                ok, msg, new_ip = await asyncio.to_thread(
                    _rotate_current_exit, config,
                )
                log.info(f"[ROTATE] {msg} (new_ip={new_ip})")
                if ok:
                    job.rotations += 1
                    await _notify(
                        job.chat_id,
                        f"🔄 rotation #{job.rotations}: {esc(msg)}"
                    )
                    log.info(f"[ROTATE] pausing "
                             f"{POST_ROTATION_PAUSE_SEC}s")
                    await asyncio.sleep(POST_ROTATION_PAUSE_SEC)
                else:
                    log.warning(f"[ROTATE] failed: {msg}")
                    await _notify(
                        job.chat_id,
                        f"⚠️ rotation failed: {esc(msg)}\n"
                        f"Pausing 45s..."
                    )
                    await asyncio.sleep(45.0)
                consecutive_bad = 0
                await _edit(job)
    await _final(job)


# ==========================================================================
# Bot handlers
# ==========================================================================

router = Router()


class OperatorMW(BaseMiddleware):
    def __init__(self, oid: str | None):
        self.oid = oid

    async def __call__(self, handler, event, data):
        if self.oid is None:
            return await handler(event, data)
        u = getattr(event, "from_user", None)
        if u is None or str(u.id) != self.oid:
            return
        return await handler(event, data)


HELP = (
    "<b>FB Creator Bot</b>\n"
    "\n"
    "<b>Commands:</b>\n"
    "<code>/create N</code> — create 1..10 accounts\n"
    "<code>/status</code> — current job\n"
    "<code>/stop</code> — cancel\n"
    "<code>/config</code> — show config\n"
    "<code>/help</code> — this message\n"
    "\n"
    "<b>Exit rotation:</b>\n"
    "<code>/rotate</code> — force new exit (Tor circuit or next proxy)\n"
    "<code>/setrotate N</code> — auto-rotate after N bad (default 1)\n"
    "\n"
    "<b>Tor:</b>\n"
    "<code>/testtor</code> — tor + exit IP + control port\n"
    "<code>/settor N</code> — tor SOCKS port\n"
    "<code>/setcontrolport N</code> — tor ControlPort\n"
    "\n"
    "<b>Proxies:</b>\n"
    "• send a .txt file as Document → auto-loaded\n"
    "• <code>/pool</code> — show pool state\n"
    "• <code>/testproxy 3</code> — verify first 3 (auto-detects scheme)\n"
    "• <code>/setproxymode tor|socks5|http</code>\n"
    "• <code>/clearproxies</code> — empty pool\n"
    "• <code>/proxyfile PATH</code> — load from local disk\n"
    "\n"
    "<b>Other:</b>\n"
    "<code>/setfirefox PATH</code> — firefox binary\n"
    "<code>/setheadless on|off|auto</code>\n"
    "<code>/code EMAIL CODE</code> — set verification code manually"
)


@router.message(CommandStart())
async def cmd_start(m: Message):
    await m.answer(HELP, parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP, parse_mode=ParseMode.HTML)


@router.message(Command("config"))
async def cmd_config(m: Message):
    await m.answer(
        f"⚙️ <b>config</b>\n\n"
        f"• proxy mode: <code>{_config.proxy_mode}</code>\n"
        f"• proxy pool: <code>{_proxy_pool.size()}</code> "
        f"(<code>{_proxy_pool.usable()}</code> usable)\n"
        f"• tor SOCKS port: <code>{_config.tor_port}</code>\n"
        f"• tor ControlPort: <code>{_config.tor_control_port}</code>\n"
        f"• firefox: <code>{esc(_config.firefox_binary or 'auto')}</code>\n"
        f"• headless: <code>{_config.headless}</code>\n"
        f"• rotate after N bad: <code>{_config.auto_rotate_after}</code>",
        parse_mode=ParseMode.HTML)


@router.message(Command("settor"))
async def cmd_settor(m: Message):
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("usage: <code>/settor PORT</code>",
                       parse_mode=ParseMode.HTML)
        return
    try:
        p = int(parts[1])
        assert 1 <= p <= 65535
    except Exception:
        await m.answer("invalid port")
        return
    _config.tor_port = p
    await m.answer(f"tor SOCKS port → <code>{p}</code>",
                   parse_mode=ParseMode.HTML)


@router.message(Command("setcontrolport"))
async def cmd_setcontrolport(m: Message):
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("usage: <code>/setcontrolport PORT</code>",
                       parse_mode=ParseMode.HTML)
        return
    try:
        p = int(parts[1])
        assert 1 <= p <= 65535
    except Exception:
        await m.answer("invalid port")
        return
    _config.tor_control_port = p
    await m.answer(f"tor ControlPort → <code>{p}</code>",
                   parse_mode=ParseMode.HTML)


@router.message(Command("setrotate"))
async def cmd_setrotate(m: Message):
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer("usage: <code>/setrotate N</code> (1..10)",
                       parse_mode=ParseMode.HTML)
        return
    try:
        n = int(parts[1])
        assert 1 <= n <= 10
    except Exception:
        await m.answer("N must be 1..10")
        return
    _config.auto_rotate_after = n
    await m.answer(f"rotate after <code>{n}</code> bad outcomes",
                   parse_mode=ParseMode.HTML)


@router.message(Command("setfirefox"))
async def cmd_setfirefox(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        _config.firefox_binary = None
        await m.answer("firefox → auto", parse_mode=ParseMode.HTML)
        return
    p = parts[1].strip()
    if not os.path.isfile(p):
        await m.answer(f"not a file: <code>{esc(p)}</code>",
                       parse_mode=ParseMode.HTML)
        return
    _config.firefox_binary = p
    await m.answer(f"firefox → <code>{esc(p)}</code>",
                   parse_mode=ParseMode.HTML)


@router.message(Command("setheadless"))
async def cmd_setheadless(m: Message):
    parts = (m.text or "").split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off", "auto"):
        await m.answer("usage: <code>/setheadless on|off|auto</code>",
                       parse_mode=ParseMode.HTML)
        return
    mode = parts[1].lower()
    if mode == "auto":
        _config.detect_headless()
    else:
        _config.headless = (mode == "on")
    await m.answer(f"headless → <code>{_config.headless}</code>",
                   parse_mode=ParseMode.HTML)


@router.message(Command("testtor"))
async def cmd_testtor(m: Message):
    await m.answer("🔍 testing tor...")
    await m.answer(await asyncio.to_thread(_tor_test, _config.tor_port),
                   parse_mode=ParseMode.HTML)


@router.message(Command("rotate"))
async def cmd_rotate(m: Message):
    if _active_job is not None:
        await m.answer("⏳ job running. <code>/stop</code> first.",
                       parse_mode=ParseMode.HTML)
        return
    await m.answer(f"🔄 rotating exit (mode={_config.proxy_mode})...")
    ok, msg, new_ip = await asyncio.to_thread(
        _rotate_current_exit, _config,
    )
    if ok:
        await m.answer(
            f"✅ {esc(msg)}\nnew IP: <code>{esc(new_ip)}</code>",
            parse_mode=ParseMode.HTML)
    else:
        await m.answer(f"❌ rotation failed: {esc(msg)}",
                       parse_mode=ParseMode.HTML)


@router.message(Command("rotatetor"))
async def cmd_rotatetor(m: Message):
    await cmd_rotate(m)


@router.message(Command("proxyfile"))
async def cmd_proxyfile(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await m.answer(
            f"usage: <code>/proxyfile C:\\path\\to\\proxies.txt</code>\n"
            f"current: <code>{esc(_config.proxy_file or 'not set')}</code>\n"
            f"mode: <code>{_config.proxy_mode}</code>\n"
            f"loaded: <b>{_proxy_pool.size()}</b> "
            f"({_proxy_pool.usable()} usable)",
            parse_mode=ParseMode.HTML)
        return
    path = Path(parts[1].strip())
    if not path.is_file():
        await m.answer(f"not a file: <code>{esc(path)}</code>",
                       parse_mode=ParseMode.HTML)
        return
    proxies = load_proxies_from_file(path)
    if not proxies:
        await m.answer("no proxies parsed from that file",
                       parse_mode=ParseMode.HTML)
        return
    was_empty = _proxy_pool.size() == 0
    _proxy_pool.load(proxies)
    _config.proxy_file = str(path)
    auto_msg = ""
    if was_empty:
        _config.proxy_mode = proxies[0].scheme
        auto_msg = (f"\n🔄 auto-switched mode to "
                    f"<code>{_config.proxy_mode}</code>")
    socks5_n = sum(1 for p in proxies if p.scheme == "socks5")
    http_n = sum(1 for p in proxies if p.scheme == "http")
    auth_n = sum(1 for p in proxies if p.has_auth)
    await m.answer(
        f"✅ loaded <b>{len(proxies)}</b> proxies\n"
        f"• socks5: <code>{socks5_n}</code>, "
        f"http: <code>{http_n}</code>\n"
        f"• with auth: <code>{auth_n}</code>{auto_msg}",
        parse_mode=ParseMode.HTML)


@router.message(Command("setproxymode"))
async def cmd_setproxymode(m: Message):
    parts = (m.text or "").split()
    if len(parts) < 2 or parts[1].lower() not in ("tor", "socks5", "http"):
        await m.answer(
            "usage: <code>/setproxymode tor|socks5|http</code>\n"
            f"current: <code>{_config.proxy_mode}</code>",
            parse_mode=ParseMode.HTML)
        return
    _config.proxy_mode = parts[1].lower()
    extra = ""
    if _config.proxy_mode != "tor" and _proxy_pool.size() == 0:
        extra = ("\n⚠️ pool is empty — send proxies.txt as Document "
                 "or use <code>/proxyfile</code>")
    await m.answer(f"proxy mode → <code>{_config.proxy_mode}</code>{extra}",
                   parse_mode=ParseMode.HTML)


@router.message(Command("pool"))
async def cmd_pool(m: Message):
    n = _proxy_pool.size()
    if n == 0:
        await m.answer("pool empty — send proxies.txt as Document",
                       parse_mode=ParseMode.HTML)
        return
    cur = _proxy_pool.current()
    cur_str = esc(cur.short()) if cur else "<i>none yet</i>"
    await m.answer(
        f"📦 <b>proxy pool</b>\n\n"
        f"• total: <code>{n}</code>\n"
        f"• usable: <code>{_proxy_pool.usable()}</code>\n"
        f"• burned: <code>{n - _proxy_pool.usable()}</code>\n"
        f"• mode: <code>{_config.proxy_mode}</code>\n"
        f"• current: <code>{cur_str}</code>\n"
        f"• source: <code>{esc(_config.proxy_file or 'n/a')}</code>",
        parse_mode=ParseMode.HTML)


@router.message(Command("clearproxies"))
async def cmd_clearproxies(m: Message):
    if _proxy_pool.size() == 0:
        await m.answer("pool already empty")
        return
    n = _proxy_pool.size()
    _proxy_pool.load([])
    _config.proxy_file = None
    if _config.proxy_mode != "tor":
        _config.proxy_mode = "tor"
    await m.answer(f"🗑 cleared <b>{n}</b> proxies, mode → tor",
                   parse_mode=ParseMode.HTML)


@router.message(Command("testproxy"))
async def cmd_testproxy(m: Message):
    if _proxy_pool.size() == 0:
        await m.answer("no proxies loaded — send proxies.txt as Document",
                       parse_mode=ParseMode.HTML)
        return
    parts = (m.text or "").split()
    limit = 5
    if len(parts) > 1:
        try:
            limit = max(1, min(20, int(parts[1])))
        except ValueError:
            pass
    await m.answer(f"🔍 testing first {limit} proxies "
                   f"(auto-detecting scheme)...")
    proxies = _proxy_pool.first_n(limit)
    lines = []
    for p in proxies:
        ok, info = await asyncio.to_thread(_test_proxy, p)
        if ok:
            lines.append(f"✅ {esc(p.short())} → {esc(info[:70])}")
        else:
            lines.append(f"❌ {esc(p.short())} → {esc(info[:70])}")
    await m.answer("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("status"))
async def cmd_status(m: Message):
    if _active_job is None:
        await m.answer("no active job")
        return
    await m.answer(_summary(_active_job), parse_mode=ParseMode.HTML)


@router.message(Command("stop"))
async def cmd_stop(m: Message):
    if _active_job is None:
        await m.answer("no active job")
        return
    _active_job.cancelled = True
    with _pending_lock:
        for slot in _pending_codes.values():
            slot["event"].set()
    await m.answer("🛑 stopping...")


@router.message(Command("create"))
async def cmd_create(m: Message):
    global _active_job, _ACTIVE_CHAT_ID
    if _active_job is not None:
        await m.answer("⏳ job running. <code>/stop</code> first.",
                       parse_mode=ParseMode.HTML)
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer(
            f"usage: <code>/create N</code> "
            f"(1..{MAX_ACCOUNTS_PER_COMMAND})",
            parse_mode=ParseMode.HTML)
        return
    try:
        n = int(parts[1])
    except ValueError:
        await m.answer("N must be an integer")
        return
    if not 1 <= n <= MAX_ACCOUNTS_PER_COMMAND:
        await m.answer(f"N must be 1..{MAX_ACCOUNTS_PER_COMMAND}")
        return
    err = await asyncio.to_thread(_preflight_check, _config)
    if err:
        await m.answer(err, parse_mode=ParseMode.HTML)
        return
    st = await m.answer(
        f"🚀 creating <b>{n}</b> account(s)...\n"
        f"mode: <code>{esc(_config.proxy_mode)}</code>",
        parse_mode=ParseMode.HTML)
    _ACTIVE_CHAT_ID = m.chat.id
    job = Job(chat_id=m.chat.id, total=n, status_message=st)
    _active_job = job
    try:
        await _run_job(job, n, _config)
    except Exception as exc:
        log.exception("job failed")
        try:
            await st.edit_text(f"❌ {esc(exc)}")
        except Exception:
            pass
    finally:
        _active_job = None


@router.message(Command("code"))
async def cmd_code(m: Message):
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await m.answer("usage: <code>/code EMAIL CODE</code>",
                       parse_mode=ParseMode.HTML)
        return
    email, code = parts[1].strip(), parts[2].strip()
    with _pending_lock:
        slot = _pending_codes.get(email)
    if not slot:
        await m.answer(f"no pending request for <code>{esc(email)}</code>",
                       parse_mode=ParseMode.HTML)
        return
    slot["code"] = code
    slot["event"].set()
    await m.answer(f"✅ code set for <code>{esc(email)}</code>",
                   parse_mode=ParseMode.HTML)


@router.message(F.document)
async def on_document(m: Message):
    doc = m.document
    if doc is None:
        return
    fname = doc.file_name or "proxies.txt"
    status = await m.answer(
        f"📥 downloading <code>{esc(fname)}</code>...",
        parse_mode=ParseMode.HTML,
    )
    tmp = (Path(tempfile.gettempdir())
           / f"proxies_{m.chat.id}_{int(time.time())}.txt")
    try:
        try:
            await m.bot.download(doc.file_id, destination=tmp)
        except Exception as exc:
            await status.edit_text(f"❌ download failed: {esc(exc)}")
            return
        try:
            text = tmp.read_text(encoding="utf-8", errors="ignore")
        except Exception as exc:
            await status.edit_text(f"❌ read failed: {esc(exc)}")
            return

        proxies: list[Proxy] = []
        bad_lines = 0
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            p = _parse_proxy_line(stripped)
            if p:
                proxies.append(p)
            else:
                bad_lines += 1

        if not proxies:
            await status.edit_text(
                f"❌ no proxies parsed from <code>{esc(fname)}</code>\n\n"
                f"Supported formats:\n"
                f"<code>host:port</code>  (HTTP)\n"
                f"<code>host:port:user:pass</code>  (HTTP)\n"
                f"<code>socks5://user:pass@host:port</code>\n"
                f"<code>http://user:pass@host:port</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        was_empty = _proxy_pool.size() == 0
        _proxy_pool.load(proxies)
        _config.proxy_file = f"telegram:{fname}"
        auto_msg = ""
        if was_empty:
            _config.proxy_mode = proxies[0].scheme
            auto_msg = (f"\n🔄 auto-switched mode to "
                        f"<code>{_config.proxy_mode}</code>")

        socks5_n = sum(1 for p in proxies if p.scheme == "socks5")
        http_n = sum(1 for p in proxies if p.scheme == "http")
        auth_n = sum(1 for p in proxies if p.has_auth)
        samples = "\n".join(
            f"  <code>{esc(p.short())}</code>" for p in proxies[:3]
        )
        more = (f"\n  ... and {len(proxies) - 3} more"
                if len(proxies) > 3 else "")

        lines = [
            f"✅ <b>loaded {len(proxies)} proxies</b>",
            "",
            f"• socks5: <code>{socks5_n}</code>   "
            f"http: <code>{http_n}</code>",
            f"• with auth: <code>{auth_n}</code>",
        ]
        if bad_lines:
            lines.append(f"• skipped: <code>{bad_lines}</code> line(s)")
        lines += ["", "<b>samples:</b>", samples + more]
        if auto_msg:
            lines.append(auto_msg)
        lines += [
            "",
            "👉 <code>/testproxy 3</code> — verify (auto-detects scheme)",
            "👉 <code>/create 3</code> — start",
        ]
        await status.edit_text("\n".join(lines),
                               parse_mode=ParseMode.HTML)
        log.info(f"proxy file loaded via telegram: "
                 f"{fname} → {len(proxies)} proxies")
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


@router.message(F.text)
async def on_text(m: Message):
    t = (m.text or "").strip()
    if not t or t.startswith("/"):
        return
    if re.fullmatch(r"[A-Za-z0-9]{4,8}", t) and _pending_codes:
        with _pending_lock:
            email = list(_pending_codes.keys())[-1]
            slot = _pending_codes[email]
            slot["code"] = t
            slot["event"].set()
        await m.answer(
            f"✅ code <code>{esc(t)}</code> received for "
            f"<code>{esc(email)}</code>, continuing...",
            parse_mode=ParseMode.HTML)
        return
    await m.answer("use <code>/create N</code> or <code>/help</code>.",
                   parse_mode=ParseMode.HTML)


async def main() -> int:
    global _MAIN_LOOP, _ACTIVE_BOT
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token and len(sys.argv) > 1:
        token = sys.argv[1]
    if not token:
        print("TELEGRAM_BOT_TOKEN required", file=sys.stderr)
        return 2
    _MAIN_LOOP = asyncio.get_running_loop()
    bot = Bot(token=token)
    _ACTIVE_BOT = bot
    dp = Dispatcher()
    dp.message.outer_middleware(
        OperatorMW(os.environ.get("OPERATOR_CHAT_ID")))
    dp.include_router(router)
    log.info("fb_creator_bot starting | mode=%s | tor=%s | control=%s | "
             "headless=%s",
             _config.proxy_mode, _config.tor_port,
             _config.tor_control_port, _config.headless)
    await dp.start_polling(bot)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
