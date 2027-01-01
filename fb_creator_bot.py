#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot that creates Facebook accounts.

Supports both the classic FB signup form and the new Meta Account form.
Email providers tried in order:
    mail.tm → mail.gw → neverla → guerrilla

Run (PowerShell):
    $env:TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    $env:OPERATOR_CHAT_ID="123456789"
    $env:HEADLESS="no"
    $env:TOR_PORT="9150"
    python fb_creator_bot.py

Commands:
    /start           — help
    /create N        — create N accounts (1..10) in parallel
    /status          — current job progress
    /stop            — cancel current job
    /config          — show current config
    /settor N        — change tor SOCKS5 port (default 9050)
    /setfirefox PATH — set Firefox binary
    /setheadless on|off|auto
    /testtor         — verify tor connection + exit IP
    /help            — help
"""
import asyncio
import calendar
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
DEFAULT_PARALLEL = 2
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
    first = random.choice(
        ALGERIAN_MALE_NAMES if gender == "male" else ALGERIAN_FEMALE_NAMES)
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
    for base in MAILTM_BASES:
        info = _mailtm_create_on(base)
        if info:
            return info
    info = _neverla_create()
    if info:
        return info
    return _guerrilla_create()


# ==========================================================================
# Selenium helpers
# ==========================================================================

def build_firefox(config: Config) -> webdriver.Firefox:
    opts = FirefoxOptions()
    if config.firefox_binary:
        opts.binary_location = config.firefox_binary
    if config.headless:
        opts.add_argument("-headless")

    # Tor SOCKS5
    opts.set_preference("network.proxy.type", 1)
    opts.set_preference("network.proxy.socks", "127.0.0.1")
    opts.set_preference("network.proxy.socks_port", config.tor_port)
    opts.set_preference("network.proxy.socks_version", 5)
    opts.set_preference("network.proxy.socks_remote_dns", True)

    # Anti-detection + quiet first-run popups
    opts.set_preference("dom.webdriver.enabled", False)
    opts.set_preference("useAutomationExtension", False)
    opts.set_preference("intl.accept_languages", "en-US,en")
    opts.set_preference("privacy.trackingprotection.enabled", False)
    opts.set_preference("browser.shell.checkDefaultBrowser", False)
    opts.set_preference("browser.shell.skipDefaultBrowserCheck", True)
    opts.set_preference("browser.aboutwelcome.enabled", False)
    opts.set_preference("browser.startup.homepage_override.mstone", "ignore")
    opts.set_preference(
        "datareporting.policy.dataSubmissionPolicyBypassNotification", True)
    opts.set_preference("toolkit.telemetry.reportingpolicy.firstRun", False)

    driver = webdriver.Firefox(options=opts)
    driver.set_page_load_timeout(50)
    try:
        driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', "
            "{get: () => undefined})"
        )
    except Exception:
        pass
    return driver


def _visible_body_text(driver) -> str:
    try:
        return driver.find_element(By.TAG_NAME, "body").text.lower()
    except Exception:
        try:
            return driver.page_source.lower()
        except Exception:
            return ""


def _is_captcha(driver) -> bool:
    try:
        url = driver.current_url.lower()
        if "captcha" in url or "/checkpoint" in url:
            return True
        body = _visible_body_text(driver)[:2500]
        if any(p in body for p in (
            "security code",
            "enter the characters you see",
            "captcha",
            "confirm your identity",
            "we need to verify",
            "please confirm your identity",
        )):
            return True
    except Exception:
        pass
    return False


def _find_displayed(driver,
                    selectors: list[tuple[str, str]],
                    timeout: float = 4.0):
    """Try multiple (By, selector) pairs; return first displayed element."""
    deadline = time.monotonic() + timeout
    while True:
        for by, sel in selectors:
            try:
                for el in driver.find_elements(by, sel):
                    if el.is_displayed():
                        return el
            except Exception:
                pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def _type_into(el, text: str) -> None:
    try:
        el.click()
    except Exception:
        pass
    try:
        el.clear()
    except Exception:
        pass
    time.sleep(random.uniform(0.15, 0.35))
    el.send_keys(text)


def _dismiss_popups(driver) -> None:
    """Best-effort dismissal of cookie / notification banners."""
    texts = [
        "Allow all cookies",
        "Accept all",
        "Only allow essential cookies",
        "Decline optional cookies",
        "Not now",
    ]
    for t in texts:
        try:
            btns = driver.find_elements(
                By.XPATH,
                f"//*[self::button or @role='button']"
                f"[contains(normalize-space(.), '{t}')]"
            )
            for b in btns:
                if b.is_displayed():
                    driver.execute_script("arguments[0].click();", b)
                    time.sleep(0.4)
                    return
        except Exception:
            continue


def _select_native_by_candidates(sel_el, values: list[str],
                                 texts: list[str]) -> bool:
    """Select an <option> from a native <select> by value or text."""
    try:
        s = Select(sel_el)
    except Exception:
        return False
    opts = sel_el.find_elements(By.TAG_NAME, "option")
    for v in values:
        if not v:
            continue
        try:
            s.select_by_value(v)
            return True
        except Exception:
            pass
        for o in opts:
            if (o.get_attribute("value") or "") == v:
                try:
                    s.select_by_visible_text(o.text)
                    return True
                except Exception:
                    pass
    for t in texts:
        if not t:
            continue
        tl = t.strip().lower()
        for o in opts:
            ot = (o.text or "").strip().lower()
            if ot == tl:
                try:
                    s.select_by_visible_text(o.text)
                    return True
                except Exception:
                    pass
        for o in opts:
            ot = (o.text or "").strip().lower()
            if tl in ot:
                try:
                    s.select_by_visible_text(o.text)
                    return True
                except Exception:
                    pass
    return False


def _select_fallback_index(sel_el, target: int, expect_word: str) -> None:
    """Fallback: select by index when neither value nor text matched.
    If first option is a placeholder like 'Month' / 'Day', jump to target."""
    try:
        s = Select(sel_el)
        opts = sel_el.find_elements(By.TAG_NAME, "option")
        if not opts:
            return
        first_text = (opts[0].text or "").strip().lower()
        first_val = (opts[0].get_attribute("value") or "").strip()
        # Placeholder present → option at index=target (1-based meaning)
        if expect_word in first_text or first_val == "":
            idx = target if 0 <= target < len(opts) else len(opts) - 1
            s.select_by_index(idx)
        else:
            idx = target - 1
            if 0 <= idx < len(opts):
                s.select_by_index(idx)
    except Exception:
        pass


def _fill_birthday(driver, identity: dict) -> None:
    selects = [s for s in driver.find_elements(By.TAG_NAME, "select")
               if s.is_displayed()]
    month_sel = day_sel = year_sel = None

    for s in selects:
        try:
            opts = s.find_elements(By.TAG_NAME, "option")
            first_text = (opts[0].text if opts else "").lower()
        except Exception:
            first_text = ""
        aria = (s.get_attribute("aria-label") or "").lower()
        name = (s.get_attribute("name") or "").lower()
        sig = f"{first_text} {aria} {name}"
        if "month" in sig and month_sel is None:
            month_sel = s
        elif "day" in sig and day_sel is None:
            day_sel = s
        elif "year" in sig and year_sel is None:
            year_sel = s

    if not month_sel:
        month_sel = _find_displayed(driver, [
            (By.NAME, "birthday_month"),
            (By.CSS_SELECTOR, 'select[aria-label*="Month" i]'),
        ], timeout=1)
    if not day_sel:
        day_sel = _find_displayed(driver, [
            (By.NAME, "birthday_day"),
            (By.CSS_SELECTOR, 'select[aria-label*="Day" i]'),
        ], timeout=1)
    if not year_sel:
        year_sel = _find_displayed(driver, [
            (By.NAME, "birthday_year"),
            (By.CSS_SELECTOR, 'select[aria-label*="Year" i]'),
        ], timeout=1)

    # Positional fallback for missing fields (Meta form order: M, D, Y)
    if len(selects) >= 3:
        if month_sel is None:
            month_sel = selects[0]
        if day_sel is None:
            day_sel = selects[1]
        if year_sel is None:
            year_sel = selects[2]

    m = identity["birth_month"]
    d = identity["birth_day"]
    y = identity["birth_year"]

    if month_sel:
        ok = _select_native_by_candidates(
            month_sel,
            values=[str(m), f"{m:02d}", calendar.month_abbr[m],
                    calendar.month_abbr[m].lower(),
                    calendar.month_name[m], calendar.month_name[m].lower()],
            texts=[calendar.month_name[m], calendar.month_abbr[m], str(m)],
        )
        if not ok:
            _select_fallback_index(month_sel, m, "month")
        time.sleep(random.uniform(0.25, 0.55))

    if day_sel:
        ok = _select_native_by_candidates(
            day_sel,
            values=[str(d), f"{d:02d}"],
            texts=[str(d)],
        )
        if not ok:
            _select_fallback_index(day_sel, d, "day")
        time.sleep(random.uniform(0.25, 0.55))

    if year_sel:
        _select_native_by_candidates(
            year_sel,
            values=[str(y)],
            texts=[str(y)],
        )
        time.sleep(random.uniform(0.25, 0.55))


def _fill_gender(driver, identity: dict) -> None:
    male = identity["gender"] == "male"
    gender_val = "1" if male else "2"

    # Old form: radio inputs
    radios = driver.find_elements(
        By.CSS_SELECTOR, f"input[name='sex'][value='{gender_val}']")
    for r in radios:
        if r.is_displayed():
            try:
                r.click()
                time.sleep(random.uniform(0.25, 0.55))
                return
            except Exception:
                pass

    # New form: native <select> labelled "Select your gender"
    selects = [s for s in driver.find_elements(By.TAG_NAME, "select")
               if s.is_displayed()]
    for s in selects:
        try:
            opts = s.find_elements(By.TAG_NAME, "option")
            first_text = (opts[0].text if opts else "").lower()
        except Exception:
            first_text = ""
        aria = (s.get_attribute("aria-label") or "").lower()
        name = (s.get_attribute("name") or "").lower()
        sig = f"{first_text} {aria} {name}"
        if "gender" in sig or "select your gender" in sig:
            values = ["1", "male", "m"] if male else ["2", "female", "f"]
            texts = ["Male", "Man"] if male else ["Female", "Woman"]
            if _select_native_by_candidates(s, values, texts):
                time.sleep(random.uniform(0.25, 0.55))
                return

    # Custom combobox fallback
    target_texts = ["Male", "Man"] if male else ["Female", "Woman"]
    combos = driver.find_elements(
        By.CSS_SELECTOR,
        '[role="combobox"], [aria-haspopup="listbox"], [role="button"]'
    )
    for c in combos:
        try:
            if not c.is_displayed():
                continue
            label = ((c.get_attribute("aria-label") or "") + " "
                     + (c.text or "")).lower()
            if "gender" not in label and "select your gender" not in label:
                continue
            driver.execute_script("arguments[0].click();", c)
            time.sleep(0.6)
            options = driver.find_elements(
                By.CSS_SELECTOR, '[role="option"], li[role="option"]')
            for o in options:
                if not o.is_displayed():
                    continue
                ot = (o.text or "").strip().lower()
                for t in target_texts:
                    if ot == t.lower():
                        driver.execute_script("arguments[0].click();", o)
                        time.sleep(random.uniform(0.25, 0.55))
                        return
        except Exception:
            continue


def _click_submit(driver) -> bool:
    candidates = [
        (By.NAME, "websubmit"),
        (By.CSS_SELECTOR, 'button[type="submit"]'),
        (By.CSS_SELECTOR, 'input[type="submit"]'),
        (By.CSS_SELECTOR, '[aria-label="Submit"]'),
        (By.XPATH, '//button[contains(translate(normalize-space(.), '
                   '"ABCDEFGHIJKLMNOPQRSTUVWXYZ", '
                   '"abcdefghijklmnopqrstuvwxyz"), "submit")]'),
        (By.XPATH, '//div[@role="button" and contains(., "Submit")]'),
        (By.XPATH, '//*[self::button or @role="button"]'
                   '[contains(normalize-space(.), "Create account")]'),
    ]
    for by, sel in candidates:
        try:
            for el in driver.find_elements(by, sel):
                if not el.is_displayed():
                    continue
                driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'});", el)
                time.sleep(random.uniform(0.3, 0.6))
                try:
                    el.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", el)
                return True
        except Exception:
            continue
    return False


def _wait_for_submit_outcome(driver, original_url: str,
                             original_body: str, timeout: float = 20.0):
    """Wait until URL or body text changes significantly, or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.2)
        try:
            cur_url = driver.current_url
        except Exception:
            cur_url = original_url
        if cur_url != original_url:
            return True
        try:
            cur_body = _visible_body_text(driver)[:800]
        except Exception:
            cur_body = ""
        if cur_body and cur_body != original_body[:800]:
            # Body text changed - likely moved to next step
            return True
    return False


def _fill_form(driver, identity: dict, email: str) -> None:
    first = _find_displayed(driver, [
        (By.NAME, "firstname"),
        (By.CSS_SELECTOR, 'input[placeholder="First name"]'),
        (By.CSS_SELECTOR, 'input[aria-label="First name"]'),
        (By.XPATH, '//input[contains(@placeholder, "First name") '
                   'or contains(@aria-label, "First name")]'),
    ])
    if first is None:
        raise RuntimeError("first-name field not found")
    _type_into(first, identity["first_name"])
    time.sleep(random.uniform(0.3, 0.7))

    last = _find_displayed(driver, [
        (By.NAME, "lastname"),
        (By.CSS_SELECTOR, 'input[placeholder="Last name"]'),
        (By.CSS_SELECTOR, 'input[aria-label="Last name"]'),
        (By.XPATH, '//input[contains(@placeholder, "Last name") '
                   'or contains(@aria-label, "Last name")]'),
    ])
    if last is None:
        raise RuntimeError("last-name field not found")
    _type_into(last, identity["last_name"])
    time.sleep(random.uniform(0.3, 0.7))

    _fill_birthday(driver, identity)

    _fill_gender(driver, identity)

    email_el = _find_displayed(driver, [
        (By.NAME, "reg_email__"),
        (By.CSS_SELECTOR, 'input[placeholder="Mobile number or email"]'),
        (By.CSS_SELECTOR, 'input[aria-label="Mobile number or email"]'),
        (By.XPATH, '//input[contains(@placeholder, '
                   '"Mobile number or email") '
                   'or contains(@aria-label, "Mobile number or email") '
                   'or contains(@placeholder, "Email address")]'),
    ])
    if email_el is None:
        raise RuntimeError("email field not found")
    _type_into(email_el, email)
    time.sleep(random.uniform(0.3, 0.7))

    confirm = _find_displayed(driver, [
        (By.NAME, "reg_email_confirmation__"),
        (By.CSS_SELECTOR, 'input[placeholder="Re-enter email"]'),
    ], timeout=1.0)
    if confirm is not None:
        _type_into(confirm, email)
        time.sleep(random.uniform(0.3, 0.7))

    pw = _find_displayed(driver, [
        (By.NAME, "reg_passwd__"),
        (By.CSS_SELECTOR, 'input[placeholder="Password"]'),
        (By.CSS_SELECTOR, 'input[aria-label="Password"]'),
        (By.CSS_SELECTOR, 'input[type="password"]'),
    ])
    if pw is None:
        raise RuntimeError("password field not found")
    _type_into(pw, identity["password"])
    time.sleep(random.uniform(0.3, 0.7))


def create_account(config: Config) -> dict[str, Any]:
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
        log.info(f"create: start {email_info['address']}")
        driver = build_firefox(config)
        driver.get("https://www.facebook.com/reg/")
        wait = WebDriverWait(driver, 25)

        _dismiss_popups(driver)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_on_load"
            return result

        form_ready_sel = (
            'input[name="firstname"], '
            'input[placeholder="First name"], '
            'input[aria-label="First name"]'
        )
        try:
            wait.until(EC.presence_of_element_located(
                (By.CSS_SELECTOR, form_ready_sel)))
        except TimeoutException:
            result["status"] = "failed"
            result["reason"] = "form_not_loaded"
            return result

        log.info(f"create: form loaded {email_info['address']}")
        _fill_form(driver, identity, email_info["address"])
        log.info(f"create: form filled {email_info['address']}")

        original_url = driver.current_url
        original_body = _visible_body_text(driver)

        if not _click_submit(driver):
            result["status"] = "failed"
            result["reason"] = "no_submit_button"
            return result

        log.info(f"create: submitted {email_info['address']}")
        _wait_for_submit_outcome(driver, original_url, original_body,
                                 timeout=20.0)
        time.sleep(2.0)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_after_submit"
            return result

        url_low = driver.current_url.lower()
        if "checkpoint" in url_low:
            result["status"] = "failed"
            result["reason"] = "checkpoint"
            return result

        body_low = _visible_body_text(driver)
        if any(p in body_low for p in (
            "welcome to facebook",
            "you're all set",
            "confirm your email",
            "we sent a code",
            "enter the code",
            "verify your email",
            "check your email",
            "confirm your account",
            "enter the 6-digit code",
            "6-digit code",
            "we sent a code to",
            "we sent a code",
        )):
            result["status"] = "pending"
            result["reason"] = "email_verification_required"
            result["url"] = driver.current_url
            return result

        if any(p in body_low for p in (
            "couldn't create",
            "couldn’t create",
            "try again",
            "something went wrong",
            "an error occurred",
        )):
            result["status"] = "failed"
            result["reason"] = "fb_rejected"
            return result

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
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(3)
    try:
        sock.connect(("127.0.0.1", port))
    finally:
        sock.close()


def _tor_test(port: int) -> str:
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
