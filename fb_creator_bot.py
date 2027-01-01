#!/usr/bin/env python3
"""
fb_creator_bot.py — Telegram bot for creating Facebook/Meta accounts.

Handles the new Meta signup form:
    * Shadow DOM + React portals
    * Custom combobox dropdowns for Birthday (Month/Day/Year) and Gender
    * Native <select> fallback for older form
    * React-compatible input filling via native value setter + events

Email providers (in order): neverla → mail.tm → mail.gw → guerrilla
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
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.firefox.options import Options as FirefoxOptions


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("fb_creator_bot")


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


def esc(v: Any) -> str:
    return html.escape(str(v))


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
# Temp email: neverla → mail.tm → mail.gw → guerrilla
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
        u = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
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
        u = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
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
# JS helpers — Shadow DOM + React portals + combobox dropdowns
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

// ---- Custom dropdown / combobox engine ----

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
        // Check if it's a leaf-ish trigger: children don't repeat same text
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
        const cursor = '';
        let isPointer = false;
        try {
            const cs = getComputedStyle(el);
            isPointer = cs.cursor === 'pointer';
        } catch (e) {}

        const looksLikeTrigger = (
            tag === 'select' ||
            role === 'combobox' ||
            haspop === 'listbox' ||
            haspop === 'true' ||
            expanded !== null ||
            el.hasAttribute('tabindex') ||
            isPointer ||
            tag === 'button'
        );
        if (!looksLikeTrigger) continue;

        seen.add(el);
        const r = el.getBoundingClientRect();
        triggers.push({
            el: el,
            text: own,
            aria: aria,
            ph: ph,
            role: role,
            tag: tag,
            w: Math.round(r.width),
            h: Math.round(r.height),
            top: Math.round(r.top)
        });
    }
    return triggers;
};

window.__fb.openDropdown = function(keywords, excludeTexts) {
    const kws = keywords.map(k => window.__fb.norm(k));
    const excl = (excludeTexts || []).map(k => window.__fb.norm(k));
    const triggers = window.__fb.dropdownTriggers();

    // Prefer exact match on text or aria, then contains
    let best = null;
    for (const t of triggers) {
        const full = (t.text + ' ' + t.aria + ' ' + t.ph).trim();
        if (excl.some(e => e && full.indexOf(e) !== -1 && !kws.some(k => full === k))) {
            continue;
        }
        for (const kw of kws) {
            if (t.text === kw || t.aria === kw) {
                best = t;
                break;
            }
        }
        if (best) break;
    }
    if (!best) {
        for (const t of triggers) {
            const full = (t.text + ' ' + t.aria + ' ' + t.ph).trim();
            if (kws.some(kw => full.indexOf(kw) !== -1)) {
                best = t;
                break;
            }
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
        // Must have no child with same text
        for (const c of el.children) {
            if (window.__fb.norm(c.textContent || '') === t) return;
        }
        if (window.__fb.lastTrigger === el) return;
        seen.add(el);
        out.push({el: el, text: t, source: source});
    };

    // 1. role=option
    for (const el of window.__fb.walk("[role='option']")) push(el, 'role_option');
    // 2. inside role=listbox / menu
    for (const el of window.__fb.walk("[role='listbox'] *, [role='menu'] *")) {
        if (window.__fb.visible(el, true)) {
            const t = window.__fb.norm(el.textContent || '');
            if (t && t.length <= 40) push(el, 'listbox');
        }
    }
    // 3. li items
    for (const el of window.__fb.walk("li")) push(el, 'li');
    // 4. div/span with pointer cursor and short text in fixed/absolute portal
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

    // Exact match first
    for (const o of opts) {
        if (vals.includes(o.text) || txts.includes(o.text)) {
            window.__fb.clickReal(o.el);
            return JSON.stringify({ok: true, matched: o.text, via: o.source});
        }
    }
    // StartsWith / includes
    for (const o of opts) {
        for (const v of vals.concat(txts)) {
            if (v && (o.text.startsWith(v) || o.text.indexOf(v) !== -1)) {
                window.__fb.clickReal(o.el);
                return JSON.stringify({ok: true, matched: o.text, via: o.source, partial: true});
            }
        }
    }
    if (containsMode) {
        return JSON.stringify({ok: false, reason: 'no_match',
            sample: opts.slice(0, 15).map(o => o.text)});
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

window.__fb.visibleText = function() {
    return (document.body && document.body.innerText)
        ? document.body.innerText.slice(0, 3000) : '';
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

window.__fb.checkGenderError = function() {
    const t = window.__fb.visibleText().toLowerCase();
    return t.indexOf('please choose a gender') !== -1;
};

window.__fb.readDropdowns = function() {
    const triggers = window.__fb.dropdownTriggers();
    return triggers.slice(0, 10).map(t => `"${t.text}" aria="${t.aria}"`);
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
    return (_js(driver, "return window.__fb.visibleText()") or "").lower()


def _is_captcha(driver) -> bool:
    try:
        url = driver.current_url.lower()
        if "captcha" in url or "/checkpoint" in url:
            return True
        body = _visible_text(driver)[:2500]
        return any(p in body for p in (
            "security code", "enter the characters you see",
            "confirm your identity", "we need to verify",
            "please confirm your identity"))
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
    """Click a custom dropdown trigger, wait for options, pick one."""
    res_raw = _js(driver, "return window.__fb.openDropdown(arguments[0], arguments[1])",
                  trigger_keywords, exclude_texts or [])
    try:
        res = json.loads(res_raw) if res_raw else {}
    except Exception:
        res = {"ok": False, "reason": "bad_json", "raw": str(res_raw)[:100]}

    if not res.get("ok"):
        return (False, f"open_fail:{res.get('reason')} {res.get('triggers','')[:150]}")

    clicked = res.get("clicked", "?")
    time.sleep(0.35)

    deadline = time.monotonic() + 4.0
    last_sample = ""
    while time.monotonic() < deadline:
        pick_raw = _js(driver,
                       "return window.__fb.pickOpenOption(arguments[0], arguments[1], false)",
                       option_values, option_texts)
        try:
            pick = json.loads(pick_raw) if pick_raw else {}
        except Exception:
            pick = {}
        if pick.get("ok"):
            return (True, f"picked:{pick.get('matched')} ({pick.get('via')})")
        last_sample = str(pick.get("sample", ""))[:200]
        time.sleep(0.25)

    return (False, f"no_option (trigger='{clicked}', sample={last_sample})")


def _fill_birthday(driver, identity: dict) -> tuple[bool, str]:
    _inject_js(driver)
    # 1. Native <select> if present
    nat_raw = _js(driver,
                  "return window.__fb.nativeSelectBirthday(arguments[0], arguments[1], arguments[2])",
                  identity["birth_month"], identity["birth_day"], identity["birth_year"])
    if nat_raw and str(nat_raw).startswith("native m="):
        # Check if it actually selected all three
        if "m=x" not in str(nat_raw) and "d=x" not in str(nat_raw) and "y=x" not in str(nat_raw):
            log.info(f"birthday (native): {nat_raw}")
            return (True, str(nat_raw))

    # 2. Custom comboboxes: Month → Day → Year
    months = ["January","February","March","April","May","June",
              "July","August","September","October","November","December"]
    m = identity["birth_month"]
    d = identity["birth_day"]
    y = identity["birth_year"]
    m_name = months[m - 1]
    m_abbr = m_name[:3]

    ok_m, why_m = _open_and_pick(
        driver,
        ["month", "birthday month", "mm"],
        [str(m), f"{m:02d}", m_name.lower(), m_abbr.lower()],
        [m_name, m_abbr, str(m)],
        exclude_texts=["birthday"],
    )
    log.info(f"birthday month: {ok_m} ({why_m})")
    if not ok_m:
        return (False, f"month:{why_m}")
    time.sleep(random.uniform(0.3, 0.5))

    ok_d, why_d = _open_and_pick(
        driver,
        ["day", "birthday day", "dd"],
        [str(d), f"{d:02d}"],
        [str(d)],
        exclude_texts=["birthday"],
    )
    log.info(f"birthday day: {ok_d} ({why_d})")
    if not ok_d:
        return (False, f"day:{why_d}")
    time.sleep(random.uniform(0.3, 0.5))

    ok_y, why_y = _open_and_pick(
        driver,
        ["year", "birthday year", "yyyy"],
        [str(y)],
        [str(y)],
        exclude_texts=["birthday"],
    )
    log.info(f"birthday year: {ok_y} ({why_y})")
    if not ok_y:
        return (False, f"year:{why_y}")
    time.sleep(random.uniform(0.3, 0.5))
    return (True, f"m={m_name} d={d} y={y}")


def _fill_gender(driver, identity: dict) -> tuple[bool, str]:
    _inject_js(driver)
    male = identity["gender"] == "male"

    # Old radio first
    rv = "1" if male else "2"
    res = _js(driver,
              "for (const r of window.__fb.walk(\"input[name='sex'][value='\" + arguments[0] + \"']\")) {"
              "  if (window.__fb.visible(r)) { window.__fb.clickReal(r); return 'ok_radio'; }"
              "} return 'not_found';", rv)
    if str(res) == "ok_radio":
        log.info("gender: ok_radio")
        return (True, "radio")

    values = ["male", "man", "m", "1"] if male else ["female", "woman", "f", "2"]
    texts = ["Male", "Man"] if male else ["Female", "Woman"]

    ok_g, why_g = _open_and_pick(
        driver,
        ["select your gender", "gender"],
        values,
        texts,
        exclude_texts=[],
    )
    log.info(f"gender pick: {ok_g} ({why_g})")
    if not ok_g:
        return (False, why_g)

    time.sleep(random.uniform(0.4, 0.7))
    # Verify error message is gone
    if _js(driver, "return window.__fb.checkGenderError()"):
        # Retry once if error still shown
        time.sleep(0.5)
        ok2, why2 = _open_and_pick(
            driver,
            ["select your gender", "gender"],
            values, texts,
        )
        log.info(f"gender retry: {ok2} ({why2})")
        if not ok2:
            return (False, f"error_persists:{why2}")
        time.sleep(0.4)
        if _js(driver, "return window.__fb.checkGenderError()"):
            return (False, "error_persists")
    return (True, why_g)


def _fill_form(driver, identity: dict, email: str) -> tuple[bool, str]:
    _inject_js(driver)

    dump = _js(driver, "return window.__fb.dumpInputs()") or []
    log.info("visible inputs:")
    for line in dump:
        log.info(f"  {line}")
    dd = _js(driver, "return window.__fb.readDropdowns()") or []
    log.info(f"visible dropdown triggers: {dd}")

    # First name
    r = _js(driver,
            "return window.__fb.fillField(arguments[0], arguments[1], arguments[2])",
            ["first name", "firstname", "given name", "الاسم الأول", "الاسم"],
            identity["first_name"], 0)
    log.info(f"fill first: {r}")
    if not str(r).startswith("ok"):
        return (False, f"first_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    # Last name
    r = _js(driver,
            "return window.__fb.fillField(arguments[0], arguments[1], arguments[2])",
            ["last name", "lastname", "surname", "family name",
             "اللقب", "اسم العائلة"],
            identity["last_name"], 1)
    log.info(f"fill last: {r}")
    if not str(r).startswith("ok"):
        return (False, f"last_name:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    # Birthday — native selects OR custom comboboxes
    ok, why = _fill_birthday(driver, identity)
    if not ok:
        return (False, f"birthday:{why}")
    time.sleep(random.uniform(0.3, 0.6))

    # Gender — radio OR custom combobox
    ok, why = _fill_gender(driver, identity)
    if not ok:
        return (False, f"gender:{why}")
    time.sleep(random.uniform(0.3, 0.6))

    # Email
    r = _js(driver,
            "return window.__fb.fillField(arguments[0], arguments[1], arguments[2])",
            ["mobile number", "email", "reg_email", "phone", "contact",
             "البريد", "الهاتف"],
            email, 2)
    log.info(f"fill email: {r}")
    if not str(r).startswith("ok"):
        r2 = _js(driver,
                 "return window.__fb.fillByType(arguments[0], arguments[1])",
                 "email", email)
        log.info(f"fill email by type: {r2}")
        if not str(r2).startswith("ok"):
            return (False, f"email:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    # Confirm email (optional)
    r = _js(driver,
            "return window.__fb.fillField(arguments[0], arguments[1], null)",
            ["re-enter email", "confirm email", "re-enter",
             "reg_email_confirmation"],
            email)
    log.info(f"fill confirm (optional): {r}")
    time.sleep(random.uniform(0.2, 0.4))

    # Password
    r = _js(driver,
            "return window.__fb.fillByType(arguments[0], arguments[1])",
            "password", identity["password"])
    log.info(f"fill password: {r}")
    if not str(r).startswith("ok"):
        r2 = _js(driver,
                 "return window.__fb.fillField(arguments[0], arguments[1], null)",
                 ["password", "reg_passwd", "كلمة السر", "كلمة المرور"],
                 identity["password"])
        log.info(f"fill password fallback: {r2}")
        if not str(r2).startswith("ok"):
            return (False, f"password:{r}")
    time.sleep(random.uniform(0.3, 0.6))

    return (True, "ok")


def _wait_outcome(driver, orig_url: str, orig_body: str, timeout: float = 20.0) -> None:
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
        time.sleep(2.5)

        if _is_captcha(driver):
            result["status"] = "failed"
            result["reason"] = "captcha_after_submit"
            return result

        if "checkpoint" in driver.current_url.lower():
            result["status"] = "failed"
            result["reason"] = "checkpoint"
            return result

        body_low = _visible_text(driver)
        if any(p in body_low for p in (
            "welcome to facebook", "you're all set", "confirm your email",
            "we sent a code", "enter the code", "verify your email",
            "check your email", "confirm your account", "6-digit code",
            "we sent a code to")):
            result["status"] = "pending"
            result["reason"] = "email_verification_required"
            result["url"] = driver.current_url
            return result

        if any(p in body_low for p in (
            "couldn't create", "couldn’t create", "try again",
            "something went wrong", "an error occurred")):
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


def _summary(job: Job) -> str:
    return (f"🚀 <b>creating accounts</b>\n\n"
            f"progress: <b>{job.completed}</b> / <b>{job.total}</b>\n"
            f"✅ created: <b>{job.succeeded}</b>\n"
            f"⏳ pending: <b>{job.pending}</b>\n"
            f"❌ failed: <b>{job.failed}</b>")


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
    if st == "created":
        line = f"  ✅ <code>{email}</code> / pw <code>{esc(pw)}...</code>"
    elif st == "pending":
        reason = esc(r.get("reason", "?"))
        line = (f"  ⏳ <code>{email}</code> / pw <code>{esc(pw)}...</code> "
                f"({reason})")
    else:
        return f"  ❌ {esc(r.get('reason', 'unknown'))}"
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
    if job.results:
        lines += ["", "<b>samples (first 5):</b>"]
        for r in job.results[:5]:
            lines.append(_fmt(r))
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
            await _edit(job)
    await _final(job)


# ==========================================================================
# Tor
# ==========================================================================

def _tor_port_check(port: int) -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(("127.0.0.1", port))
    finally:
        s.close()


def _tor_test(port: int) -> str:
    try:
        _tor_port_check(port)
    except OSError as exc:
        return f"❌ tor port <code>{port}</code>: {esc(exc)}"
    try:
        r = subprocess.run(
            ["curl", "-sS", "--max-time", "15", "--socks5-hostname",
             f"127.0.0.1:{port}", "https://check.torproject.org/api/ip"],
            capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return f"❌ curl: {esc(r.stderr.strip()[:200])}"
        data = json.loads(r.stdout)
        ip = esc(data.get("IP", "?"))
        return (f"✅ tor active. exit IP: <code>{ip}</code>"
                if data.get("IsTor")
                else f"⚠️ proxy but not Tor. IP: <code>{ip}</code>")
    except Exception as exc:
        return f"❌ {esc(exc)}"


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
    "<code>/create N</code> — create 1..10 accounts\n"
    "<code>/status</code> — current job\n"
    "<code>/stop</code> — cancel\n"
    "<code>/config</code> — show config\n"
    "<code>/settor N</code> — tor port (default 9050)\n"
    "<code>/setfirefox PATH</code> — firefox binary\n"
    "<code>/setheadless on|off|auto</code>\n"
    "<code>/testtor</code> — tor exit IP\n"
    "<code>/help</code> — this message\n"
    "\n"
    "<b>Email:</b> neverla → mail.tm → mail.gw → guerrilla"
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
        f"• tor port: <code>{_config.tor_port}</code>\n"
        f"• firefox: <code>{esc(_config.firefox_binary or 'auto')}</code>\n"
        f"• headless: <code>{_config.headless}</code>",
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
    await m.answer(f"tor port → <code>{p}</code>", parse_mode=ParseMode.HTML)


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
    await m.answer("🛑 stopping...")


@router.message(Command("create"))
async def cmd_create(m: Message):
    global _active_job
    if _active_job is not None:
        await m.answer("⏳ job running. <code>/stop</code> first.",
                       parse_mode=ParseMode.HTML)
        return
    parts = (m.text or "").split()
    if len(parts) < 2:
        await m.answer(
            f"usage: <code>/create N</code> (1..{MAX_ACCOUNTS_PER_COMMAND})",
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
    try:
        await asyncio.to_thread(_tor_port_check, _config.tor_port)
    except OSError as exc:
        await m.answer(
            f"❌ tor port <code>{_config.tor_port}</code>: {esc(exc)}",
            parse_mode=ParseMode.HTML)
        return
    st = await m.answer(
        f"🚀 creating <b>{n}</b> account(s)...",
        parse_mode=ParseMode.HTML)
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


@router.message(F.text)
async def on_text(m: Message):
    t = (m.text or "").strip()
    if not t or t.startswith("/"):
        return
    await m.answer("use <code>/create N</code> or <code>/help</code>.",
                   parse_mode=ParseMode.HTML)


async def main() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token and len(sys.argv) > 1:
        token = sys.argv[1]
    if not token:
        print("TELEGRAM_BOT_TOKEN required", file=sys.stderr)
        return 2
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.message.outer_middleware(
        OperatorMW(os.environ.get("OPERATOR_CHAT_ID")))
    dp.include_router(router)
    log.info("fb_creator_bot starting | tor=%s | headless=%s",
             _config.tor_port, _config.headless)
    await dp.start_polling(bot)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
