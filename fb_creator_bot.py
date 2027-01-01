#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot for creating Facebook/Meta accounts.

Key change: ALL form interaction happens inside JavaScript. Python never
tries to receive DOM elements back from Selenium (which fails silently
for Shadow DOM / React-rendered forms). JS finds the input, sets the
value via the React-compatible native setter, fires input/change events.

Run (PowerShell):
    $env:TELEGRAM_BOT_TOKEN="123456:ABC-DEF..."
    $env:OPERATOR_CHAT_ID="123456789"
    $env:HEADLESS="no"
    $env:TOR_PORT="9150"
    python fb_creator_bot.py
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
HTTP_TIMEOUT = 10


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
            has_display = bool(
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                or sys.platform == "win32" or sys.platform == "darwin"
            )
            self.headless = not has_display


_config = Config(
    tor_port=int(os.environ.get("TOR_PORT", str(DEFAULT_TOR_PORT))),
    firefox_binary=os.environ.get("FIREFOX_BINARY"),
)
_config.detect_headless()


def esc(value: Any) -> str:
    return html.escape(str(value))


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
    last = random.choice(ALGERIAN_LAST_NAMES)
    return {
        "first_name": first,
        "last_name": last,
        "gender": gender,
        "password": _gen_password(),
        "birth_day": random.randint(1, 28),
        "birth_month": random.randint(1, 12),
        "birth_year": random.randint(1980, 2000),
    }


# ==========================================================================
# Temp email: neverla → mail.tm → mail.gw → guerrilla
# ==========================================================================

def _http_json(url: str, *, method: str = "GET",
               data: dict | None = None,
               headers: dict | None = None,
               timeout: float = HTTP_TIMEOUT) -> Any:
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
    if isinstance(first, dict):
        return first.get("domain") or first.get("name")
    return str(first) or None


def _neverla_create() -> dict[str, str] | None:
    try:
        data = _http_json("https://mail.neverla.web.id/v1/domains")
        d = _pick_domain(data)
        if not d:
            return None
        user = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        return {"address": f"{user}@{d}", "password": "", "token": "",
                "provider": "neverla"}
    except Exception as exc:
        log.warning(f"neverla failed: {exc}")
        return None


def _mailtm_on(base: str) -> dict[str, str] | None:
    try:
        d = _pick_domain(_http_json(f"{base}/domains"))
        if not d:
            return None
        user = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        addr = f"{user}@{d}"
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


def _guerrilla_create() -> dict[str, str] | None:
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
    info = _neverla_create()
    if info:
        return info
    for base in ("https://api.mail.tm", "https://api.mail.gw"):
        info = _mailtm_on(base)
        if info:
            return info
    return _guerrilla_create()


# ==========================================================================
# JS-based form interaction (Shadow DOM + React safe)
# ==========================================================================

JS_HELPERS = """
window.__fb = window.__fb || {};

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

window.__fb.visible = function(el) {
    try {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 0 && r.height > 0
            && s.visibility !== 'hidden' && s.display !== 'none'
            && s.opacity !== '0';
    } catch (e) { return false; }
};

window.__fb.setValue = function(el, value) {
    el.focus();
    const proto = el.tagName === 'TEXTAREA'
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    setter.call(el, value);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    el.dispatchEvent(new Event('blur', {bubbles: true}));
};

window.__fb.info = function(el) {
    return [
        el.placeholder || '',
        el.getAttribute('aria-label') || '',
        el.name || '',
        el.id || '',
        el.type || '',
    ].join(' ').toLowerCase();
};

window.__fb.fillField = function(keywords, value) {
    const kws = keywords.map(k => k.toLowerCase());
    const inputs = window.__fb.walk('input')
        .concat(window.__fb.walk('textarea'));
    for (const el of inputs) {
        if (el.type === 'hidden' || el.type === 'checkbox'
            || el.type === 'radio' || el.type === 'submit'
            || el.type === 'button') continue;
        if (!window.__fb.visible(el)) continue;
        const info = window.__fb.info(el);
        if (kws.some(k => info.indexOf(k) !== -1)) {
            window.__fb.setValue(el, value);
            return 'ok:' + info.slice(0, 40);
        }
    }
    return 'not_found';
};

window.__fb.selectByKeywords = function(keywords, values, texts) {
    const kws = keywords.map(k => k.toLowerCase());
    const norm = s => (s || '').trim().toLowerCase();
    const selects = window.__fb.walk('select')
        .filter(s => window.__fb.visible(s));
    for (const s of selects) {
        const info = window.__fb.info(s) + ' ' +
            ((s.options && s.options[0]) ? s.options[0].text : '');
        const lower = info.toLowerCase();
        if (!kws.some(k => lower.indexOf(k) !== -1)) continue;
        for (const v of values) {
            if (!v) continue;
            for (const opt of s.options) {
                if (norm(opt.value) === norm(v)) {
                    s.value = opt.value;
                    s.dispatchEvent(new Event('input', {bubbles: true}));
                    s.dispatchEvent(new Event('change', {bubbles: true}));
                    return 'ok_value:' + opt.text;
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
                    return 'ok_text:' + opt.text;
                }
            }
        }
        for (const t of texts) {
            const tl = norm(t);
            for (const opt of s.options) {
                if (norm(opt.text).indexOf(tl) !== -1) {
                    s.value = opt.value;
                    s.dispatchEvent(new Event('input', {bubbles: true}));
                    s.dispatchEvent(new Event('change', {bubbles: true}));
                    return 'ok_contains:' + opt.text;
                }
            }
        }
        return 'found_no_option';
    }
    return 'not_found';
};

window.__fb.fillGender = function(wantMale) {
    const want = wantMale ? ['male', 'man', 'm', '1']
                          : ['female', 'woman', 'f', '2'];
    // Old radio
    const radioVal = wantMale ? '1' : '2';
    const radios = window.__fb.walk(
        "input[name='sex'][value='" + radioVal + "']");
    for (const r of radios) {
        if (window.__fb.visible(r)) {
            r.click();
            return 'ok_radio';
        }
    }
    // Native select
    const selects = window.__fb.walk('select')
        .filter(s => window.__fb.visible(s));
    for (const s of selects) {
        const info = (window.__fb.info(s) + ' ' +
            ((s.options && s.options[0]) ? s.options[0].text : '')).toLowerCase();
        if (info.indexOf('gender') !== -1
            || info.indexOf('select your gender') !== -1) {
            const norm = x => (x || '').trim().toLowerCase();
            for (const opt of s.options) {
                const v = norm(opt.value);
                const t = norm(opt.text);
                if (want.indexOf(v) !== -1 || want.indexOf(t) !== -1) {
                    s.value = opt.value;
                    s.dispatchEvent(new Event('input', {bubbles: true}));
                    s.dispatchEvent(new Event('change', {bubbles: true}));
                    return 'ok_select:' + opt.text;
                }
            }
            return 'select_found_no_option';
        }
    }
    // Custom combobox — return marker so Python clicks and waits
    const combos = window.__fb.walk(
        "[role='combobox'], [aria-haspopup='listbox'], [role='button']");
    for (const c of combos) {
        const info = ((c.getAttribute('aria-label') || '') + ' '
            + (c.textContent || '')).toLowerCase();
        if (info.indexOf('gender') !== -1
            || info.indexOf('select your gender') !== -1) {
            c.click();
            return 'opened_combobox';
        }
    }
    return 'not_found';
};

window.__fb.pickComboboxOption = function(wantMale) {
    const want = wantMale ? ['male', 'man'] : ['female', 'woman'];
    const opts = window.__fb.walk("[role='option']");
    for (const o of opts) {
        if (!window.__fb.visible(o)) continue;
        const t = (o.textContent || '').trim().toLowerCase();
        if (want.indexOf(t) !== -1) {
            o.click();
            return 'ok';
        }
    }
    return 'not_found';
};

window.__fb.fillBirthday = function(m, d, y) {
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

    const months = ['January', 'February', 'March', 'April', 'May', 'June',
                    'July', 'August', 'September', 'October', 'November',
                    'December'];
    const mName = months[m - 1];
    const mAbbr = mName.slice(0, 3);

    let monthSel = null, daySel = null, yearSel = null;
    for (const s of selects) {
        const info = (window.__fb.info(s) + ' ' +
            ((s.options && s.options[0]) ? s.options[0].text : '')).toLowerCase();
        if (info.indexOf('month') !== -1 && !monthSel) monthSel = s;
        else if (info.indexOf('day') !== -1 && !daySel) daySel = s;
        else if (info.indexOf('year') !== -1 && !yearSel) yearSel = s;
    }
    if (!monthSel) monthSel = selects[0];
    if (!daySel) daySel = selects[1];
    if (!yearSel) yearSel = selects[2];

    const mr = pick(monthSel,
        [String(m), String(m).padStart(2, '0'), mName, mName.toLowerCase(),
         mAbbr, mAbbr.toLowerCase()],
        [mName, mAbbr, String(m)]);
    const dr = pick(daySel, [String(d), String(d).padStart(2, '0')], [String(d)]);
    const yr = pick(yearSel, [String(y)], [String(y)]);

    return 'm=' + (mr || 'x') + ' d=' + (dr || 'x') + ' y=' + (yr || 'x');
};

window.__fb.submitForm = function() {
    const candidates = window.__fb.walk('button')
        .concat(window.__fb.walk('input[type="submit"]'))
        .concat(window.__fb.walk('[role="button"]'));
    const prefer = ['submit', 'create account', 'sign up', 'signup',
                    'get started', 'next', 'متابعة', 'إنشاء حساب', 'تسجيل'];
    for (const el of candidates) {
        if (!window.__fb.visible(el)) continue;
        const text = ((el.textContent || '') + ' '
            + (el.getAttribute('aria-label') || '') + ' '
            + (el.value || '')).toLowerCase();
        if (prefer.some(w => text.indexOf(w) !== -1)) {
            el.scrollIntoView({block: 'center'});
            el.click();
            return 'ok:' + text.trim().slice(0, 40);
        }
    }
    return 'not_found';
};

window.__fb.formReady = function() {
    const inputs = window.__fb.walk('input')
        .filter(e => window.__fb.visible(e));
    return inputs.length;
};

window.__fb.visibleText = function() {
    const el = document.body || document.documentElement;
    return (el && el.innerText) ? el.innerText.slice(0, 3000) : '';
};

window.__fb.dismissPopups = function() {
    const labels = ['allow all cookies', 'accept all',
                    'only allow essential cookies',
                    'decline optional cookies', 'not now'];
    const btns = window.__fb.walk('button')
        .concat(window.__fb.walk('[role="button"]'));
    for (const b of btns) {
        if (!window.__fb.visible(b)) continue;
        const t = (b.textContent || '').trim().toLowerCase();
        if (labels.some(l => t.indexOf(l) !== -1)) {
            b.click();
            return 'clicked:' + t;
        }
    }
    return 'none';
};
'ok'
"""


def _inject_js(driver) -> None:
    try:
        driver.execute_script(JS_HELPERS)
    except Exception as exc:
        log.warning(f"js inject failed: {exc}")


def _js(driver, script: str, *args) -> Any:
    try:
        return driver.execute_script(script, *args)
    except Exception as exc:
        log.warning(f"js error: {type(exc).__name__}: {str(exc)[:120]}")
        return None


def _visible_body_text(driver) -> str:
    try:
        return (_js(driver, "return (document.body ? document.body.innerText : '')")
                or "").lower()
    except Exception:
        return ""


def _is_captcha(driver) -> bool:
    try:
        url = driver.current_url.lower()
        if "captcha" in url or "/checkpoint" in url:
            return True
        body = _visible_body_text(driver)[:2500]
        return any(p in body for p in (
            "security code", "enter the characters you see",
            "confirm your identity", "we need to verify",
            "please confirm your identity",
        ))
    except Exception:
        return False


def build_firefox(config: Config) -> webdriver.Firefox:
    opts = FirefoxOptions()
    if config.firefox_binary:
        opts.binary_location = config.firefox_binary
    if config.headless:
        opts.add_argument("-headless")

    opts.set_preference("network.proxy.type", 1)
    opts.set_preference("network.proxy.socks", "127.0.0.1")
    opts.set_preference("network.proxy.socks_port", config.tor_port)
    opts.set_preference("network.proxy.socks_version", 5)
    opts.set_preference("network.proxy.socks_remote_dns", True)

    opts.set_preference("dom.webdriver.enabled", False)
    opts.set_preference("useAutomationExtension", False)
    opts.set_preference("intl.accept_languages", "en-US,en")
    opts.set_preference("privacy.trackingprotection.enabled", False)

    # Suppress first-run dialogs (taskbar pin, welcome, default browser)
    for pref, val in [
        ("browser.shell.checkDefaultBrowser", False),
        ("browser.shell.skipDefaultBrowserCheck", True),
        ("browser.shell.pinPromptShown", True),
        ("browser.taskbar.previews.enable", False),
        ("browser.aboutwelcome.enabled", False),
        ("browser.startup.homepage_override.mstone", "ignore"),
        ("browser.startup.homepage", "about:blank"),
        ("browser.startup.page", 0),
        ("datareporting.policy.dataSubmissionPolicyBypassNotification", True),
        ("toolkit.telemetry.reportingpolicy.firstRun", False),
        ("browser.newtabpage.activity-stream.feeds.topsites", False),
    ]:
        try:
            opts.set_preference(pref, val)
        except Exception:
            pass

    driver = webdriver.Firefox(options=opts)
    driver.set_page_load_timeout(60)
    try:
        driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', "
            "{get: () => undefined})")
    except Exception:
        pass
    return driver


def _try_iframes(driver) -> str:
    """Switch into an iframe if the form lives inside one.
    Returns 'main' if already in main, 'iframe' if switched, 'none' if
    no frame has inputs."""
    try:
        if _js(driver, "return window.__fb.formReady()") or 0:
            return "main"
    except Exception:
        pass
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    iframes = []
    try:
        iframes = driver.find_elements(By.TAG_NAME, "iframe")
    except Exception:
        pass
    for ifr in iframes:
        try:
            driver.switch_to.frame(ifr)
            _inject_js(driver)
            n = _js(driver, "return window.__fb.formReady()") or 0
            if n > 0:
                return "iframe"
        except Exception:
            pass
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
    return "none"


def _wait_form_ready(driver, timeout: float = 25.0) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    last_count = -1
    while time.monotonic() < deadline:
        if _is_captcha(driver):
            return (False, "captcha")
        _inject_js(driver)
        n = _js(driver, "return window.__fb.formReady()") or 0
        if n and n != last_count:
            log.info(f"form inputs visible: {n}")
            last_count = n
        if n > 0:
            return (True, "ok")
        # Try iframe once after first second
        frame = _try_iframes(driver)
        if frame == "iframe":
            n = _js(driver, "return window.__fb.formReady()") or 0
            if n > 0:
                log.info(f"form inputs in iframe: {n}")
                return (True, "iframe")
        time.sleep(0.4)
    return (False, "timeout")


def _fill_form(driver, identity: dict, email: str) -> tuple[bool, str]:
    _inject_js(driver)

    r = _js(driver, "return window.__fb.fillField(arguments[0], arguments[1])",
            ["first name", "firstname", "given name"], identity["first_name"])
    log.info(f"fill first: {r}")
    if not str(r).startswith("ok"):
        return (False, f"first_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    r = _js(driver, "return window.__fb.fillField(arguments[0], arguments[1])",
            ["last name", "lastname", "surname", "family name"],
            identity["last_name"])
    log.info(f"fill last: {r}")
    if not str(r).startswith("ok"):
        return (False, f"last_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    r = _js(driver,
            "return window.__fb.fillBirthday(arguments[0], arguments[1], arguments[2])",
            identity["birth_month"], identity["birth_day"], identity["birth_year"])
    log.info(f"fill birthday: {r}")
    time.sleep(random.uniform(0.3, 0.6))

    r = _js(driver, "return window.__fb.fillGender(arguments[0])",
            identity["gender"] == "male")
    log.info(f"fill gender: {r}")
    if str(r) == "opened_combobox":
        time.sleep(0.8)
        r2 = _js(driver, "return window.__fb.pickComboboxOption(arguments[0])",
                 identity["gender"] == "male")
        log.info(f"pick gender option: {r2}")
        time.sleep(random.uniform(0.3, 0.6))
    elif not str(r).startswith("ok") and str(r) != "not_found":
        # select found but no option — still continue, may be preset
        pass

    r = _js(driver, "return window.__fb.fillField(arguments[0], arguments[1])",
            ["mobile number", "email", "reg_email", "phone", "contact"],
            email)
    log.info(f"fill email: {r}")
    if not str(r).startswith("ok"):
        return (False, f"email:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    # Optional confirmation field
    r = _js(driver, "return window.__fb.fillField(arguments[0], arguments[1])",
            ["re-enter email", "confirm email", "reg_email_confirmation"],
            email)
    log.info(f"fill confirm (may be absent): {r}")
    time.sleep(random.uniform(0.2, 0.4))

    r = _js(driver, "return window.__fb.fillField(arguments[0], arguments[1])",
            ["password", "reg_passwd"], identity["password"])
    log.info(f"fill password: {r}")
    if not str(r).startswith("ok"):
        return (False, f"password:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    return (True, "ok")


def _wait_after_submit(driver, orig_url: str, orig_body: str,
                       timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1.2)
        try:
            if driver.current_url != orig_url:
                return
        except Exception:
            pass
        cur_body = _visible_body_text(driver)[:800]
        if cur_body and cur_body != orig_body[:800]:
            return


def create_account(config: Config) -> dict[str, Any]:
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
        log.info(f"create: firefox built")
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
            result["url"] = driver.current_url
            return result

        ok, why = _fill_form(driver, identity, email_info["address"])
        log.info(f"create: form_filled={ok} ({why})")
        if not ok:
            result["status"] = "failed"
            result["reason"] = f"fill_failed:{why}"
            result["url"] = driver.current_url
            return result

        orig_url = driver.current_url
        orig_body = _visible_body_text(driver)
        clicked = _js(driver, "return window.__fb.submitForm()")
        log.info(f"create: submit={clicked}")
        if not str(clicked).startswith("ok"):
            result["status"] = "failed"
            result["reason"] = "no_submit_button"
            return result

        _wait_after_submit(driver, orig_url, orig_body, timeout=20.0)
        time.sleep(2.5)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_after_submit"
            return result

        if "checkpoint" in driver.current_url.lower():
            result["status"] = "failed"
            result["reason"] = "checkpoint"
            return result

        body_low = _visible_body_text(driver)
        if any(p in body_low for p in (
            "welcome to facebook", "you're all set", "confirm your email",
            "we sent a code", "enter the code", "verify your email",
            "check your email", "confirm your account",
            "enter the 6-digit code", "6-digit code", "we sent a code to",
        )):
            result["status"] = "pending"
            result["reason"] = "email_verification_required"
            result["url"] = driver.current_url
            return result

        if any(p in body_low for p in (
            "couldn't create", "couldn’t create", "try again",
            "something went wrong", "an error occurred",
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
        log.info(f"create: done {email_info['address']} "
                 f"status={result.get('status')} "
                 f"reason={result.get('reason', '')}")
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


_active_job: Job | None = None


def _job_summary(job: Job) -> str:
    return (f"🚀 <b>creating accounts</b>\n\n"
            f"progress: <b>{job.completed}</b> / <b>{job.total}</b>\n"
            f"✅ created: <b>{job.succeeded}</b>\n"
            f"⏳ pending: <b>{job.pending}</b>\n"
            f"❌ failed: <b>{job.failed}</b>")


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


def _fmt_line(r: dict) -> str:
    st = r.get("status", "?")
    email = esc(r.get("email", "?"))
    pw = str(r.get("fb_password", "?"))[:10]
    epw = str(r.get("email_password", "") or "")
    prov = esc(r.get("email_provider", "?"))
    if st == "created":
        line = f"  ✅ <code>{email}</code> / pw <code>{esc(pw)}...</code>"
    elif st == "pending":
        reason = esc(r.get("reason", "?"))
        line = (f"  ⏳ <code>{email}</code> / pw "
                f"<code>{esc(pw)}...</code> ({reason})")
    else:
        return f"  ❌ {esc(r.get('reason', 'unknown'))}"
    if epw:
        line += f"\n     inbox pw <code>{esc(epw[:10])}...</code> ({prov})"
    else:
        line += f"\n     inbox: <code>{prov}</code> (email only)"
    return line


async def _final_report(job: Job) -> None:
    if job.status_message is None:
        return
    lines = ["✅ <b>job complete</b>", "",
             f"total: {job.total}",
             f"✅ created: <b>{job.succeeded}</b>",
             f"⏳ pending: <b>{job.pending}</b>",
             f"❌ failed: <b>{job.failed}</b>"]
    if job.results:
        lines.append("")
        lines.append("<b>samples (first 5):</b>")
        for r in job.results[:5]:
            lines.append(_fmt_line(r))
    try:
        await job.status_message.edit_text("\n".join(lines),
                                           parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def _run_job(job: Job, n: int, config: Config) -> None:
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=min(n, DEFAULT_PARALLEL)) as pool:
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
                          "reason": f"exception: {type(exc).__name__}"}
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
# Tor
# ==========================================================================

def _tor_check(port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
    finally:
        s.close()


def _tor_test(port: int) -> str:
    try:
        _tor_check(port)
    except OSError as exc:
        return f"❌ tor port <code>{port}</code> not reachable: {esc(exc)}"
    try:
        result = subprocess.run(
            ["curl", "-sS", "--max-time", "15", "--socks5-hostname",
             f"127.0.0.1:{port}", "https://check.torproject.org/api/ip"],
            capture_output=True, text=True, timeout=20)
        if result.returncode != 0:
            return f"❌ curl failed: {esc(result.stderr.strip()[:200])}"
        data = json.loads(result.stdout)
        ip = esc(data.get("IP", "?"))
        if data.get("IsTor"):
            return f"✅ tor is active. exit IP: <code>{ip}</code>"
        return f"⚠️ proxy works but not Tor. IP: <code>{ip}</code>"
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
    "<b>FB Creator Bot</b> — creates Facebook/Meta accounts.\n"
    "\n"
    "<b>Commands:</b>\n"
    "<code>/start</code>, <code>/help</code> — help\n"
    "<code>/create N</code> — create N accounts (1..10)\n"
    "<code>/status</code>, <code>/stop</code>\n"
    "<code>/config</code>, <code>/settor N</code>,\n"
    "<code>/setfirefox PATH</code>, <code>/setheadless on|off|auto</code>\n"
    "<code>/testtor</code> — check Tor exit IP\n"
    "\n"
    "<b>Email:</b> neverla → mail.tm → mail.gw → guerrilla\n"
    "\n"
    "<b>Outcomes:</b> ✅ created · ⏳ pending · ❌ failed"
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
        f"• firefox: <code>{esc(_config.firefox_binary or 'auto')}</code>\n"
        f"• headless: <code>{_config.headless}</code>",
        parse_mode=ParseMode.HTML)


@router.message(Command("settor"))
async def cmd_settor(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("usage: <code>/settor PORT</code>",
                             parse_mode=ParseMode.HTML)
        return
    try:
        port = int(parts[1])
        assert 1 <= port <= 65535
    except Exception:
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
        await message.answer("firefox → auto", parse_mode=ParseMode.HTML)
        return
    p = parts[1].strip()
    if not os.path.isfile(p):
        await message.answer(f"not a file: <code>{esc(p)}</code>",
                             parse_mode=ParseMode.HTML)
        return
    _config.firefox_binary = p
    await message.answer(f"firefox → <code>{esc(p)}</code>",
                         parse_mode=ParseMode.HTML)


@router.message(Command("setheadless"))
async def cmd_setheadless(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off", "auto"):
        await message.answer("usage: <code>/setheadless on|off|auto</code>",
                             parse_mode=ParseMode.HTML)
        return
    m = parts[1].lower()
    if m == "auto":
        _config.detect_headless()
    else:
        _config.headless = (m == "on")
    await message.answer(f"headless → <code>{_config.headless}</code>",
                         parse_mode=ParseMode.HTML)


@router.message(Command("testtor"))
async def cmd_testtor(message: Message):
    await message.answer("🔍 testing tor...")
    r = await asyncio.to_thread(_tor_test, _config.tor_port)
    await message.answer(r, parse_mode=ParseMode.HTML)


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
        await message.answer("⏳ job running. <code>/stop</code> first.",
                             parse_mode=ParseMode.HTML)
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            f"usage: <code>/create N</code> (1..{MAX_ACCOUNTS_PER_COMMAND})",
            parse_mode=ParseMode.HTML)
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
        await asyncio.to_thread(_tor_check, _config.tor_port)
    except OSError as exc:
        await message.answer(
            f"❌ tor not reachable on <code>{_config.tor_port}</code>: "
            f"{esc(exc)}", parse_mode=ParseMode.HTML)
        return
    status = await message.answer(
        f"🚀 creating <b>{n}</b> account(s)...\n"
        f"tor port: <code>{_config.tor_port}</code>",
        parse_mode=ParseMode.HTML)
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
    t = (message.text or "").strip()
    if not t or t.startswith("/"):
        return
    await message.answer("use <code>/create N</code> or <code>/help</code>.",
                         parse_mode=ParseMode.HTML)


# ==========================================================================
# Entrypoint
# ==========================================================================

async def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token and len(sys.argv) > 1:
        token = sys.argv[1]
    if not token:
        print("TELEGRAM_BOT_TOKEN required", file=sys.stderr)
        return 2
    operator_id = os.environ.get("OPERATOR_CHAT_ID")

    bot = Bot(token=token)
    dp = Dispatcher()
    dp.message.outer_middleware(OperatorMiddleware(operator_id))
    dp.include_router(router)

    log.info("fb_creator_bot starting | tor_port=%s | headless=%s | operator=%s",
             _config.tor_port, _config.headless, operator_id or "any")
    await dp.start_polling(bot)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
