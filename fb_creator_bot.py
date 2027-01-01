#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot that creates Facebook accounts.

Prerequisites:
    * Python 3.10+
    * Tor running on SOCKS5 127.0.0.1:9050 (system tor) OR
      127.0.0.1:9150 (Tor Browser's embedded tor)
    * Firefox installed (Selenium Manager auto-fetches geckodriver)
    * curl available for /testtor

Install:
    pip install -r requirements.txt

Run (PowerShell):
    $env:TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    $env:OPERATOR_CHAT_ID="123456789"
    $env:HEADLESS="no"
    $env:TOR_PORT="9150"
    python fb_creator_bot.py

Run (bash/zsh):
    export TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    export OPERATOR_CHAT_ID="123456789"
    export HEADLESS="no"
    export TOR_PORT="9150"
    python3 fb_creator_bot.py

Commands:
    /start           — help
    /create N        — create N accounts (1..10) in parallel
    /status          — current job progress
    /stop            — cancel current job
    /config          — show current config
    /settor N        — change tor SOCKS5 port (default 9050)
    /setfirefox PATH — set Firefox binary (default: system firefox)
    /setheadless on|off|auto
    /testtor         — verify tor connection + exit IP
    /help            — full help

Email providers tried in order:
    mail.tm → mail.gw → neverla → guerrilla
"""
import asyncio
import html
import json
import logging
import os
import random
import socket
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("fb_creator_bot")


# ==========================================================================
# Config
# ==========================================================================

DEFAULT_TOR_PORT = 9050
MAX_ACCOUNTS_PER_COMMAND = 10
DEFAULT_PARALLEL = 3
MAILTM_TIMEOUT = 15


@dataclass
class Config:
    tor_port: int = DEFAULT_TOR_PORT
    firefox_binary: str | None = None
    headless: bool = True

    def detect_headless(self) -> None:
        env = os.environ.get("HEADLESS", "auto").lower()
        if env in ("yes", "true", "1"):
            self.headless = True
        elif env in ("no", "false", "0"):
            self.headless = False
        else:
            has_display = bool(os.environ.get("DISPLAY")
                               or os.environ.get("WAYLAND_DISPLAY"))
            self.headless = not has_display


_config = Config(
    tor_port=int(os.environ.get("TOR_PORT", str(DEFAULT_TOR_PORT))),
    firefox_binary=os.environ.get("FIREFOX_BINARY"),
)
_config.detect_headless()


def esc(value: Any) -> str:
    """HTML-escape any dynamic value before embedding in a message."""
    return html.escape(str(value))


# ==========================================================================
# Identity generators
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
    if gender == "male":
        first = random.choice(ALGERIAN_MALE_NAMES)
    else:
        first = random.choice(ALGERIAN_FEMALE_NAMES)
    last = random.choice(ALGERIAN_LAST_NAMES)

    prefix = random.choice(["5", "6", "7"])
    phone = "+213" + prefix + "".join(random.choices(string.digits, k=8))

    return {
        "first_name": first,
        "last_name": last,
        "gender": gender,
        "phone": phone,
        "password": _gen_password(),
        "birth_day": random.randint(1, 28),
        "birth_month": random.randint(1, 12),
        "birth_year": random.randint(1980, 2000),
    }


# ==========================================================================
# Temp email: mail.tm → mail.gw → neverla → guerrilla
# ==========================================================================

MAILTM_BASES = ("https://api.mail.tm", "https://api.mail.gw")


def _http_json(url: str, *, method: str = "GET",
               data: dict | None = None,
               headers: dict | None = None,
               timeout: float = MAILTM_TIMEOUT) -> Any:
    h = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/122.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        h.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _pick_mail_domain(domains: Any) -> str | None:
    """Extract one domain from hydra:member / public / domains / plain list."""
    if isinstance(domains, dict):
        items = (domains.get("hydra:member")
                 or domains.get("public")
                 or domains.get("domains")
                 or domains.get("data")
                 or [])
    elif isinstance(domains, list):
        items = domains
    else:
        items = []
    if not items:
        return None
    first = items[0]
    if isinstance(first, dict):
        return first.get("domain") or first.get("name")
    return str(first) or None


def _mailtm_create_on(base: str) -> dict[str, str] | None:
    try:
        domains = _http_json(
            f"{base}/domains",
            headers={"Referer": "https://mail.tm/"},
        )
        domain = _pick_mail_domain(domains)
        if not domain:
            log.warning(f"{base}: no active domains")
            return None

        username = "".join(random.choices(
            string.ascii_lowercase + string.digits, k=10))
        address = f"{username}@{domain}"
        password = _gen_password()

        _http_json(
            f"{base}/accounts",
            method="POST",
            data={"address": address, "password": password},
            headers={"Referer": "https://mail.tm/"},
        )
        tok = _http_json(
            f"{base}/token",
            method="POST",
            data={"address": address, "password": password},
            headers={"Referer": "https://mail.tm/"},
        )
        token = tok.get("token", "") if isinstance(tok, dict) else ""
        return {
            "address": address,
            "password": password,
            "token": token,
            "provider": base,
        }
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        log.warning(f"{base} HTTP {exc.code}: {body}")
        return None
    except Exception as exc:
        log.warning(f"{base} failed: {type(exc).__name__}: {exc}")
        return None


def _neverla_create() -> dict[str, str] | None:
    """Neverla Mail — keyless REST API, several active domains."""
    try:
        data = _http_json("https://mail.neverla.web.id/v1/domains")
        domain = _pick_mail_domain(data)
        if not domain:
            log.warning("neverla: no active domains")
            return None
        username = "".join(random.choices(
            string.ascii_lowercase + string.digits, k=10))
        address = f"{username}@{domain}"
        return {
            "address": address,
            "password": "",
            "token": "",
            "provider": "neverla",
        }
    except Exception as exc:
        log.warning(f"neverla failed: {type(exc).__name__}: {exc}")
        return None


def _guerrilla_create() -> dict[str, str] | None:
    """Guerrilla Mail — classic public JSON API."""
    try:
        url = ("https://api.guerrillamail.com/ajax.php"
               "?f=get_email_address&lang=en&ip=127.0.0.1"
               "&agent=Mozilla_5.0")
        data = _http_json(url)
        if not isinstance(data, dict) or not data.get("email_addr"):
            log.warning(f"guerrilla: unexpected {str(data)[:120]}")
            return None
        return {
            "address": str(data["email_addr"]),
            "password": "",
            "token": str(data.get("sid_token", "")),
            "provider": "guerrilla",
        }
    except Exception as exc:
        log.warning(f"guerrilla failed: {type(exc).__name__}: {exc}")
        return None


def mailtm_create_account() -> dict[str, str] | None:
    """Try mail.tm → mail.gw → neverla → guerrilla."""
    for base in MAILTM_BASES:
        info = _mailtm_create_on(base)
        if info:
            return info
    info = _neverla_create()
    if info:
        return info
    return _guerrilla_create()


# ==========================================================================
# Selenium registration
# ==========================================================================

def build_firefox(config: Config) -> webdriver.Firefox:
    opts = FirefoxOptions()
    if config.firefox_binary:
        opts.binary_location = config.firefox_binary
    if config.headless:
        opts.add_argument("-headless")

    # Tor SOCKS5 — set via prefs
    opts.set_preference("network.proxy.type", 1)
    opts.set_preference("network.proxy.socks", "127.0.0.1")
    opts.set_preference("network.proxy.socks_port", config.tor_port)
    opts.set_preference("network.proxy.socks_version", 5)
    opts.set_preference("network.proxy.socks_remote_dns", True)

    # Anti-detection
    opts.set_preference("dom.webdriver.enabled", False)
    opts.set_preference("useAutomationExtension", False)
    opts.set_preference("intl.accept_languages", "en-US,en")
    opts.set_preference("privacy.trackingprotection.enabled", False)

    driver = webdriver.Firefox(options=opts)
    driver.set_page_load_timeout(45)
    try:
        driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
    except Exception:
        pass
    return driver


def _is_captcha(driver) -> bool:
    url = driver.current_url.lower()
    if "captcha" in url or "checkpoint" in url:
        return True
    try:
        body = driver.page_source[:4000].lower()
        if "security code" in body or "captcha" in body:
            return True
    except Exception:
        pass
    return False


def _fill_form(driver, identity: dict, email: str) -> None:
    driver.find_element(By.NAME, "firstname").send_keys(identity["first_name"])
    time.sleep(random.uniform(0.3, 0.7))

    driver.find_element(By.NAME, "lastname").send_keys(identity["last_name"])
    time.sleep(random.uniform(0.3, 0.7))

    driver.find_element(By.NAME, "reg_email__").send_keys(email)
    time.sleep(random.uniform(0.3, 0.7))

    try:
        driver.find_element(By.NAME, "reg_email_confirmation__").send_keys(email)
        time.sleep(random.uniform(0.3, 0.7))
    except Exception:
        pass

    driver.find_element(By.NAME, "reg_passwd__").send_keys(identity["password"])
    time.sleep(random.uniform(0.3, 0.7))

    Select(driver.find_element(By.NAME, "birthday_day")).select_by_value(
        str(identity["birth_day"]))
    Select(driver.find_element(By.NAME, "birthday_month")).select_by_value(
        str(identity["birth_month"]))
    Select(driver.find_element(By.NAME, "birthday_year")).select_by_value(
        str(identity["birth_year"]))
    time.sleep(random.uniform(0.3, 0.7))

    gender_val = "1" if identity["gender"] == "male" else "2"
    driver.find_element(
        By.XPATH, f"//input[@name='sex' and @value='{gender_val}']"
    ).click()
    time.sleep(random.uniform(0.3, 0.7))


def create_account(config: Config) -> dict[str, Any]:
    """Blocking. One full account creation. Returns result dict."""
    email_info = mailtm_create_account()
    if not email_info:
        return {"status": "failed", "reason": "no_email"}

    identity = gen_identity()
    result: dict[str, Any] = {
        "email": email_info["address"],
        "email_password": email_info["password"],
        "email_provider": email_info.get("provider", "?"),
        "fb_password": identity["password"],
        "first_name": identity["first_name"],
        "last_name": identity["last_name"],
    }

    driver = None
    try:
        driver = build_firefox(config)
        driver.get("https://www.facebook.com/reg/")
        wait = WebDriverWait(driver, 25)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_on_load"
            return result

        try:
            wait.until(EC.presence_of_element_located((By.NAME, "firstname")))
        except TimeoutException:
            result["status"] = "failed"
            result["reason"] = "form_not_loaded"
            return result

        _fill_form(driver, identity, email_info["address"])

        try:
            driver.find_element(By.NAME, "websubmit").click()
        except Exception:
            result["status"] = "failed"
            result["reason"] = "no_submit_button"
            return result

        time.sleep(8)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_after_submit"
            return result

        url_low = driver.current_url.lower()
        if "checkpoint" in url_low:
            result["status"] = "failed"
            result["reason"] = "checkpoint"
            return result

        body_low = driver.page_source.lower()
        if any(p in body_low for p in
               ("welcome to facebook", "you're all set", "confirm your email",
                "we sent a code", "enter the code", "verify your email")):
            result["status"] = "pending"
            result["reason"] = "email_verification_required"
            result["url"] = driver.current_url
            return result

        if any(p in body_low for p in
               ("couldn't create", "couldn’t create", "try again",
                "something went wrong", "an error occurred")):
            result["status"] = "failed"
            result["reason"] = "fb_rejected"
            return result

        # Ambiguous
        result["status"] = "pending"
        result["reason"] = "unknown_state"
        result["url"] = driver.current_url
        return result

    except WebDriverException as exc:
        result["status"] = "failed"
        result["reason"] = f"webdriver: {str(exc)[:80]}"
        return result
    except Exception as exc:
        result["status"] = "failed"
        result["reason"] = f"exception: {type(exc).__name__}: {str(exc)[:80]}"
        return result
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


# ==========================================================================
# Bot job management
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


_active_job: Job | None = None


def _job_summary(job: Job) -> str:
    return (
        f"🚀 <b>creating accounts</b>\n\n"
        f"progress: <b>{job.completed}</b> / <b>{job.total}</b>\n"
        f"✅ created: <b>{job.succeeded}</b>\n"
        f"⏳ pending: <b>{job.pending}</b>\n"
        f"❌ failed: <b>{job.failed}</b>"
    )


async def _update_status(job: Job, force: bool = False) -> None:
    if job.status_message is None:
        return
    now = time.monotonic()
    if not force and now - job.last_edit < 2.5:
        return
    try:
        await job.status_message.edit_text(_job_summary(job),
                                            parse_mode=ParseMode.HTML)
        job.last_edit = now
    except Exception:
        pass


def _format_result_line(r: dict) -> str:
    st = r.get("status", "?")
    email = esc(r.get("email", "?"))
    pw = str(r.get("fb_password", "?"))[:10]
    epw = str(r.get("email_password", "") or "")
    provider = esc(r.get("email_provider", "?"))

    if st == "created":
        line = f"  ✅ <code>{email}</code> / fb pw <code>{esc(pw)}...</code>"
        if epw:
            line += (f"\n     inbox pw <code>{esc(epw[:10])}...</code>"
                     f" ({provider})")
        else:
            line += f"\n     inbox: <code>{provider}</code> (email only)"
        return line
    if st == "pending":
        reason = esc(r.get("reason", "?"))
        line = (f"  ⏳ <code>{email}</code> / fb pw "
                f"<code>{esc(pw)}...</code> ({reason})")
        if epw:
            line += (f"\n     inbox pw <code>{esc(epw[:10])}...</code>"
                     f" ({provider})")
        else:
            line += f"\n     inbox: <code>{provider}</code> (email only)"
        return line
    reason = esc(r.get("reason", "unknown"))
    return f"  ❌ {reason}"


async def _final_report(job: Job) -> None:
    if job.status_message is None:
        return
    lines = [
        "✅ <b>job complete</b>",
        "",
        f"total: {job.total}",
        f"✅ created: <b>{job.succeeded}</b>",
        f"⏳ pending: <b>{job.pending}</b>",
        f"❌ failed: <b>{job.failed}</b>",
    ]
    if job.results:
        lines.append("")
        lines.append("<b>samples (first 5):</b>")
        for r in job.results[:5]:
            lines.append(_format_result_line(r))
    try:
        await job.status_message.edit_text("\n".join(lines),
                                            parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def _run_job(job: Job, n: int, config: Config) -> None:
    loop = asyncio.get_running_loop()
    workers = min(n, DEFAULT_PARALLEL)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [loop.run_in_executor(pool, create_account, config)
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
                          "reason": f"exception: {type(exc).__name__}: "
                                    f"{str(exc)[:60]}"}

            job.completed += 1
            job.results.append(result)
            st = result.get("status")
            if st == "created":
                job.succeeded += 1
            elif st == "pending":
                job.pending += 1
            else:
                job.failed += 1
            await _update_status(job)

    await _final_report(job)


# ==========================================================================
# Tor helpers
# ==========================================================================

def _tor_check_port(port: int) -> None:
    """Raise OSError if the TCP port isn't listening."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3)
    try:
        sock.connect(("127.0.0.1", port))
    finally:
        sock.close()


def _tor_test(port: int) -> str:
    """Verify Tor by curling check.torproject.org through it. Returns HTML."""
    try:
        _tor_check_port(port)
    except OSError as exc:
        return (f"❌ tor port <code>{port}</code> not reachable: "
                f"{esc(exc)}")

    try:
        result = subprocess.run(
            ["curl", "-sS", "--max-time", "15",
             "--socks5-hostname", f"127.0.0.1:{port}",
             "https://check.torproject.org/api/ip"],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            return f"❌ curl failed: {esc(result.stderr.strip()[:200])}"
        data = json.loads(result.stdout)
        ip = esc(data.get("IP", "?"))
        if data.get("IsTor"):
            return f"✅ tor is active. exit IP: <code>{ip}</code>"
        return f"⚠️ proxy works but not Tor. IP: <code>{ip}</code>"
    except subprocess.TimeoutExpired:
        return "❌ curl timed out"
    except json.JSONDecodeError:
        return f"❌ non-json response: {esc(result.stdout[:100])}"
    except FileNotFoundError:
        return "❌ curl not installed (apt install curl)"
    except Exception as exc:
        return f"❌ tor check failed: {esc(exc)}"


# ==========================================================================
# Bot handlers
# ==========================================================================

router = Router()


class OperatorMiddleware(BaseMiddleware):
    def __init__(self, operator_id: str | None):
        self.operator_id = operator_id

    async def __call__(self, handler, event, data):
        if self.operator_id is None:
            return await handler(event, data)
        user = getattr(event, "from_user", None)
        if user is None or str(user.id) != self.operator_id:
            return
        return await handler(event, data)


HELP = (
    "<b>FB Creator Bot</b> — creates Facebook accounts via Tor + Selenium.\n"
    "\n"
    "<b>Commands:</b>\n"
    "<code>/start</code> — begin\n"
    "<code>/create N</code> — create N accounts (1..10) in parallel\n"
    "<code>/status</code> — current job\n"
    "<code>/stop</code> — cancel running job\n"
    "<code>/config</code> — show config\n"
    "<code>/settor N</code> — change tor SOCKS5 port (default 9050)\n"
    "<code>/setfirefox PATH</code> — set Firefox binary path\n"
    "<code>/setheadless on|off|auto</code> — toggle headless\n"
    "<code>/testtor</code> — verify Tor connection + exit IP\n"
    "<code>/help</code> — this list\n"
    "\n"
    "<b>Prerequisites:</b>\n"
    "• Tor running on SOCKS5 <code>127.0.0.1:&lt;tor_port&gt;</code>\n"
    "  – system: <code>sudo apt install tor &amp;&amp; "
    "sudo systemctl start tor</code>\n"
    "  – or Tor Browser (uses 9150): <code>/settor 9150</code>\n"
    "• Firefox installed — Selenium Manager auto-fetches geckodriver\n"
    "• curl (for <code>/testtor</code>)\n"
    "\n"
    "<b>Email providers tried in order:</b>\n"
    "1. mail.tm\n"
    "2. mail.gw\n"
    "3. neverla\n"
    "4. guerrilla\n"
    "\n"
    "<b>Outcomes per account:</b>\n"
    "• ✅ created — form accepted, no verification wall\n"
    "• ⏳ pending — email/phone verification required\n"
    "• ❌ failed — captcha, checkpoint, or rejection\n"
)


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(HELP, parse_mode=ParseMode.HTML)


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(HELP, parse_mode=ParseMode.HTML)


@router.message(Command("config"))
async def cmd_config(message: Message):
    await message.answer(
        f"⚙️ <b>config</b>\n\n"
        f"• tor port: <code>{_config.tor_port}</code>\n"
        f"• firefox binary: <code>{esc(_config.firefox_binary or 'auto')}</code>\n"
        f"• headless: <code>{_config.headless}</code>",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("settor"))
async def cmd_settor(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("usage: <code>/settor PORT</code>",
                              parse_mode=ParseMode.HTML)
        return
    try:
        port = int(parts[1])
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        await message.answer("invalid port")
        return
    _config.tor_port = port
    await message.answer(f"tor port → <code>{port}</code>",
                          parse_mode=ParseMode.HTML)


@router.message(Command("setfirefox"))
async def cmd_setfirefox(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        _config.firefox_binary = None
        await message.answer("firefox binary → auto-detect",
                              parse_mode=ParseMode.HTML)
        return
    path = parts[1].strip()
    if not os.path.isfile(path):
        await message.answer(f"not a file: <code>{esc(path)}</code>",
                              parse_mode=ParseMode.HTML)
        return
    _config.firefox_binary = path
    await message.answer(f"firefox binary → <code>{esc(path)}</code>",
                          parse_mode=ParseMode.HTML)


@router.message(Command("setheadless"))
async def cmd_setheadless(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off", "auto"):
        await message.answer("usage: <code>/setheadless on|off|auto</code>",
                              parse_mode=ParseMode.HTML)
        return
    mode = parts[1].lower()
    if mode == "auto":
        _config.detect_headless()
    elif mode == "on":
        _config.headless = True
    else:
        _config.headless = False
    await message.answer(f"headless → <code>{_config.headless}</code>",
                          parse_mode=ParseMode.HTML)


@router.message(Command("testtor"))
async def cmd_testtor(message: Message):
    await message.answer("🔍 testing tor...")
    try:
        result = await asyncio.to_thread(_tor_test, _config.tor_port)
        await message.answer(result, parse_mode=ParseMode.HTML)
    except Exception as exc:
        await message.answer(f"❌ {esc(exc)}")


@router.message(Command("status"))
async def cmd_status(message: Message):
    if _active_job is None:
        await message.answer("no active job")
        return
    await message.answer(_job_summary(_active_job),
                          parse_mode=ParseMode.HTML)


@router.message(Command("stop"))
async def cmd_stop(message: Message):
    if _active_job is None:
        await message.answer("no active job")
        return
    _active_job.cancelled = True
    await message.answer("🛑 stopping...")


@router.message(Command("create"))
async def cmd_create(message: Message):
    global _active_job

    if _active_job is not None:
        await message.answer("⏳ a job is already running. "
                              "<code>/stop</code> first.",
                              parse_mode=ParseMode.HTML)
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            f"usage: <code>/create N</code> (1..{MAX_ACCOUNTS_PER_COMMAND})",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        n = int(parts[1])
    except ValueError:
        await message.answer("N must be an integer")
        return
    if not 1 <= n <= MAX_ACCOUNTS_PER_COMMAND:
        await message.answer(f"N must be 1..{MAX_ACCOUNTS_PER_COMMAND}")
        return

    try:
        await asyncio.to_thread(_tor_check_port, _config.tor_port)
    except OSError as exc:
        await message.answer(
            f"❌ tor not reachable on <code>{_config.tor_port}</code>: "
            f"{esc(exc)}\n\n"
            f"start tor (<code>systemctl start tor</code>) or "
            f"<code>/settor 9150</code> for Tor Browser.",
            parse_mode=ParseMode.HTML,
        )
        return

    status = await message.answer(
        f"🚀 creating <b>{n}</b> account(s)...\n"
        f"tor port: <code>{_config.tor_port}</code>",
        parse_mode=ParseMode.HTML,
    )

    job = Job(chat_id=message.chat.id, total=n, status_message=status)
    _active_job = job

    try:
        await _run_job(job, n, _config)
    except Exception as exc:
        log.exception("job failed")
        try:
            await status.edit_text(f"❌ job failed: {esc(exc)}")
        except Exception:
            pass
    finally:
        _active_job = None


@router.message(F.text)
async def on_text(message: Message):
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    await message.answer("use <code>/create N</code> to start, or "
                          "<code>/help</code>.",
                          parse_mode=ParseMode.HTML)


# ==========================================================================
# Entrypoint
# ==========================================================================

async def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token and len(sys.argv) > 1:
        token = sys.argv[1]
    if not token:
        print("TELEGRAM_BOT_TOKEN env var (or first arg) required",
              file=sys.stderr)
        return 2

    operator_id = os.environ.get("OPERATOR_CHAT_ID")

    bot = Bot(token=token)
    dp = Dispatcher()
    dp.message.outer_middleware(OperatorMiddleware(operator_id))
    dp.include_router(router)

    log.info("fb_creator_bot starting | tor_port=%s | firefox=%s | "
             "headless=%s | operator=%s",
             _config.tor_port,
             _config.firefox_binary or "auto",
             _config.headless,
             operator_id or "any")

    await dp.start_polling(bot)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
