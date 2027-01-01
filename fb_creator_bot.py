#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot that creates Facebook accounts.

Prerequisites:
    * Python 3.10+
    * Tor running on SOCKS5 127.0.0.1:9050 (system tor) OR
      127.0.0.1:9150 (Tor Browser's embedded tor)
    * Firefox installed (firefox-esr on Debian/Ubuntu)
    * curl available for /testtor
    * On headless hosts (VPS/Codespaces), xvfb is not strictly required —
      the bot auto-detects missing DISPLAY and runs Firefox headless

Install:
    pip install -r requirements.txt

Run:
    export TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    export OPERATOR_CHAT_ID="987654321"       # optional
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

Per account flow:
    1. mail.tm → temp email inbox
    2. Random Algerian identity (name, phone, password, birthday)
    3. Firefox via Tor SOCKS5 → facebook.com/reg/
    4. Fill form (firstname, lastname, email, password, DOB, gender)
    5. Submit
    6. Classify outcome: created / pending / failed (with reason)
"""
import asyncio
import json
import logging
import os
import random
import re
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
        else:  # auto — headless if no display
            has_display = bool(os.environ.get("DISPLAY")
                               or os.environ.get("WAYLAND_DISPLAY"))
            self.headless = not has_display


_config = Config(
    tor_port=int(os.environ.get("TOR_PORT", str(DEFAULT_TOR_PORT))),
    firefox_binary=os.environ.get("FIREFOX_BINARY"),
)
_config.detect_headless()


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
# Temp email via mail.tm
# ==========================================================================

def _http_json(url: str, *, method: str = "GET",
               data: dict | None = None,
               headers: dict | None = None,
               timeout: float = MAILTM_TIMEOUT) -> Any:
    h = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Accept": "application/json",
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


def mailtm_create_account() -> dict[str, str] | None:
    """Create a mail.tm inbox. Returns dict with address/password/token or None."""
    try:
        domains = _http_json("https://api.mail.tm/domains")
        items = domains.get("hydra:member") or []
        if not items:
            log.warning("mail.tm: no domains available")
            return None
        domain = items[0]["domain"]

        username = "".join(random.choices(
            string.ascii_lowercase + string.digits, k=10))
        address = f"{username}@{domain}"
        password = _gen_password()

        _http_json(
            "https://api.mail.tm/accounts",
            method="POST",
            data={"address": address, "password": password},
        )

        tok = _http_json(
            "https://api.mail.tm/token",
            method="POST",
            data={"address": address, "password": password},
        )
        return {
            "address": address,
            "password": password,
            "token": tok.get("token", ""),
        }
    except urllib.error.HTTPError as exc:
        log.warning(f"mail.tm HTTP error: {exc.code} {exc.reason}")
        return None
    except Exception as exc:
        log.warning(f"mail.tm failed: {exc}")
        return None


# ==========================================================================
# Selenium registration
# ==========================================================================

def build_firefox(config: Config) -> webdriver.Firefox:
    opts = FirefoxOptions()
    if config.firefox_binary:
        opts.binary_location = config.firefox_binary
    if config.headless:
        opts.add_argument("-headless")

    # Tor SOCKS5 — set via prefs (works without the deprecated Proxy class)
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
        f"🚀 *creating accounts*\n\n"
        f"progress: *{job.completed}* / *{job.total}*\n"
        f"✅ created: *{job.succeeded}*\n"
        f"⏳ pending: *{job.pending}*\n"
        f"❌ failed: *{job.failed}*"
    )


async def _update_status(job: Job, force: bool = False) -> None:
    if job.status_message is None:
        return
    now = time.monotonic()
    if not force and now - job.last_edit < 2.5:
        return
    try:
        await job.status_message.edit_text(_job_summary(job),
                                            parse_mode=ParseMode.MARKDOWN)
        job.last_edit = now
    except Exception:
        pass


async def _final_report(job: Job) -> None:
    if job.status_message is None:
        return
    lines = [
        "✅ *job complete*",
        "",
        f"total: {job.total}",
        f"✅ created: *{job.succeeded}*",
        f"⏳ pending: *{job.pending}*",
        f"❌ failed: *{job.failed}*",
    ]
    if job.results:
        lines.append("")
        lines.append("*samples (first 5):*")
        for r in job.results[:5]:
            st = r.get("status", "?")
            if st == "created":
                lines.append(
                    f"  ✅ `{r['email']}` / pw `{r['fb_password'][:10]}...`"
                )
            elif st == "pending":
                lines.append(
                    f"  ⏳ `{r['email']}` / pw `{r['fb_password'][:10]}...` "
                    f"({r.get('reason', '?')})"
                )
            else:
                lines.append(f"  ❌ {r.get('reason', 'unknown')}")
    try:
        await job.status_message.edit_text("\n".join(lines),
                                            parse_mode=ParseMode.MARKDOWN)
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
    """Verify Tor by curling check.torproject.org through it."""
    try:
        _tor_check_port(port)
    except OSError as exc:
        return f"❌ tor port `{port}` not reachable: {exc}"

    try:
        result = subprocess.run(
            ["curl", "-sS", "--max-time", "15",
             "--socks5-hostname", f"127.0.0.1:{port}",
             "https://check.torproject.org/api/ip"],
            capture_output=True, text=True, timeout=20,
        )
        if result.returncode != 0:
            return f"❌ curl failed: {result.stderr.strip()[:200]}"
        data = json.loads(result.stdout)
        if data.get("IsTor"):
            return f"✅ tor is active. exit IP: `{data.get('IP', '?')}`"
        return f"⚠️ proxy works but not Tor. IP: `{data.get('IP', '?')}`"
    except subprocess.TimeoutExpired:
        return "❌ curl timed out"
    except json.JSONDecodeError:
        return f"❌ non-json response: {result.stdout[:100]}"
    except FileNotFoundError:
        return "❌ curl not installed (apt install curl)"
    except Exception as exc:
        return f"❌ tor check failed: {exc}"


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
    "*fb_creator_bot* — creates Facebook accounts via Tor + Selenium.\n"
    "\n"
    "*Commands:*\n"
    "`/start` — begin\n"
    "`/create N` — create N accounts (1..10) in parallel\n"
    "`/status` — current job\n"
    "`/stop` — cancel running job\n"
    "`/config` — show config\n"
    "`/settor N` — change tor SOCKS5 port (default 9050)\n"
    "`/setfirefox PATH` — set Firefox binary path\n"
    "`/setheadless on|off|auto` — toggle headless\n"
    "`/testtor` — verify Tor connection + exit IP\n"
    "`/help` — this list\n"
    "\n"
    "*Prerequisites:*\n"
    "• Tor running on SOCKS5 127.0.0.1:<tor_port>\n"
    "  – system: `sudo apt install tor && sudo systemctl start tor`\n"
    "  – or Tor Browser (uses 9150): `/settor 9150`\n"
    "• Firefox (`firefox-esr`) — Selenium Manager auto-fetches geckodriver\n"
    "• curl (for /testtor)\n"
    "\n"
    "*Outcomes per account:*\n"
    "• ✅ created — form accepted, no verification wall\n"
    "• ⏳ pending — email/phone verification required\n"
    "• ❌ failed — captcha, checkpoint, or rejection\n"
)


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(HELP, parse_mode=ParseMode.MARKDOWN)


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(HELP, parse_mode=ParseMode.MARKDOWN)


@router.message(Command("config"))
async def cmd_config(message: Message):
    await message.answer(
        f"⚙️ *config*\n\n"
        f"• tor port: `{_config.tor_port}`\n"
        f"• firefox binary: `{_config.firefox_binary or 'auto'}`\n"
        f"• headless: `{_config.headless}`",
        parse_mode=ParseMode.MARKDOWN,
    )


@router.message(Command("settor"))
async def cmd_settor(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("usage: `/settor PORT`",
                              parse_mode=ParseMode.MARKDOWN)
        return
    try:
        port = int(parts[1])
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        await message.answer("invalid port")
        return
    _config.tor_port = port
    await message.answer(f"tor port → `{port}`",
                          parse_mode=ParseMode.MARKDOWN)


@router.message(Command("setfirefox"))
async def cmd_setfirefox(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        _config.firefox_binary = None
        await message.answer("firefox binary → auto-detect",
                              parse_mode=ParseMode.MARKDOWN)
        return
    path = parts[1].strip()
    if not os.path.isfile(path):
        await message.answer(f"not a file: `{path}`",
                              parse_mode=ParseMode.MARKDOWN)
        return
    _config.firefox_binary = path
    await message.answer(f"firefox binary → `{path}`",
                          parse_mode=ParseMode.MARKDOWN)


@router.message(Command("setheadless"))
async def cmd_setheadless(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off", "auto"):
        await message.answer("usage: `/setheadless on|off|auto`",
                              parse_mode=ParseMode.MARKDOWN)
        return
    mode = parts[1].lower()
    if mode == "auto":
        _config.detect_headless()
    elif mode == "on":
        _config.headless = True
    else:
        _config.headless = False
    await message.answer(f"headless → `{_config.headless}`",
                          parse_mode=ParseMode.MARKDOWN)


@router.message(Command("testtor"))
async def cmd_testtor(message: Message):
    await message.answer("🔍 testing tor...")
    try:
        result = await asyncio.to_thread(_tor_test, _config.tor_port)
        await message.answer(result, parse_mode=ParseMode.MARKDOWN)
    except Exception as exc:
        await message.answer(f"❌ {exc}")


@router.message(Command("status"))
async def cmd_status(message: Message):
    if _active_job is None:
        await message.answer("no active job")
        return
    await message.answer(_job_summary(_active_job),
                          parse_mode=ParseMode.MARKDOWN)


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
        await message.answer("⏳ a job is already running. `/stop` first.",
                              parse_mode=ParseMode.MARKDOWN)
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            f"usage: `/create N` (1..{MAX_ACCOUNTS_PER_COMMAND})",
            parse_mode=ParseMode.MARKDOWN,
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
            f"❌ tor not reachable on `{_config.tor_port}`: {exc}\n\n"
            f"start tor (`systemctl start tor`) or `/settor 9150` for Tor Browser.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    status = await message.answer(
        f"🚀 creating *{n}* account(s)...\n"
        f"tor port: `{_config.tor_port}`",
        parse_mode=ParseMode.MARKDOWN,
    )

    job = Job(chat_id=message.chat.id, total=n, status_message=status)
    _active_job = job

    try:
        await _run_job(job, n, _config)
    except Exception as exc:
        log.exception("job failed")
        try:
            await status.edit_text(f"❌ job failed: {exc}")
        except Exception:
            pass
    finally:
        _active_job = None


@router.message(F.text)
async def on_text(message: Message):
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    await message.answer("use `/create N` to start, or `/help`.",
                          parse_mode=ParseMode.MARKDOWN)


# ==========================================================================
# Entrypoint
# ==========================================================================

async def main() -> int:
    token = "9141929141:AAEuwTSfQF7jb63o8MoJTeN6LjL7TJtwiJs"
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
