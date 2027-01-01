import hashlib
import json
import os
import re
import smtplib
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid, parsedate_to_datetime
from html import escape, unescape
from html.parser import HTMLParser
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from playwright.sync_api import sync_playwright

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------
EMAIL_USER = os.environ.get("EMAIL_USER")
EMAIL_PASS = os.environ.get("EMAIL_PASS")
RECEIVER_EMAIL = os.environ.get("RECEIVER_EMAIL")

EPRICE_RSS_URL = "https://www.eprice.com.hk/news/rss.xml"
EPRICE_BOOTSTRAP_ALERT = os.environ.get("EPRICE_BOOTSTRAP_ALERT", "false").lower() == "true"
EPRICE_MAX_SAVED_GUIDS = 100
EPRICE_HTTP_TIMEOUT = 30
JETSO_RSS_URL = "https://www.jetsoclub.com/feeds/posts/default?alt=rss&max-results=40"
JETSOTODAY_RSS_URL = "https://www.jetsotoday.com/feed/"
JETSO_BATCH_SIZE = 4
JETSO_MAX_SAVED_GUIDS = 200
JETSO_ARTICLE_RETRIES = 3
JETSO_ARTICLE_DELAY_SECONDS = 1.25
JETSO_IMAGE_RETRIES = 2
JETSO_IMAGE_RETRY_DELAY_SECONDS = 1.5
JETSO_MAX_IMAGE_BYTES = 8 * 1024 * 1024
JETSO_MAX_ARTICLE_IMAGES = 20
JETSO_MAX_TOTAL_IMAGE_BYTES = 15 * 1024 * 1024
JETSOTODAY_MAX_ARTICLE_AGE_DAYS = 10
JETSOTODAY_SENT_TITLE_HISTORY_SIZE = 88

HKTVMALL_PRODUCTS = (
    {
        "key": "coca_cola_official",
        "label": "Coca-Cola 官方旗艦店產品",
        "url": "https://www.hktvmall.com/hktv/zh/main/%E5%8F%AF%E5%8F%A3%E5%8F%AF%E6%A8%82%E5%AE%98%E6%96%B9%E6%97%97%E8%89%A6%E5%BA%97/s/H1108001/%E8%B6%85%E7%B4%9A%E5%B7%BF%E5%A0%B4/%E8%B6%85%E7%B4%9A%E5%B8%82%E5%A0%B4/%E9%A3%B2%E5%93%81-%E5%8D%B3%E6%B2%96%E9%A3%B2%E5%93%81/%E6%B1%BD%E6%B0%B4/%E5%8E%9F%E7%AE%B1-%E7%BD%90%E8%A3%9D%E5%8F%AF%E5%8F%A3%E5%8F%AF%E6%A8%82%E6%B1%BD%E6%B0%B4-%E6%96%B0%E8%88%8A%E5%8C%85%E8%A3%9D%E9%9A%A8%E6%A9%9F%E7%99%BC%E9%80%81/p/H0888001_S_P10021200",
    },
    {
        "key": "coca_cola_24_pack",
        "label": "Coca-Cola 330ml x 24罐",
        "url": "https://www.hktvmall.com/hktv/zh/main/%E9%A6%99%E6%B8%AF%E7%B6%B2%E4%B8%8A%E8%97%A5%E5%A6%9D%E8%B6%85%E5%B8%82/s/B0961005/%E8%B6%85%E7%B4%9A%E5%B7%BF%E5%A0%B4/%E8%B6%85%E7%B4%9A%E5%B8%82%E5%A0%B4/%E9%A3%B2%E5%93%81-%E5%8D%B3%E6%B2%96%E9%A3%B2%E5%93%81/%E6%B1%BD%E6%B0%B4/%E5%8E%9F%E7%AE%B1-%E5%8F%AF%E5%8F%A3%E5%8F%AF%E6%A8%82%E7%BD%90%E8%A3%9D-330ml-x-24%E7%BD%90%E6%9C%80%E4%BD%B3%E4%BD%BF%E7%94%A8%E6%97%A5%E6%9C%9F202712/p/B0961005_S_4890008100309_24",
    },
)
HKTVMALL_PRICE_LIMIT = 79.00
HKTVMALL_HTTP_TIMEOUT = 45_000


def load_facebook_pages():
    """Read a deduplicated Facebook URL list from one environment variable.

    FB_PAGES accepts newline-separated or comma-separated URLs. A JSON array
    is accepted too.
    """
    configured = os.environ.get("FB_PAGES", "").strip()
    if configured:
        try:
            decoded = json.loads(configured)
            raw_values = [str(value) for value in decoded] if isinstance(decoded, list) else re.split(r"[\n,]", configured)
        except json.JSONDecodeError:
            raw_values = re.split(r"[\n,]", configured)
    else:
        raw_values = []

    pages = []
    seen = set()
    for value in raw_values:
        url = value.strip().rstrip("/")
        if not url:
            continue
        if not re.match(r"^https?://(?:www\.)?(?:m\.)?facebook\.com/", url, re.IGNORECASE):
            print(f"[CONFIG] Ignoring invalid Facebook URL: {url}", flush=True)
            continue
        key = url.casefold()
        if key not in seen:
            pages.append(url)
            seen.add(key)
    return pages


def load_facebook_skip_terms(page_url):
    """Read comma/newline-separated skip terms for one Facebook page.

    For https://www.facebook.com/aillynotes, the corresponding repository
    variable is FB_SKIP_TERMS_AILLYNOTES.
    """
    page_key = re.sub(r"[^A-Za-z0-9]+", "_", page_url.rstrip("/").rsplit("/", 1)[-1]).strip("_").upper()
    raw_value = os.environ.get(f"FB_SKIP_TERMS_{page_key}", "")
    try:
        decoded = json.loads(raw_value)
        raw_terms = decoded if isinstance(decoded, list) else re.split(r"[\n,]", raw_value)
    except json.JSONDecodeError:
        raw_terms = re.split(r"[\n,]", raw_value)
    return [str(term).strip() for term in raw_terms if str(term).strip()]


FB_PAGES = load_facebook_pages()

OWNDAYS_URL = "https://www.owndays.com/jp/en/products/SENICHI31?sku=6259"
OWNDAYS_ALERTS_DISABLED = os.environ.get("OWNDAYS_ALERTS_DISABLED", "false").lower() == "true"
STATE_FILE = "state.json"
HK_TZ = timezone(timedelta(hours=8))

BLOCK_MARKERS = (
    "captcha",
    "verify you are human",
    "access denied",
    "temporarily blocked",
    "unusual traffic",
    "security check",
    "please enable javascript",
)


# -----------------------------------------------------------------------------
# General utilities
# -----------------------------------------------------------------------------
def get_hk_time():
    """Return an unambiguous Hong Kong local timestamp (UTC+8)."""
    return datetime.now(HK_TZ).strftime("%Y-%m-%d %H:%M:%S HK")


def shorten(text, limit=240):
    """Normalize whitespace and return a readable, bounded diagnostic string."""
    return " ".join((text or "").split())[:limit]


def facebook_candidate_fingerprint(text):
    """Return a stable digest for a normalized Facebook candidate."""
    normalized = clean_facebook_post_text(text).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def compare_facebook_candidates(previous_text, candidate_text, recent_candidates=None):
    """Explain whether two renderings represent the same text-based post."""
    previous = clean_facebook_post_text(previous_text)
    candidate = clean_facebook_post_text(candidate_text)
    previous_folded = previous.casefold()
    candidate_folded = candidate.casefold()
    ratio = SequenceMatcher(None, previous_folded, candidate_folded).ratio() if previous_folded and candidate_folded else 0.0

    if not previous_folded:
        return False, "no previous candidate", ratio, False
    if previous_folded == candidate_folded:
        return True, "exact normalized match", ratio, False
    if previous_folded in candidate_folded or candidate_folded in previous_folded:
        return True, "one normalized candidate contains the other", ratio, False
    if len(previous_folded) >= 24 and len(candidate_folded) >= 24 and ratio >= 0.92:
        return True, f"high text similarity ({ratio:.3f})", ratio, False

    # A candidate that was already alerted is treated as a duplicate even if
    # Facebook temporarily rendered it differently between workflow runs.
    candidate_digest = facebook_candidate_fingerprint(candidate)
    for item in recent_candidates or []:
        if item.get("fingerprint") == candidate_digest and item.get("alerted"):
            return True, "candidate fingerprint was alerted previously", ratio, True
    return False, "candidate differs from saved post", ratio, False


def log_event(state, category, message):
    """Print a log entry and retain the latest 100 entries in state.json."""
    entry = f"[{get_hk_time()}] [{category}] {message}"
    print(entry, flush=True)
    state.setdefault("history", []).append(entry)
    state["history"] = state["history"][-100:]


def _send_message(message, subject):
    """Deliver one already-built message through Gmail SMTP."""
    if not (EMAIL_USER and EMAIL_PASS and RECEIVER_EMAIL):
        print("[EMAIL] Credentials are missing: check EMAIL_USER, EMAIL_PASS, RECEIVER_EMAIL.", flush=True)
        return False
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(EMAIL_USER, EMAIL_PASS)
            server.sendmail(EMAIL_USER, [RECEIVER_EMAIL], message.as_string())
        print(f"[EMAIL] Sent successfully to {RECEIVER_EMAIL}: {subject}", flush=True)
        return True
    except Exception as exc:
        print(f"[EMAIL] FAILED: {type(exc).__name__}: {exc}", flush=True)
        return False


def _message_headers(message, subject):
    """Apply common alert headers to a MIME message."""
    sender = EMAIL_USER or "alert-monitor@example.invalid"
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message["X-Alert-Monitor"] = "github-actions"
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = RECEIVER_EMAIL


def send_email(subject, body):
    """Send a UTF-8 plain-text Gmail alert."""
    message = MIMEMultipart()
    _message_headers(message, subject)
    message.attach(MIMEText(body, "plain", "utf-8"))
    return _send_message(message, subject)


def send_html_email(subject, text_body, html_body, inline_images=None):
    """Send text/HTML email with downloaded images rendered inline."""
    message = MIMEMultipart("related")
    _message_headers(message, subject)
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(text_body, "plain", "utf-8"))
    alternative.attach(MIMEText(html_body, "html", "utf-8"))
    message.attach(alternative)
    for cid, image_data, image_subtype in inline_images or []:
        image = MIMEImage(image_data, _subtype=image_subtype or "jpeg")
        image.add_header("Content-ID", f"<{cid}>")
        image.add_header("Content-Disposition", "inline")
        message.attach(image)
    return _send_message(message, subject)


def load_state():
    """Load state.json and initialize active monitor state."""
    default_state = {
        "system": {
            "last_run": "",
            "last_completed": "",
            "total_runs": 0,
            "timezone": "Asia/Hong_Kong (UTC+8)",
        },
        "monitors": {
            "owndays": {},
            "fb": {},
            "eprice": {},
        },
        "history": [],
    }

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        state = default_state

    state.setdefault("system", {})
    state.setdefault("monitors", {})
    state.setdefault("history", [])
    state["monitors"].setdefault("owndays", {})
    state["monitors"].setdefault("fb", {})
    state["monitors"].setdefault("eprice", {})
    state["monitors"].setdefault("hktvmall", {})
    state["monitors"].setdefault("jetsoclub", {})
    state["monitors"].setdefault("jetsotoday", {})
    state["system"].setdefault("total_runs", 0)
    state["system"]["timezone"] = "Asia/Hong_Kong (UTC+8)"
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, ensure_ascii=False, indent=2)


def update_fetch_details(monitor, response, page, visible_text, url):
    """Store human-readable diagnostics after a page read."""
    monitor["fetch"] = {
        "when": get_hk_time(),
        "url": url,
        "http_status": response.status if response else None,
        "page_title": shorten(page.title(), 160),
        "visible_text_length": len(visible_text),
        "visible_text_sample": shorten(visible_text, 260),
    }


def page_looks_blocked(page, visible_text):
    """Identify access-check pages conservatively without attempting to bypass them."""
    lower_text = (visible_text or "").lower()
    if any(marker in lower_text for marker in BLOCK_MARKERS):
        return True

    try:
        challenge = page.locator(
            "iframe[src*='captcha'], iframe[title*='challenge' i], "
            "input[name='cf-turnstile-response'], [id*='captcha' i]"
        )
        return challenge.count() > 0
    except Exception:
        return False


# -----------------------------------------------------------------------------
# Owndays: exact cart-add button availability monitor
# -----------------------------------------------------------------------------
def check_owndays(page, state):
    """Alert when form#cart-add button is enabled and not marked Out Of Stock Online."""
    monitor = state["monitors"]["owndays"]
    monitor.setdefault("in_stock", False)
    monitor.setdefault("count", 0)
    monitor.setdefault("status", "Initializing")
    monitor.pop("stock_phrase_found", None)  # Old phrase-only monitor field.
    monitor["last_check"] = get_hk_time()
    if OWNDAYS_ALERTS_DISABLED:
        monitor["status"] = "DISABLED: Owndays notifications disabled by OWNDAYS_ALERTS_DISABLED"
        log_event(state, "OWNDAYS", monitor["status"])
        return state

    try:
        response = page.goto(OWNDAYS_URL, timeout=45000, wait_until="domcontentloaded")
        # Wait for the monitored element rather than a fixed multi-second delay.
        try:
            page.locator("form#cart-add button").first.wait_for(state="attached", timeout=12000)
        except Exception:
            pass  # The later verification records a clear UNVERIFIED state.
        visible_text = page.locator("body").inner_text(timeout=12000)
        normalized_text = shorten(visible_text, 100000)
        update_fetch_details(monitor, response, page, normalized_text, OWNDAYS_URL)

        if page_looks_blocked(page, normalized_text):
            monitor["status"] = "BLOCKED: Owndays showed a CAPTCHA/access check; prior stock state preserved"
            log_event(state, "OWNDAYS", monitor["status"])
            return state

        if len(normalized_text) < 100:
            monitor["status"] = "UNVERIFIED: Too little visible text; prior stock state preserved"
            log_event(state, "OWNDAYS", monitor["status"])
            return state

        cart_button = page.locator("form#cart-add button").first
        if cart_button.count() == 0:
            monitor["cart_button"] = {"found": False, "selector": "form#cart-add button"}
            monitor["status"] = "UNVERIFIED: form#cart-add button was not found; prior stock state preserved"
            log_event(state, "OWNDAYS", monitor["status"])
            return state

        button_text = shorten(cart_button.inner_text(timeout=10000), 160)
        is_disabled = cart_button.is_disabled(timeout=10000)
        monitor["cart_button"] = {
            "found": True,
            "text": button_text,
            "disabled": is_disabled,
            "selector": "form#cart-add button",
        }
        monitor["stock_evidence"] = button_text

        # Exact requested condition: unavailable if disabled OR text is Out Of Stock Online.
        is_out_of_stock = is_disabled or button_text.casefold() == "out of stock online"
        if is_out_of_stock:
            monitor["in_stock"] = False
            monitor["count"] = 0
            monitor["status"] = "OK: Fetch succeeded; cart-add button is unavailable / Out Of Stock Online"
            log_event(
                state,
                "OWNDAYS",
                f"Fetch OK (HTTP {monitor['fetch']['http_status']}); cart button text='{button_text}', disabled={is_disabled}.",
            )
            return state

        log_event(
            state,
            "OWNDAYS",
            f"Fetch OK (HTTP {monitor['fetch']['http_status']}); cart button text='{button_text}', disabled={is_disabled}; availability condition met.",
        )

        if not monitor["in_stock"]:
            success = send_email(
                "[ALERT] Owndays Item Appears Available (1/5)",
                "The requested Owndays cart button condition indicates availability.\n\n"
                f"Product: {OWNDAYS_URL}\n"
                f"Button selector: form#cart-add button\n"
                f"Button text: {button_text}\n"
                f"Button disabled: {is_disabled}\n"
                f"Page title: {monitor['fetch']['page_title']}\n\n"
                f"Checked: {get_hk_time()}",
            )
            if success:
                monitor["in_stock"] = True
                monitor["count"] = 1
                monitor["status"] = "ALERTING: Cart button indicates availability; email 1/5 sent"
                log_event(state, "OWNDAYS", "Availability alert email 1/5 sent.")
            else:
                monitor["status"] = "EMAIL FAILED: Availability condition detected; will retry next run"
                log_event(state, "OWNDAYS", "Availability condition detected but email failed; state not advanced.")

        elif monitor["count"] < 5:
            reminder_number = monitor["count"] + 1
            success = send_email(
                f"[REMINDER] Owndays Item Appears Available ({reminder_number}/5)",
                "The requested Owndays cart button condition still indicates availability.\n\n"
                f"Product: {OWNDAYS_URL}\n"
                f"Button text: {button_text}\n"
                f"Button disabled: {is_disabled}\n\n"
                f"Checked: {get_hk_time()}",
            )
            if success:
                monitor["count"] = reminder_number
                monitor["status"] = f"ALERTING: Availability persists; email {reminder_number}/5 sent"
                log_event(state, "OWNDAYS", f"Availability reminder email {reminder_number}/5 sent.")
            else:
                monitor["status"] = "EMAIL FAILED: Availability persists; will retry current reminder"
                log_event(state, "OWNDAYS", "Availability reminder email failed; counter not advanced.")

        else:
            monitor["status"] = "PAUSED: Availability persists; 5/5 email reminders already sent"
            log_event(state, "OWNDAYS", "Availability remains positive; reminder cap reached.")

    except Exception as exc:
        monitor["status"] = f"ERROR: Owndays fetch/check failed; prior state preserved ({str(exc)[:120]})"
        log_event(state, "OWNDAYS", monitor["status"])

    return state


# -----------------------------------------------------------------------------
# HKTVmall: alert once when the monitored product drops below the price limit
# -----------------------------------------------------------------------------
def check_hktvmall_price(page, state):
    """Read both monitored HKTVmall products and alert below the price limit."""
    monitor = state["monitors"]["hktvmall"]
    monitor.setdefault("status", "Initializing")
    monitor["last_check"] = get_hk_time()
    product_states = monitor.setdefault("products", {})
    results = []

    for product in HKTVMALL_PRODUCTS:
        key = product["key"]
        label = product["label"]
        url = product["url"]
        product_monitor = product_states.setdefault(key, {})
        if "below_threshold" not in product_monitor:
            # Preserve the old single-product state during the one-time migration.
            product_monitor["below_threshold"] = bool(
                key == HKTVMALL_PRODUCTS[0]["key"] and monitor.get("below_threshold", False)
            )
        product_monitor.setdefault("status", "Initializing")
        product_monitor["last_check"] = monitor["last_check"]

        try:
            response = page.goto(url, timeout=HKTVMALL_HTTP_TIMEOUT, wait_until="domcontentloaded")
            page.locator("body").wait_for(state="visible", timeout=15000)
            visible_text = page.locator("body").inner_text(timeout=15000)
            normalized_text = shorten(visible_text, 100000)
            update_fetch_details(product_monitor, response, page, normalized_text, url)

            if page_looks_blocked(page, normalized_text):
                product_monitor["status"] = "BLOCKED: HKTVmall showed a CAPTCHA/access check; prior price state preserved"
                results.append(f"{label}: blocked")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
                continue

            price_matches = []
            try:
                display_price = page.locator("#kaDisplayPrice").get_attribute("value")
                if display_price:
                    price_matches = re.findall(
                        r"([0-9]+(?:,[0-9]{3})*(?:\.\d{1,2})?)",
                        display_price,
                    )
            except Exception:
                price_matches = []

            # HKTVmall currently exposes the effective sale price through the
            # hidden kaDisplayPrice field. Keep a text fallback for layout
            # changes, but avoid the old HKTV-prefixed-only pattern because the
            # visible page now renders prices as "$ 79.50" / "$ 79.90".
            if not price_matches:
                price_matches = re.findall(
                    r"(?:HKTV\s*跟貼價|HKTV\s*[＄$]|[＄$])\s*([0-9]+(?:,[0-9]{3})*(?:\.\d{1,2})?)",
                    normalized_text,
                    flags=re.IGNORECASE,
                )
            if not price_matches:
                product_monitor["status"] = "UNVERIFIED: HKTVmall price was not found; prior price state preserved"
                results.append(f"{label}: price unverified")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
                continue

            price = float(price_matches[0].replace(",", ""))
            below_threshold = price < HKTVMALL_PRICE_LIMIT
            product_monitor["last_price_hkd"] = price
            product_monitor["price_limit_hkd"] = HKTVMALL_PRICE_LIMIT

            if not below_threshold:
                product_monitor["below_threshold"] = False
                product_monitor["status"] = (
                    f"OK: HKTVmall price HK${price:.2f}; threshold is below "
                    f"HK${HKTVMALL_PRICE_LIMIT:.2f}"
                )
                results.append(f"{label}: HK${price:.2f} (not below threshold)")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
                continue

            if product_monitor["below_threshold"]:
                product_monitor["status"] = (
                    f"OK: HKTVmall price remains below threshold at HK${price:.2f}; "
                    "alert already sent"
                )
                results.append(f"{label}: HK${price:.2f} (already alerted)")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
                continue

            success = send_email(
                f"[ALERT] HKTVmall {label} below HK${HKTVMALL_PRICE_LIMIT:.2f}",
                f"The monitored HKTVmall product is below your price threshold.\n\n"
                f"Product: {label}\n"
                f"Link: {url}\n"
                f"Current price: HK${price:.2f}\n"
                f"Alert threshold: below HK${HKTVMALL_PRICE_LIMIT:.2f}\n\n"
                f"Checked: {get_hk_time()}",
            )
            if success:
                product_monitor["below_threshold"] = True
                product_monitor["status"] = f"ALERTING: HKTVmall price HK${price:.2f} is below threshold; email sent"
                results.append(f"{label}: HK${price:.2f} (alert sent)")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
            else:
                product_monitor["status"] = f"EMAIL FAILED: HKTVmall price HK${price:.2f} is below threshold; will retry"
                results.append(f"{label}: email failed")
                log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")
        except Exception as exc:
            product_monitor["status"] = (
                f"ERROR: HKTVmall fetch/check failed; prior price state preserved "
                f"({str(exc)[:120]})"
            )
            results.append(f"{label}: error")
            log_event(state, "HKTVMALL", f"{label}: {product_monitor['status']}")

    monitor["status"] = " | ".join(results) if results else "No HKTVmall products checked"
    return state


# -----------------------------------------------------------------------------
# Facebook: compare clean post content and email once per new post
# -----------------------------------------------------------------------------
FACEBOOK_INTERFACE_MARKERS = (
    "facebook",
    "log in",
    "create new account",
    "all reactions",
    "view more comments",
    "view more replies",
)

FACEBOOK_INTERFACE_ONLY = {
    "home",
    "menu",
    "like",
    "comment",
    "share",
}


def clean_facebook_post_text(raw_text):
    """Remove Facebook's dynamic interface/reaction text from candidate content."""
    text = raw_text.replace("See more", "").replace("See More", "")
    text = re.sub(r"All reactions:.*", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"\bLike\s+Comment(?:\s+Share)?\b.*", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"\bView more(?: comments| replies)?\b.*", "", text, flags=re.IGNORECASE | re.DOTALL)
    return shorten(text, 900)


def is_clean_facebook_candidate(text):
    """Accept only meaningful post-body candidates, never generic Facebook UI text."""
    normalized = shorten(text, 900)
    lowered = normalized.casefold()
    if len(normalized) < 5:
        return False
    if any(marker in lowered for marker in FACEBOOK_INTERFACE_MARKERS):
        return False
    if lowered in FACEBOOK_INTERFACE_ONLY:
        return False
    if re.fullmatch(r"(?:\d+\s*)?(?:m|h|d|w|y|mins?|hours?|days?|weeks?)\s*·?", lowered):
        return False
    return True


def combine_facebook_blocks(blocks, page_identifier=""):
    """Keep post-body blocks in DOM order while removing nested/duplicate text."""
    page_identifier = page_identifier.casefold()
    kept = []
    for block in blocks:
        candidate = clean_facebook_post_text(block)
        if not is_clean_facebook_candidate(candidate):
            continue
        if page_identifier and candidate.casefold() == page_identifier:
            continue

        # Facebook frequently emits both a parent div and a nested div with the
        # same text. Keep the most complete version exactly once.
        if any(candidate == existing or candidate in existing for existing in kept):
            continue
        kept = [existing for existing in kept if existing not in candidate]
        kept.append(candidate)

    return shorten(" ".join(kept), 900)


def facebook_post_is_unchanged(previous_text, candidate_text):
    """Treat a cleaner rendering of the saved post as unchanged, not as a new post."""
    previous = clean_facebook_post_text(previous_text).casefold()
    candidate = clean_facebook_post_text(candidate_text).casefold()
    return bool(previous and candidate and (previous == candidate or previous in candidate or candidate in previous))


def extract_facebook_post_text(page, page_url):
    """Read the first clean, post-scoped text candidate across Facebook layouts."""
    diagnostics = {}
    page_identifier = page_url.rstrip("/").rsplit("/", 1)[-1]
    sources = [
        (
            "data-ad-comet-preview",
            page.locator("div[data-ad-comet-preview='message'] :is(div, span)[dir='auto']"),
        ),
        (
            "data-ad-preview",
            page.locator("div[data-ad-preview='message'] :is(div, span)[dir='auto']"),
        ),
    ]

    # A generic role=article fallback is intentionally unsafe: Facebook uses
    # that role for individual comments and replies as well as posts. The
    # previous article_2 fallback therefore mistook the commenter “San Lee”
    # for a new page post. Only explicit message containers may trigger an
    # alert; a missing message container remains an UNVERIFIED result.
    diagnostics["article_fallback"] = "disabled: comments/replies can also be articles"

    for source_name, locator in sources:
        try:
            block_count = locator.count()
            diagnostics[source_name] = block_count
            if block_count == 0:
                continue
            combined = combine_facebook_blocks(locator.all_inner_texts(), page_identifier)
            if is_clean_facebook_candidate(combined):
                return combined, source_name, diagnostics
        except Exception as exc:
            diagnostics[source_name] = f"read error: {type(exc).__name__}"

    return "", "", diagnostics


def wait_for_facebook_post_text(page, page_url, attempts=5, interval_ms=3000):
    """Allow the delayed public Facebook feed to replace the profile shell."""
    last_diagnostics = {}
    for attempt in range(1, attempts + 1):
        final_text, source, diagnostics = extract_facebook_post_text(page, page_url)
        diagnostics["attempt"] = attempt
        diagnostics["max_attempts"] = attempts
        if final_text:
            return final_text, source, diagnostics
        last_diagnostics = diagnostics
        if attempt < attempts:
            page.wait_for_timeout(interval_ms)
    return "", "", last_diagnostics


def check_facebook(page, url, state):
    base_url = url.rstrip("/")
    monitors = state["monitors"].setdefault("fb", {})
    monitor = monitors.setdefault(
        url,
        {"status": "Initializing", "last_post_text": "", "last_check": ""},
    )
    monitor.pop("id", None)  # Remove retired photo-ID tracking data.
    monitor.setdefault("candidate_history", [])
    monitor.setdefault("comparison", {})
    monitor["last_check"] = get_hk_time()

    try:
        response = page.goto(base_url, timeout=45000, wait_until="domcontentloaded")
        page.locator("body").wait_for(state="visible", timeout=15000)

        # Facebook often returns the public profile shell first and hydrates the
        # feed afterwards. Retry extraction for a bounded 12 seconds rather
        # than accepting that first shell as the final page state.
        initial_visible_text = page.locator("body").inner_text(timeout=15000)
        if page_looks_blocked(page, initial_visible_text):
            update_fetch_details(monitor, response, page, initial_visible_text, base_url)
            monitor["status"] = "BLOCKED: Facebook showed a CAPTCHA/access check; prior post state preserved"
            log_event(state, "FACEBOOK", f"Access check detected for {base_url}.")
            return state

        final_text, extraction_source, extraction_diagnostics = wait_for_facebook_post_text(
            page, base_url
        )
        visible_text = page.locator("body").inner_text(timeout=15000)
        update_fetch_details(monitor, response, page, visible_text, base_url)
        monitor["extraction"] = {
            "source": extraction_source or "none",
            "selector_counts": extraction_diagnostics,
        }
        monitor["candidate_post_text"] = final_text
        if not final_text:
            monitor["status"] = "UNVERIFIED: No clean post-body text found across Facebook layout selectors; prior post state preserved"
            log_event(
                state,
                "FACEBOOK",
                f"No clean latest-post text found for {base_url}; selector counts: {extraction_diagnostics}",
            )
            return state

        skip_terms = load_facebook_skip_terms(base_url)
        monitor["skip_terms"] = skip_terms
        matched_skip_terms = [
            term for term in skip_terms if term.casefold() in final_text.casefold()
        ]
        if matched_skip_terms:
            # Record the skipped post as seen so the same unwanted post is not
            # reconsidered and logged on every subsequent workflow run.
            skipped_fingerprint = facebook_candidate_fingerprint(final_text)
            monitor["last_post_text"] = final_text
            monitor["candidate_history"].append(
                {
                    "observed_at": get_hk_time(),
                    "fingerprint": skipped_fingerprint,
                    "candidate": shorten(final_text, 300),
                    "alerted": True,
                    "comparison_reason": "skipped by configured term",
                }
            )
            monitor["candidate_history"] = monitor["candidate_history"][-20:]
            monitor["status"] = f"SKIPPED: matched Facebook term(s): {matched_skip_terms}"
            log_event(
                state,
                "FACEBOOK",
                f"Skipped alert for {base_url}; matched configured term(s): {matched_skip_terms}",
            )
            return state

        previous_text = monitor.get("last_post_text", "")
        previous_fingerprint = facebook_candidate_fingerprint(previous_text) if previous_text else ""
        candidate_fingerprint = facebook_candidate_fingerprint(final_text)
        unchanged, comparison_reason, similarity, previously_alerted = compare_facebook_candidates(
            previous_text,
            final_text,
            monitor.get("candidate_history", []),
        )
        monitor["comparison"] = {
            "checked_at": get_hk_time(),
            "decision": "duplicate_or_unchanged" if unchanged else "candidate_changed",
            "reason": comparison_reason,
            "similarity": round(similarity, 3),
            "previous_fingerprint": previous_fingerprint,
            "candidate_fingerprint": candidate_fingerprint,
            "previous_candidate": shorten(previous_text, 300),
            "latest_candidate": shorten(final_text, 300),
            "previously_alerted": previously_alerted,
        }
        monitor["candidate_history"].append(
            {
                "observed_at": get_hk_time(),
                "fingerprint": candidate_fingerprint,
                "candidate": shorten(final_text, 300),
                "alerted": False,
                "comparison_reason": comparison_reason,
            }
        )
        monitor["candidate_history"] = monitor["candidate_history"][-20:]

        if unchanged:
            monitor["status"] = "OK: Latest post unchanged; no email required"
            log_event(
                state,
                "FACEBOOK",
                f"Duplicate suppressed for {base_url}; reason={comparison_reason}; "
                f"previous={shorten(previous_text, 160)!r}; latest={shorten(final_text, 160)!r}",
            )
            return state

        page_name = base_url.rsplit("/", 1)[-1]
        success = send_email(
            f"[NEW FB POST] {page_name}",
            f"New Facebook post detected.\n\n"
            f"Page: {base_url}\n\n"
            f"Content:\n{final_text}\n\n"
            f"Checked: {get_hk_time()}",
        )
        if success:
            # Write new content only after email succeeds; failed sends retry next run.
            monitor["last_post_text"] = final_text
            for item in reversed(monitor["candidate_history"]):
                if item["fingerprint"] == candidate_fingerprint:
                    item["alerted"] = True
                    break
            monitor["status"] = f"NOTIFIED ONCE: {shorten(final_text, 60)}"
            log_event(
                state,
                "FACEBOOK",
                f"New-post email sent for {base_url}; previous={shorten(previous_text, 160)!r}; "
                f"latest={shorten(final_text, 160)!r}; fingerprint={candidate_fingerprint}",
            )
        else:
            monitor["status"] = "EMAIL FAILED: New post detected; will retry next run"
            log_event(state, "FACEBOOK", f"New post detected but email failed for {base_url}.")

    except Exception as exc:
        monitor["status"] = f"ERROR: Facebook fetch/check failed; prior post state preserved ({str(exc)[:120]})"
        log_event(state, "FACEBOOK", monitor["status"])

    return state


# -----------------------------------------------------------------------------
# Main execution
# -----------------------------------------------------------------------------
def main():
    if os.environ.get("STOP_ALERTS", "false").lower() == "true":
        print("[SYSTEM] STOP_ALERTS=true. Monitoring cycle intentionally skipped.", flush=True)
        return

    state = load_state()
    if FB_PAGES:
        log_event(state, "CONFIG", f"Loaded {len(FB_PAGES)} Facebook page(s).")
    else:
        log_event(state, "CONFIG", "No valid Facebook pages configured; Facebook checks skipped.")
    state["system"]["last_run"] = get_hk_time()
    state["system"]["total_runs"] += 1
    log_event(state, "SYSTEM", f"Monitoring cycle {state['system']['total_runs']} started.")

    state = check_eprice_rss(state)
    state = check_jetsoclub(state)
    state = check_jetsotoday(state)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 1000},
                locale="en-US",
            )

            # Images, media, and fonts are not needed for text/button checks.
            # Blocking them reduces transfer and startup time without changing
            # the monitored DOM conditions.
            context.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in {"image", "media", "font"}
                else route.continue_(),
            )

            owndays_page = context.new_page()
            hktvmall_page = context.new_page()
            facebook_page = context.new_page()
            state = check_hktvmall_price(hktvmall_page, state)
            state = check_owndays(owndays_page, state)
            for facebook_url in FB_PAGES:
                state = check_facebook(facebook_page, facebook_url, state)

            context.close()
            browser.close()

    except Exception as exc:
        log_event(state, "SYSTEM", f"Global browser failure: {type(exc).__name__}: {str(exc)[:180]}")

    state["system"]["last_completed"] = get_hk_time()
    log_event(state, "SYSTEM", "Monitoring cycle complete.")
    save_state(state)

    # Full state may contain Facebook post text and diagnostics. Keep it out of
    # GitHub Actions logs by default; enable explicitly for private debugging.
    if os.environ.get("PRINT_STATE_REPORT", "false").lower() == "true":
        print("\n--- FINAL STATE REPORT (state.json) ---", flush=True)
        print(json.dumps(state, ensure_ascii=False, indent=2), flush=True)
        print("--- END STATE REPORT ---\n", flush=True)



# -----------------------------------------------------------------------------
# ePrice: RSS detection plus full article retrieval
# -----------------------------------------------------------------------------
class ArticleTextParser(HTMLParser):
    """Extract readable text from an ePrice article body without third-party packages."""

    BLOCK_TAGS = {
        "address", "article", "blockquote", "br", "dd", "div", "dl", "dt",
        "h1", "h2", "h3", "h4", "h5", "h6", "li", "ol", "p", "pre",
        "section", "table", "td", "th", "tr", "ul",
    }
    IGNORED_TAGS = {"script", "style", "noscript", "svg"}

    def __init__(self, prefer_itemprop=True):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.depth = 0
        self.target_depth = None
        self.ignored_depth = 0
        self.prefer_itemprop = prefer_itemprop

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        attrs = dict(attrs)
        self.depth += 1
        if tag in self.IGNORED_TAGS:
            self.ignored_depth += 1
            return
        if attrs.get("itemprop", "").casefold() == "articlebody":
            # Prefer the precise articleBody element even when it is nested
            # inside a larger <article> card containing author/navigation text.
            self.target_depth = self.depth
        elif self.target_depth is None and not self.prefer_itemprop and tag == "article":
            self.target_depth = self.depth
        if self.target_depth is not None and self.ignored_depth == 0 and tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag.casefold() == "br" and self.target_depth is not None:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag in self.IGNORED_TAGS and self.ignored_depth:
            self.ignored_depth -= 1
        if self.target_depth is not None and self.ignored_depth == 0 and tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        self.depth = max(0, self.depth - 1)
        if self.target_depth is not None and self.depth < self.target_depth:
            self.target_depth = None

    def handle_data(self, data):
        if self.target_depth is not None and self.ignored_depth == 0:
            self.parts.append(data)


def clean_article_text(raw_text):
    """Normalize article HTML text while preserving paragraph breaks."""
    text = unescape(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in text.split("\n"):
        line = " ".join(raw_line.split())
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    return "\n".join(lines).strip()


def html_to_text(raw_html):
    """Convert a small HTML fragment such as RSS CDATA to readable text."""
    parser = ArticleTextParser(prefer_itemprop=False)
    try:
        parser.feed(raw_html or "")
        parser.close()
        text = "".join(parser.parts)
        if text.strip():
            return clean_article_text(text)
    except Exception:
        pass

    # RSS descriptions are generally simple HTML. This fallback prevents a
    # malformed inline tag from destroying an otherwise useful notification.
    return clean_article_text(re.sub(r"<[^>]+>", " ", raw_html or ""))


def eprice_http_get(url, headers=None):
    """Fetch a URL with a polite, identifiable, bounded request."""
    # RSS and lazy-image attributes can contain an invisible BOM/control
    # character; urllib rejects those characters before making the request.
    url = re.sub(r"[\x00-\x1f\x7f\ufeff]", "", str(url)).strip()
    # urllib requires an ASCII request target. Percent-encode Unicode in the
    # path/query while preserving existing URL delimiters and percent escapes.
    # This covers image URLs such as .../20170901-Beauté-Season.jpg.
    parts = urlsplit(url)
    url = urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            quote(parts.path, safe="/%:@-._~!$&'()*+,;=%"),
            quote(parts.query, safe="=&/%:@-._~!$'()*+,;?%"),
            parts.fragment,
        )
    )
    request_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; ePriceMonitor/1.0; +https://github.com/)",
        "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
    }
    request_headers.update(headers or {})
    request = Request(url, headers=request_headers)
    with urlopen(request, timeout=EPRICE_HTTP_TIMEOUT) as response:
        return response.status, response.headers, response.read()


def xml_child_text(element, name):
    """Read an RSS child while tolerating XML namespaces."""
    for child in list(element):
        if child.tag.rsplit("}", 1)[-1].casefold() == name.casefold():
            return "".join(child.itertext()).strip()
    return ""


def parse_eprice_rss(payload):
    """Parse the official ePrice RSS feed into newest-first item dictionaries."""
    root = ET.fromstring(payload)
    items = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1].casefold() != "item":
            continue
        title = html_to_text(xml_child_text(item, "title"))
        link = xml_child_text(item, "link")
        guid = xml_child_text(item, "guid") or link
        summary = html_to_text(xml_child_text(item, "description"))
        pub_date = xml_child_text(item, "pubDate")
        enclosure_url = ""
        for child in list(item):
            if child.tag.rsplit("}", 1)[-1].casefold() == "enclosure":
                enclosure_url = child.attrib.get("url", "")
                break
        if guid and link and title:
            items.append(
                {
                    "guid": guid.strip(),
                    "title": title,
                    "link": link.strip(),
                    "summary": summary,
                    "pub_date": pub_date.strip(),
                    "image_url": enclosure_url,
                }
            )
    return items


def fetch_eprice_article(item):
    """Fetch and extract the full article body, including the RSS introduction."""
    status, headers, payload = eprice_http_get(item["link"])
    if status != 200:
        raise RuntimeError(f"article HTTP status {status}")

    html = payload.decode("utf-8", errors="replace")
    article_body = ""
    # The live ePrice page marks the article body with itemprop=articleBody.
    # Extract that section before parsing so a malformed/unclosed surrounding
    # card cannot pull in the site's "latest news" footer.
    body_match = re.search(
        r"<(?P<tag>section|article|div)\b[^>]*\bitemprop\s*=\s*['\"]articleBody['\"][^>]*>",
        html,
        flags=re.IGNORECASE,
    )
    if body_match:
        closing_tag = body_match.group("tag")
        end_match = re.search(rf"</{closing_tag}\s*>", html[body_match.end():], flags=re.IGNORECASE)
        fragment = html[body_match.end(): body_match.end() + end_match.start()] if end_match else html[body_match.end():]
        article_body = html_to_text(f"<article>{fragment}</article>")

    if not article_body:
        parser = ArticleTextParser(prefer_itemprop=True)
        parser.feed(html)
        parser.close()
        article_body = clean_article_text("".join(parser.parts))
    summary = clean_article_text(item.get("summary", ""))

    if article_body and summary:
        body_folded = " ".join(article_body.casefold().split())
        summary_folded = " ".join(summary.casefold().split())
        if summary_folded in body_folded:
            full_text = article_body
        else:
            full_text = f"{summary}\n\n{article_body}"
    else:
        full_text = article_body or summary

    if not full_text:
        raise RuntimeError("article body and RSS description were both empty")
    return full_text, headers.get("Content-Type", "")


def format_eprice_posted(item):
    """Preserve the feed timestamp and add a normalized timestamp when possible."""
    raw = item.get("pub_date", "") or "Unavailable"
    try:
        parsed = parsedate_to_datetime(raw)
        return f"{raw} ({parsed.astimezone(HK_TZ).strftime('%Y-%m-%d %H:%M:%S HK')})"
    except (TypeError, ValueError, OverflowError):
        return raw


def build_eprice_email(item, full_text, fetch_note=""):
    """Build the full-article ePrice email body."""
    lines = [
        f"Article: {item['link']}",
        "",
        full_text,
        "",
        f"posted: {format_eprice_posted(item)}",
        f"Checked: {get_hk_time()}",
    ]
    if fetch_note:
        lines.extend(["", fetch_note])
    return "\n".join(lines)


def parse_jetsoclub_feed(payload):
    """Parse Blogger RSS/Atom entries into newest-first title/link records."""
    root = ET.fromstring(payload)
    items = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1].casefold() not in {"item", "entry"}:
            continue
        values = {}
        links = []
        alternate_links = []
        for child in list(element):
            child_name = child.tag.rsplit("}", 1)[-1].casefold()
            if child_name in {"title", "guid", "id", "pubdate", "published", "updated", "description", "summary", "content"}:
                values[child_name] = "".join(child.itertext()).strip()
            elif child_name == "link":
                href = child.attrib.get("href", "").strip()
                text = (child.text or "").strip()
                if href:
                    links.append(href)
                    if child.attrib.get("rel", "").casefold() == "alternate":
                        alternate_links.append(href)
                elif text:
                    links.append(text)
        title = clean_article_text(values.get("title", ""))
        link = urljoin("https://www.jetsoclub.com/", (alternate_links or links)[0]) if (alternate_links or links) else ""
        if link.startswith("http://www.jetsoclub.com/"):
            link = "https://" + link[len("http://"):]
        guid = values.get("guid") or values.get("id") or link
        published = values.get("pubdate") or values.get("published") or values.get("updated") or ""
        summary = clean_jetsoclub_article_text(
            values.get("description") or values.get("summary") or values.get("content") or "",
            title,
        )
        if title and link and guid:
            items.append({"guid": guid, "title": title, "link": link, "published": published, "summary": summary[:5000]})
    return items


def canonical_jetsotoday_id(value):
    """Return a stable identity for a JetsoToday article or URL."""
    raw = re.sub(r"[\x00-\x1f\x7f\ufeff]", "", str(value or "")).strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.netloc:
        return raw
    scheme = (parts.scheme or "https").casefold()
    netloc = parts.netloc.casefold()
    path = parts.path.rstrip("/") or "/"
    # Fragments never identify a different WordPress article.
    return f"{scheme}://{netloc}{path}{('?' + parts.query) if parts.query else ''}"


def normalize_jetsotoday_title(value):
    """Create a stable comparison key for duplicate JetsoToday titles."""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(normalized.casefold().split())


def log_jetsotoday_sent_title_history(state, monitor, context=""):
    """Log the complete rolling sent-title history for operational visibility."""
    titles = [str(title).strip() for title in monitor.get("sent_titles", []) if str(title).strip()]
    label = f" ({context})" if context else ""
    log_event(
        state,
        "JETSOTODAY",
        f"Sent-title history{label}: {len(titles)}/{JETSOTODAY_SENT_TITLE_HISTORY_SIZE} stored",
    )
    if not titles:
        log_event(state, "JETSOTODAY", "0. (empty)")
        return
    for index, title in enumerate(titles, start=1):
        clean_title = title.replace(chr(10), " ").replace(chr(13), " ")
        log_event(state, "JETSOTODAY", f"{index}. {clean_title}")


def parse_jetsotoday_feed(payload):
    """Parse JetsoToday WordPress RSS entries into newest-first records."""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    payload = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", payload)
    # Some WordPress feed descriptions contain a bare '&' outside CDATA. Do
    # not alter CDATA article text; repair only XML markup/text where a bare
    # ampersand makes ElementTree reject the entire feed.
    chunks = re.split(r"(<!\[CDATA\[.*?\]\]>)", payload, flags=re.DOTALL | re.IGNORECASE)
    valid_entity = re.compile(r"&(?!#\d+;|#x[0-9a-fA-F]+;|amp;|lt;|gt;|quot;|apos;)")
    payload = "".join(
        chunk if index % 2 else valid_entity.sub("&amp;", chunk)
        for index, chunk in enumerate(chunks)
    )
    root = ET.fromstring(payload)
    items = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1].casefold() not in {"item", "entry"}:
            continue
        values = {}
        links = []
        for child in list(element):
            child_name = child.tag.rsplit("}", 1)[-1].casefold()
            if child_name in {
                "title", "guid", "id", "pubdate", "published", "updated",
                "description", "summary", "content", "encoded",
            }:
                values[child_name] = "".join(child.itertext()).strip()
            elif child_name == "link":
                href = child.attrib.get("href", "").strip()
                text = (child.text or "").strip()
                if href:
                    links.append(href)
                elif text:
                    links.append(text)
        title = clean_article_text(values.get("title", ""))
        link = urljoin("https://www.jetsotoday.com/", links[0]) if links else ""
        if link.startswith("http://www.jetsotoday.com/"):
            link = "https://" + link[len("http://"):]
        link = canonical_jetsotoday_id(link)
        guid = link or canonical_jetsotoday_id(values.get("guid") or values.get("id"))
        published = values.get("pubdate") or values.get("published") or values.get("updated") or ""
        encoded_html = values.get("encoded") or values.get("description") or ""
        image_urls = extract_jetso_image_urls(encoded_html, link)
        summary = clean_jetsoclub_article_text(
            encoded_html or values.get("summary") or values.get("content") or "",
            title,
            jetso_today=True,
        )
        if title and link and guid:
            items.append({
                "guid": guid,
                "title": title,
                "link": link,
                "published": published,
                "summary": summary[:5000],
                "image_urls": image_urls,
            })
    def publication_sort_key(pair):
        index, item = pair
        raw = item.get("published", "")
        parsed = None
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                pass
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return (1, parsed.timestamp(), -index)
        return (0, 0, -index)

    # Do not rely on WordPress feed order: explicitly put the newest
    # publication timestamp first, while preserving feed order as a fallback.
    ordered = [item for _index, item in sorted(enumerate(items), key=publication_sort_key, reverse=True)]
    unique = []
    unique_ids = set()
    for item in ordered:
        identity = canonical_jetsotoday_id(item.get("guid") or item.get("link"))
        if not identity or identity in unique_ids:
            continue
        item["guid"] = identity
        item["link"] = canonical_jetsotoday_id(item.get("link")) or item["link"]
        unique_ids.add(identity)
        unique.append(item)
    return unique


def extract_jetso_image_urls(raw_html, base_url):
    """Extract deduplicated article images from RSS HTML, including lazy images."""
    image_urls = []
    for tag in re.findall(r"<img\b[^>]*>", raw_html or "", flags=re.IGNORECASE):
        attributes = dict(
            re.findall(
                r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*['\"]([^'\"]+)['\"]",
                tag,
                flags=re.IGNORECASE,
            )
        )
        source = (
            attributes.get("src")
            or attributes.get("data-src")
            or attributes.get("data-lazy-src")
            or attributes.get("data-original")
            or ""
        ).strip()
        if not source:
            srcset = (attributes.get("srcset") or attributes.get("data-srcset") or "").split(",")
            # Prefer the largest candidate, which is normally the final
            # candidate in WordPress's ascending-width srcset.
            source = srcset[-1].strip().split(" ", 1)[0] if srcset else ""
        absolute_url = urljoin(base_url, source) if source and not source.startswith("data:") else ""
        if not absolute_url or "addtoany" in absolute_url.casefold() or absolute_url in image_urls:
            continue
        image_urls.append(absolute_url)
        if len(image_urls) >= JETSO_MAX_ARTICLE_IMAGES:
            break
    # WordPress commonly exposes the featured image only as og:image, not as
    # an image inside the RSS content or the lazy-loaded article body.
    metadata_urls = []
    for match in re.finditer(
        r"<meta\b[^>]*(?:property|name)\s*=\s*['\"](?:og:image|twitter:image)['\"][^>]*content\s*=\s*['\"]([^'\"]+)",
        raw_html or "",
        flags=re.IGNORECASE,
    ):
        absolute_url = urljoin(base_url, match.group(1).strip())
        if absolute_url and not absolute_url.startswith("data:") and absolute_url not in metadata_urls:
            metadata_urls.append(absolute_url)
    if metadata_urls:
        return metadata_urls[:JETSO_MAX_ARTICLE_IMAGES]
    return image_urls


class JetsoArticleTextParser(HTMLParser):
    """Extract post-body text and its first relevant image, excluding page chrome."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.target_depth = None
        self.ignored_depth = 0
        self.parts = []
        self.image_urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.depth += 1
        # Capture lazy images even when WordPress wraps them in <noscript>.
        if tag.casefold() == "img" and self.target_depth is not None:
            source = (
                attrs.get("src")
                or attrs.get("data-src")
                or attrs.get("data-lazy-src")
                or attrs.get("data-original")
                or ""
            ).strip()
            if not source:
                srcset = (attrs.get("srcset") or attrs.get("data-srcset") or "").split(",")
                source = srcset[-1].strip().split(" ", 1)[0] if srcset else ""
            if source and not source.startswith("data:"):
                self.image_urls.append(source)
        if tag.casefold() == "img":
            return
        if tag.casefold() in {"script", "style", "noscript", "svg", "iframe"}:
            self.ignored_depth += 1
            return
        classes = set((attrs.get("class") or "").split())
        itemprop = (attrs.get("itemprop") or "").casefold()
        content_classes = {
            "post-body", "entry-content", "post-content", "article-content",
            "article-body", "single-post-content", "td-post-content",
            "article__content", "post__content", "entry",
        }
        if self.target_depth is None and (
            any(any(marker in value.casefold() for marker in content_classes) for value in classes)
            or itemprop == "articlebody"
        ):
            self.target_depth = self.depth
        if self.target_depth is not None and self.ignored_depth == 0 and tag.casefold() in ArticleTextParser.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag in {"script", "style", "noscript", "svg", "iframe"} and self.ignored_depth:
            self.ignored_depth -= 1
        if self.target_depth is not None and self.ignored_depth == 0 and tag in ArticleTextParser.BLOCK_TAGS:
            self.parts.append("\n")
        self.depth = max(0, self.depth - 1)
        if self.target_depth is not None and self.depth < self.target_depth:
            self.target_depth = None

    def handle_data(self, data):
        if self.target_depth is not None and self.ignored_depth == 0:
            self.parts.append(data)


def fetch_jetsoclub_url(url, headers=None):
    """Fetch a JetsoClub resource with bounded retries for rate limiting/server errors."""
    last_error = None
    for attempt in range(JETSO_ARTICLE_RETRIES):
        try:
            status, response_headers, payload = eprice_http_get(url, headers)
            if status == 429 or status >= 500:
                raise HTTPError(url, status, f"HTTP {status}", response_headers, None)
            return status, response_headers, payload
        except HTTPError as exc:
            last_error = exc
            retryable = exc.code == 429 or exc.code >= 500
            if not retryable or attempt == JETSO_ARTICLE_RETRIES - 1:
                raise
            retry_after = 0
            try:
                retry_after = int(exc.headers.get("Retry-After", "0"))
            except (AttributeError, TypeError, ValueError):
                pass
            delay = min(12.0, max(float(retry_after), 2.0 ** attempt))
            print(
                f"[JETSOCLUB] HTTP {exc.code} for {url}; retrying in {delay:.1f}s "
                f"({attempt + 1}/{JETSO_ARTICLE_RETRIES - 1})",
                flush=True,
            )
            time.sleep(delay)
    raise last_error or RuntimeError(f"JetsoClub fetch failed: {url}")


def clean_jetsoclub_article_text(raw_text, title="", jetso_today=False):
    """Remove Blogger ads/navigation and duplicate boilerplate while preserving article text."""
    raw_text = re.sub(r"<!--.*?-->", "\n", raw_text or "", flags=re.DOTALL)
    raw_text = re.sub(r"<[^>]+>", "\n", raw_text)
    cleaned_lines = []
    stop_lines = {
        "share", "older post", "newer post", "home", "comments",
        "the post", "appeared first on",
    }
    seen_lines = set()
    title_key = clean_article_text(title).casefold()
    ad_markers = (
        "adsbygoogle",
        "googletag.cmd",
        "googletag.display",
        "googletag.define",
        "/9294927/",
        "gpt-ad-",
    )
    for line in clean_article_text(raw_text).splitlines():
        normalized = line.strip().casefold()
        if jetso_today and normalized.startswith("資料／圖片來源"):
            break
        if normalized in stop_lines:
            break
        if jetso_today and (
            normalized == "advertisements"
            or normalized.startswith("主頁 »")
            or normalized.startswith("#")
            or normalized.startswith("»")
        ):
            continue
        if any(marker in normalized for marker in ad_markers):
            continue
        if title_key and normalized == title_key:
            continue
        if normalized and normalized in seen_lines:
            continue
        if normalized:
            seen_lines.add(normalized)
        cleaned_lines.append(line)
    return clean_article_text("\n".join(cleaned_lines))


def extract_jetsotoday_detail_links(raw_html, base_url):
    """Extract article CTA anchors whose visible label starts with » ."""
    links = []
    pattern = re.compile(
        r"<a\b[^>]*\bhref\s*=\s*['\"]([^'\"]+)['\"][^>]*>(.*?)</a\s*>",
        re.IGNORECASE | re.DOTALL,
    )
    for href, raw_label in pattern.findall(raw_html or ""):
        label = clean_article_text(re.sub(r"<[^>]+>", " ", raw_label))
        if not label.lstrip().startswith("»"):
            continue
        link = urljoin(base_url, unescape(href).strip())
        if link.startswith("javascript:") or "addtoany" in link.casefold():
            continue
        record = {"label": label, "link": link}
        if record not in links:
            links.append(record)
    return links


def extract_jetsoclub_post_body(raw_html):
    """Isolate Blogger's post body despite imperfect markup elsewhere on the page."""
    start_pattern = re.compile(
        r"<div\b[^>]*(?:class\s*=\s*['\"][^'\"]*\bpost-body\b[^'\"]*['\"]|"
        r"itemprop\s*=\s*['\"][^'\"]*\barticleBody\b[^'\"]*['\"])[^>]*>",
        re.IGNORECASE,
    )
    start_match = start_pattern.search(raw_html)
    if not start_match:
        return raw_html

    div_pattern = re.compile(r"</?div\b[^>]*>", re.IGNORECASE)
    depth = 1
    for tag_match in div_pattern.finditer(raw_html, start_match.end()):
        tag = tag_match.group(0)
        if tag.startswith("</"):
            depth -= 1
            if depth == 0:
                return raw_html[start_match.start():tag_match.end()]
        elif not tag.rstrip().endswith("/>"):
            depth += 1
    return raw_html[start_match.start():]


def fetch_jetsoclub_article_content(item):
    """Fetch readable post-body text and all relevant post-body image URLs."""
    status, _headers, payload = fetch_jetsoclub_url(
        item["link"],
        {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", "Referer": "https://www.jetsoclub.com/"},
    )
    if status != 200:
        raise RuntimeError(f"article HTTP status {status}")
    html_payload = payload.decode("utf-8", errors="replace")
    parser = JetsoArticleTextParser()
    parser.feed(extract_jetsoclub_post_body(html_payload))
    parser.close()
    text = clean_jetsoclub_article_text("".join(parser.parts), item.get("title", ""))
    image_urls = []
    for source in parser.image_urls:
        absolute_url = urljoin(item["link"], source)
        if absolute_url not in image_urls:
            image_urls.append(absolute_url)
        if len(image_urls) >= JETSO_MAX_ARTICLE_IMAGES:
            break
    if not text and not image_urls and not item.get("summary"):
        raise RuntimeError("JetsoClub post-body text was empty")
    fallback_text = "本文主要以圖片提供內容，請查看下方圖片。" if image_urls else ""
    return {
        "text": (text or item.get("summary") or fallback_text)[:5000],
        "image_url": image_urls[0] if image_urls else "",
        "image_urls": image_urls,
    }


def fetch_jetsoclub_article_text(item):
    """Backward-compatible text-only helper for article extraction tests."""
    return fetch_jetsoclub_article_content(item)["text"]


def extract_jetsotoday_page_date(raw_html, visible_text=""):
    """Extract the article publication date from page metadata or leading text."""
    candidates = []
    metadata_patterns = (
        r"(?:datePublished|article:published_time|published_time)\s*[\"']?\s*[:=]\s*[\"']([^\"']+)",
        r"(?:datetime|content)\s*=\s*[\"']([^\"']+)[\"'][^>]*(?:datePublished|published|entry-date)",
    )
    for pattern in metadata_patterns:
        candidates.extend(re.findall(pattern, raw_html or "", flags=re.IGNORECASE))

    # JetsoToday pages commonly print the publication date near the beginning
    # of the article body. Limit this fallback to the leading text so dates
    # belonging to later promotions are not mistaken for the article date.
    candidates.extend(re.findall(
        r"\b20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}(?:日)?\b",
        (visible_text or "")[:1200],
    ))
    for raw_value in candidates:
        value = str(raw_value).strip()
        normalized = re.sub(r"年|月", "-", value).replace("日", "")
        normalized = re.sub(r"[/.]", "-", normalized)
        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            try:
                parsed = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=HK_TZ)
        return parsed.astimezone(HK_TZ)
    return None


def jetsotoday_article_is_stale(content):
    """Return whether page-level publication metadata is beyond the freshness window."""
    published_at = content.get("published_at") if content else None
    if not published_at:
        # If a page exposes no publication date, do not discard it solely on
        # missing metadata; the RSS identity/date checks still apply.
        return False
    age_seconds = (datetime.now(HK_TZ) - published_at).total_seconds()
    return age_seconds > JETSOTODAY_MAX_ARTICLE_AGE_DAYS * 86400


def fetch_jetsotoday_article_content(item):
    """Fetch clean JetsoToday article text and relevant inline image URLs."""
    status, _headers, payload = fetch_jetsoclub_url(
        item["link"],
        {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", "Referer": "https://www.jetsotoday.com/"},
    )
    if status != 200:
        raise RuntimeError(f"article HTTP status {status}")
    html_payload = payload.decode("utf-8", errors="replace")
    parser = JetsoArticleTextParser()
    parser.feed(html_payload)
    parser.close()
    text = clean_jetsoclub_article_text(
        "".join(parser.parts), item.get("title", ""), jetso_today=True
    )
    published_at = extract_jetsotoday_page_date(html_payload, text)
    detail_links = extract_jetsotoday_detail_links(html_payload, item["link"])
    image_urls = list(item.get("image_urls", []))
    # If RSS has no usable image, use the page's featured og:image. Scanning
    # every page image would also collect related-article thumbnails and site
    # chrome, so parser images are only a final fallback.
    if not image_urls:
        page_images = extract_jetso_image_urls(html_payload, item["link"])
        if page_images:
            image_urls.append(page_images[0])
        elif parser.image_urls:
            image_urls.append(urljoin(item["link"], parser.image_urls[0]))
    if not text and not image_urls and not item.get("summary"):
        raise RuntimeError("JetsoToday article body was empty")
    fallback_text = "本文主要以圖片提供內容，請查看下方圖片。" if image_urls else ""
    return {
        "text": (text or item.get("summary") or fallback_text)[:5000],
        "image_urls": image_urls,
        "detail_links": detail_links,
        "published_at": published_at,
    }


def build_jetsoclub_email(items, article_texts=None, article_contents=None):
    """Build the plain-text fallback for one four-item digest batch."""
    lines = []
    for index, item in enumerate(items, start=1):
        lines.extend([f"{index}. {item['title']}"])
        article_text = (article_texts or {}).get(item["guid"])
        if article_text:
            lines.extend(["   內容:", f"   {article_text}"])
        elif article_texts is not None:
            lines.append("   內容: 暫時未能讀取文章文字")
        for detail in (article_contents or {}).get(item["guid"], {}).get("detail_links", []):
            lines.append(f"   {detail['label']}: {duckduckgo_open_link(detail['link'])}")
        lines.extend([
            f"   連結: {item['link']}",
            f"   DuckDuckGo 開啟: {duckduckgo_open_link(item['link'])}",
            "",
        ])
    lines.append(f"Checked: {get_hk_time()}")
    return "\n".join(lines)


def build_jetsoclub_html_email(items, article_contents, image_cids=None):
    """Build an HTML digest with each downloaded image directly below its title."""
    sections = [
        '<html><body style="font-family:Arial,sans-serif;line-height:1.6">',
    ]
    image_cids = image_cids or {}
    for index, item in enumerate(items, start=1):
        content = article_contents.get(item["guid"], {})
        text = content.get("text") or "暫時未能讀取文章文字"
        paragraphs = "<br>".join(escape(text).splitlines())
        sections.append(f'<h3>{index}. {escape(item["title"])}</h3>')
        cids = image_cids.get(item["guid"], [])
        for cid in cids:
            sections.append(f'<p style="text-align:center"><img src="cid:{escape(cid)}" alt="{escape(item["title"])}" style="display:block;max-width:100%;height:auto;margin:12px auto"></p>')
        sections.append(f'<div>{paragraphs}</div>')
        for detail in content.get("detail_links", []):
            detail_label = escape(detail["label"])
            detail_ddg = escape(duckduckgo_open_link(detail["link"]), quote=True)
            sections.append(f'<p><a href="{detail_ddg}" target="_blank" rel="noopener noreferrer">{detail_label}</a></p>')
        sections.extend([
            f'<p><a href="{escape(item["link"], quote=True)}" target="_blank" rel="noopener noreferrer">查看文章</a>'
            f' &nbsp;|&nbsp; <a href="{escape(duckduckgo_open_link(item["link"]), quote=True)}" target="_blank" rel="noopener noreferrer">DuckDuckGo 開啟</a></p>',
            "<hr>",
        ])
    sections.extend([f"<p>Checked: {escape(get_hk_time())}</p>", "</body></html>"])
    return "\n".join(sections)


def duckduckgo_open_link(url):
    """Return the DuckDuckGo iOS quick-link URL for the official article URL."""
    parts = urlsplit(url)
    if not parts.netloc:
        return "ddgQuickLink://" + url.lstrip("/")
    return f"ddgQuickLink://{parts.netloc}{parts.path}{('?' + parts.query) if parts.query else ''}{('#' + parts.fragment) if parts.fragment else ''}"


def download_jetsoclub_inline_image(image_url):
    """Download a valid article image, returning bytes and MIME subtype."""
    if not image_url:
        return None
    status, headers, payload = fetch_jetsoclub_url(image_url, {"Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8", "Referer": "https://www.jetsoclub.com/"})
    content_type = headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
    if status != 200 or not content_type.startswith("image/") or len(payload) > JETSO_MAX_IMAGE_BYTES:
        return None
    subtype = content_type.split("/", 1)[1]
    if subtype == "jpg":
        subtype = "jpeg"
    try:
        MIMEImage(payload, _subtype=subtype)
    except (TypeError, ValueError):
        return None
    return payload, subtype


def download_jetsotoday_inline_image(image_url):
    """Download one JetsoToday image, retrying transient and CDN failures."""
    if not image_url:
        return None
    last_error = None
    for attempt in range(JETSO_IMAGE_RETRIES):
        try:
            status, headers, payload = fetch_jetsoclub_url(
                image_url,
                {"Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8", "Referer": "https://www.jetsotoday.com/"},
            )
            content_type = headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
            if status != 200 or not content_type.startswith("image/") or len(payload) > JETSO_MAX_IMAGE_BYTES:
                raise RuntimeError(f"invalid image response HTTP {status} ({content_type or 'no content type'})")
            subtype = content_type.split("/", 1)[1]
            if subtype == "jpg":
                subtype = "jpeg"
            MIMEImage(payload, _subtype=subtype)
            return payload, subtype
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError, TypeError, ValueError) as exc:
            last_error = exc
            if attempt == JETSO_IMAGE_RETRIES - 1:
                break
            delay = JETSO_IMAGE_RETRY_DELAY_SECONDS * (attempt + 1)
            print(
                f"[JETSOTODAY] Image fetch failed for {image_url}; retrying in {delay:.1f}s "
                f"({attempt + 1}/{JETSO_IMAGE_RETRIES - 1}): {str(exc)[:120]}",
                flush=True,
            )
            time.sleep(delay)
    raise last_error or RuntimeError(f"JetsoToday image fetch failed: {image_url}")


def load_jetsoclub_skip_terms():
    """Read comma/newline-separated JetsoClub title exclusion phrases."""
    raw_value = os.environ.get("JETSO_SKIP_TERMS", "")
    try:
        decoded = json.loads(raw_value)
        raw_terms = decoded if isinstance(decoded, list) else re.split(r"[\n,]", raw_value)
    except json.JSONDecodeError:
        raw_terms = re.split(r"[\n,]", raw_value)
    return [str(term).strip() for term in raw_terms if str(term).strip()]


def check_jetsoclub(state):
    """Queue JetsoClub titles and email one digest per four new entries."""
    monitor = state["monitors"]["jetsoclub"]
    monitor.setdefault("seen_guids", [])
    monitor.setdefault("pending_items", [])
    monitor.setdefault("status", "Initializing")
    monitor["last_check"] = get_hk_time()
    try:
        status, headers, payload = eprice_http_get(JETSO_RSS_URL)
        items = parse_jetsoclub_feed(payload)
        if not items:
            raise RuntimeError("JetsoClub feed contained no valid title-link entries")
        monitor["fetch"] = {"when": get_hk_time(), "url": JETSO_RSS_URL, "http_status": status,
                             "content_type": headers.get("Content-Type", ""), "bytes": len(payload)}
    except (HTTPError, URLError, TimeoutError, OSError, ET.ParseError, RuntimeError) as exc:
        monitor["status"] = f"ERROR: JetsoClub feed fetch/parse failed; pending items preserved ({str(exc)[:160]})"
        log_event(state, "JETSOCLUB", monitor["status"])
        return state

    seen = set(monitor.get("seen_guids", []))
    pending = monitor.get("pending_items", [])
    skip_terms = load_jetsoclub_skip_terms()
    monitor["skip_terms"] = skip_terms

    if skip_terms:
        kept_pending = []
        for item in pending:
            if any(term.casefold() in item["title"].casefold() for term in skip_terms):
                seen.add(item["guid"])
            else:
                kept_pending.append(item)
        pending = kept_pending

    pending_ids = {item.get("guid") for item in pending}
    if not seen and not pending:
        monitor["seen_guids"] = [item["guid"] for item in items[:JETSO_MAX_SAVED_GUIDS]]
        monitor["latest_guid"] = items[0]["guid"]
        monitor["latest_title"] = items[0]["title"]
        monitor["status"] = f"INITIALIZED: Saved {len(items)} existing JetsoClub title(s); no email sent"
        log_event(state, "JETSOCLUB", monitor["status"])
        return state

    skipped_count = 0
    for item in reversed(items):
        if item["guid"] in seen or item["guid"] in pending_ids:
            continue
        if any(term.casefold() in item["title"].casefold() for term in skip_terms):
            seen.add(item["guid"])
            skipped_count += 1
            continue
        pending.append(item)
    pending = pending[-JETSO_MAX_SAVED_GUIDS:]
    monitor["seen_guids"] = list(seen)[-JETSO_MAX_SAVED_GUIDS:]
    monitor["pending_items"] = pending
    if len(pending) < JETSO_BATCH_SIZE:
        skipped_note = f"; skipped {skipped_count} configured-term title(s)" if skipped_count else ""
        monitor["status"] = f"OK: {len(pending)}/{JETSO_BATCH_SIZE} new JetsoClub title(s) queued; waiting for batch{skipped_note}"
        log_event(state, "JETSOCLUB", monitor["status"])
        return state

    # pending is kept oldest-to-newest. Send the newest four first so a burst
    # of uploads immediately produces a digest of the genuinely latest titles;
    # older pending entries remain queued for subsequent runs.
    batch = pending[-JETSO_BATCH_SIZE:]
    pending_remainder = pending[:-JETSO_BATCH_SIZE]
    article_contents = {}
    article_texts = {}
    inline_images = []
    image_cids = {}
    total_image_bytes = 0
    for index, item in enumerate(batch):
        try:
            if index:
                time.sleep(JETSO_ARTICLE_DELAY_SECONDS)
            content = fetch_jetsoclub_article_content(item)
            article_contents[item["guid"]] = content
            article_texts[item["guid"]] = content["text"]
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            log_event(state, "JETSOCLUB", f"Article text fetch failed for {item['link']}; title/link retained ({str(exc)[:120]})")
            fallback_text = item.get("summary", "")
            article_texts[item["guid"]] = fallback_text
            article_contents[item["guid"]] = {"text": fallback_text, "image_urls": []}
            continue

        for image_index, image_url in enumerate(content.get("image_urls", []), start=1):
            try:
                image_result = download_jetsoclub_inline_image(image_url)
                if not image_result:
                    continue
                image_data, image_subtype = image_result
                if total_image_bytes + len(image_data) > JETSO_MAX_TOTAL_IMAGE_BYTES:
                    log_event(state, "JETSOCLUB", f"Inline image budget reached; skipped image {image_index} for {item['link']}")
                    break
                cid = "jetso-" + hashlib.sha256(f"{item['guid']}:{image_url}".encode("utf-8")).hexdigest()[:16]
                image_cids.setdefault(item["guid"], []).append(cid)
                inline_images.append((cid, image_data, image_subtype))
                total_image_bytes += len(image_data)
            except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
                log_event(state, "JETSOCLUB", f"Inline image fetch failed for {image_url}; remaining images continue ({str(exc)[:120]})")

    success = send_html_email(
        "JetsoClub 最新情報",
        build_jetsoclub_email(batch, article_texts),
        build_jetsoclub_html_email(batch, article_contents, image_cids),
        inline_images,
    )
    if not success:
        monitor["status"] = "EMAIL FAILED: JetsoClub batch retained for retry"
        log_event(state, "JETSOCLUB", monitor["status"])
        return state

    seen.update(item["guid"] for item in batch)
    monitor["seen_guids"] = list(seen)[-JETSO_MAX_SAVED_GUIDS:]
    monitor["pending_items"] = pending_remainder
    monitor["latest_guid"] = batch[-1]["guid"]
    monitor["latest_title"] = batch[-1]["title"]
    monitor["status"] = f"ALERTING: JetsoClub digest of {JETSO_BATCH_SIZE} new title(s) sent"
    log_event(state, "JETSOCLUB", monitor["status"])
    return state


def check_jetsotoday(state):
    """Queue JetsoToday articles and email one digest per four new entries."""
    monitor = state["monitors"]["jetsotoday"]
    monitor.setdefault("seen_guids", [])
    monitor.setdefault("pending_items", [])
    monitor.setdefault("sent_titles", [])
    monitor.setdefault("status", "Initializing")
    monitor["last_check"] = get_hk_time()
    log_jetsotoday_sent_title_history(state, monitor, context="loaded")
    try:
        status, headers, payload = fetch_jetsoclub_url(
            JETSOTODAY_RSS_URL,
            {"Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8"},
        )
        items = parse_jetsotoday_feed(payload)
        if not items:
            raise RuntimeError("JetsoToday feed contained no valid title-link entries")
        monitor["fetch"] = {
            "when": get_hk_time(),
            "url": JETSOTODAY_RSS_URL,
            "http_status": status,
            "content_type": headers.get("Content-Type", ""),
            "bytes": len(payload),
        }
    except (HTTPError, URLError, TimeoutError, OSError, ET.ParseError, RuntimeError) as exc:
        monitor["status"] = f"ERROR: JetsoToday feed fetch/parse failed; pending items preserved ({str(exc)[:160]})"
        log_event(state, "JETSOTODAY", monitor["status"])
        return state

    seen = {
        canonical_jetsotoday_id(value)
        for value in monitor.get("seen_guids", [])
        if canonical_jetsotoday_id(value)
    }
    pending = []
    pending_ids = set()
    for pending_item in monitor.get("pending_items", []):
        identity = canonical_jetsotoday_id(
            pending_item.get("guid") or pending_item.get("link")
        )
        if not identity or identity in pending_ids or identity in seen:
            continue
        normalized_item = dict(pending_item)
        normalized_item["guid"] = identity
        normalized_item["link"] = canonical_jetsotoday_id(
            normalized_item.get("link")
        ) or normalized_item.get("link", "")
        pending.append(normalized_item)
        pending_ids.add(identity)
    current_by_guid = {
        canonical_jetsotoday_id(item["guid"]): item for item in items
    }
    # Upgrade records queued before the richer content:encoded and image
    # extraction logic was added.
    pending = [
        {**pending_item, **current_by_guid.get(pending_item.get("guid"), {})}
        for pending_item in pending
    ]
    skip_terms = load_jetsoclub_skip_terms()
    monitor["skip_terms"] = skip_terms
    sent_title_keys = {
        normalize_jetsotoday_title(title)
        for title in monitor.get("sent_titles", [])
        if normalize_jetsotoday_title(title)
    }

    pending_ids = {item.get("guid") for item in pending}
    kept_pending = []
    pending_title_keys = set()
    duplicate_titles = []
    for item in pending:
        title_key = normalize_jetsotoday_title(item.get("title"))
        if (
            any(term.casefold() in item.get("title", "").casefold() for term in skip_terms)
            or not title_key
            or title_key in sent_title_keys
            or title_key in pending_title_keys
        ):
            seen.add(item["guid"])
            if title_key and title_key in sent_title_keys:
                duplicate_titles.append((item.get("title", ""), item.get("link", "")))
        else:
            kept_pending.append(item)
            pending_title_keys.add(title_key)
    pending = kept_pending
    pending_ids = {item.get("guid") for item in pending}

    if not seen and not pending:
        monitor["seen_guids"] = [item["guid"] for item in items[:JETSO_MAX_SAVED_GUIDS]]
        monitor["latest_guid"] = items[0]["guid"]
        monitor["latest_title"] = items[0]["title"]
        monitor["status"] = f"INITIALIZED: Saved {len(items)} existing JetsoToday article(s); no email sent"
        log_event(state, "JETSOTODAY", monitor["status"])
        return state

    skipped_count = 0
    duplicate_title_count = 0
    for item in reversed(items):
        if item["guid"] in seen or item["guid"] in pending_ids:
            continue
        if any(term.casefold() in item["title"].casefold() for term in skip_terms):
            seen.add(item["guid"])
            skipped_count += 1
            continue
        title_key = normalize_jetsotoday_title(item.get("title"))
        if not title_key or title_key in sent_title_keys or title_key in pending_title_keys:
            seen.add(item["guid"])
            duplicate_title_count += 1
            if title_key and title_key in sent_title_keys:
                duplicate_titles.append((item.get("title", ""), item.get("link", "")))
            continue
        pending.append(item)
        pending_title_keys.add(title_key)
    pending = pending[-JETSO_MAX_SAVED_GUIDS:]
    monitor["seen_guids"] = list(seen)[-JETSO_MAX_SAVED_GUIDS:]
    monitor["pending_items"] = pending
    for duplicate_title, duplicate_link in duplicate_titles:
        log_event(
            state,
            "JETSOTODAY",
            f"Skipped duplicate sent title: {duplicate_title} | {duplicate_link}",
        )
    if len(pending) < JETSO_BATCH_SIZE:
        skipped_notes = []
        if skipped_count:
            skipped_notes.append(f"skipped {skipped_count} configured-term title(s)")
        if duplicate_title_count:
            skipped_notes.append(f"skipped {duplicate_title_count} duplicate title(s)")
        skipped_note = f"; {', '.join(skipped_notes)}" if skipped_notes else ""
        monitor["status"] = f"OK: {len(pending)}/{JETSO_BATCH_SIZE} new JetsoToday article(s) queued; waiting for batch{skipped_note}"
        log_event(state, "JETSOTODAY", monitor["status"])
        return state

    # pending is oldest-to-newest; deliver the newest article first.
    batch = list(reversed(pending[-JETSO_BATCH_SIZE:]))
    pending_remainder = pending[:-JETSO_BATCH_SIZE]
    article_contents = {}
    article_texts = {}
    inline_images = []
    image_cids = {}
    total_image_bytes = 0
    fresh_batch = []
    for index, item in enumerate(batch):
        try:
            if index:
                time.sleep(JETSO_ARTICLE_DELAY_SECONDS)
            content = fetch_jetsotoday_article_content(item)
            if jetsotoday_article_is_stale(content):
                seen.add(item["guid"])
                published_at = content.get("published_at")
                log_event(
                    state,
                    "JETSOTODAY",
                    f"Skipped stale article {item['link']} | page date="
                    f"{published_at.strftime('%Y-%m-%d') if published_at else 'unknown'} | "
                    f"older than {JETSOTODAY_MAX_ARTICLE_AGE_DAYS} days",
                )
                continue
            fresh_batch.append(item)
            article_contents[item["guid"]] = content
            article_texts[item["guid"]] = content["text"]
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            log_event(state, "JETSOTODAY", f"Article text fetch failed for {item['link']}; title/link retained ({str(exc)[:120]})")
            # Preserve the existing fallback behavior for a current article
            # whose page temporarily fails; only confirmed stale pages are
            # removed from the batch.
            fresh_batch.append(item)
            article_texts[item["guid"]] = item.get("summary", "")
            article_contents[item["guid"]] = {
                "text": item.get("summary", ""),
                "image_urls": item.get("image_urls", []),
            }
            continue

        for image_index, image_url in enumerate(content.get("image_urls", []), start=1):
            try:
                image_result = download_jetsotoday_inline_image(image_url)
                if not image_result:
                    continue
                image_data, image_subtype = image_result
                if total_image_bytes + len(image_data) > JETSO_MAX_TOTAL_IMAGE_BYTES:
                    log_event(state, "JETSOTODAY", f"Inline image budget reached; skipped image {image_index} for {item['link']}")
                    break
                cid = "jetsotoday-" + hashlib.sha256(f"{item['guid']}:{image_url}".encode("utf-8")).hexdigest()[:16]
                image_cids.setdefault(item["guid"], []).append(cid)
                inline_images.append((cid, image_data, image_subtype))
                total_image_bytes += len(image_data)
            except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
                log_event(state, "JETSOTODAY", f"Inline image fetch failed for {image_url}; remaining images continue ({str(exc)[:120]})")

    batch = fresh_batch
    if not batch:
        monitor["seen_guids"] = list(seen)[-JETSO_MAX_SAVED_GUIDS:]
        monitor["pending_items"] = pending_remainder
        monitor["status"] = "OK: stale JetsoToday article(s) discarded; no email sent"
        save_state(state)
        log_event(state, "JETSOTODAY", monitor["status"])
        return state

    success = send_html_email(
        "JetsoToday 最新情報",
        build_jetsoclub_email(batch, article_texts, article_contents),
        build_jetsoclub_html_email(batch, article_contents, image_cids),
        inline_images,
    )
    if not success:
        monitor["status"] = "EMAIL FAILED: JetsoToday batch retained for retry"
        log_event(state, "JETSOTODAY", monitor["status"])
        return state

    seen.update(item["guid"] for item in batch)
    monitor["seen_guids"] = list(seen)[-JETSO_MAX_SAVED_GUIDS:]
    monitor["pending_items"] = pending_remainder
    sent_titles = [
        str(title).strip()
        for title in monitor.get("sent_titles", [])
        if str(title).strip()
    ]
    for item in reversed(batch):
        title = str(item.get("title") or "").strip()
        title_key = normalize_jetsotoday_title(title)
        if not title_key:
            continue
        sent_titles = [
            existing
            for existing in sent_titles
            if normalize_jetsotoday_title(existing) != title_key
        ]
        sent_titles.append(title)
    monitor["sent_titles"] = sent_titles[-JETSOTODAY_SENT_TITLE_HISTORY_SIZE:]
    log_jetsotoday_sent_title_history(state, monitor, context="after successful email")
    monitor["latest_guid"] = batch[0]["guid"]
    monitor["latest_title"] = batch[0]["title"]
    monitor["status"] = f"ALERTING: JetsoToday digest of {JETSO_BATCH_SIZE} new article(s) sent"
    log_event(state, "JETSOTODAY", monitor["status"])
    # Commit this delivery before later browser-based monitors run. If a
    # later monitor fails, the already-sent JetsoToday batch must not repeat.
    save_state(state)
    return state


def check_eprice_rss(state):
    """Alert once for each new official ePrice RSS item."""
    monitor = state["monitors"].setdefault("eprice", {})
    monitor.setdefault("seen_guids", [])
    monitor.setdefault("status", "Initializing")
    monitor["last_check"] = get_hk_time()

    conditional_headers = {}
    if monitor.get("etag"):
        conditional_headers["If-None-Match"] = monitor["etag"]
    if monitor.get("last_modified"):
        conditional_headers["If-Modified-Since"] = monitor["last_modified"]

    try:
        status, headers, payload = eprice_http_get(EPRICE_RSS_URL, conditional_headers)
        monitor["fetch"] = {
            "when": get_hk_time(),
            "url": EPRICE_RSS_URL,
            "http_status": status,
            "content_type": headers.get("Content-Type", ""),
            "bytes": len(payload),
        }
        monitor["etag"] = headers.get("ETag", monitor.get("etag", ""))
        monitor["last_modified"] = headers.get("Last-Modified", monitor.get("last_modified", ""))
        items = parse_eprice_rss(payload)
        if not items:
            raise RuntimeError("RSS feed contained no valid items")
    except HTTPError as exc:
        if exc.code == 304:
            monitor["status"] = "OK: ePrice RSS unchanged (HTTP 304)"
            log_event(state, "EPRICE", monitor["status"])
            return state
        monitor["status"] = f"ERROR: ePrice RSS HTTP {exc.code}; prior state preserved"
        log_event(state, "EPRICE", monitor["status"])
        return state
    except (URLError, TimeoutError, ET.ParseError, OSError, RuntimeError) as exc:
        monitor["status"] = f"ERROR: ePrice RSS fetch/parse failed; prior state preserved ({str(exc)[:160]})"
        log_event(state, "EPRICE", monitor["status"])
        return state

    seen = set(monitor.get("seen_guids", []))
    new_items = [item for item in reversed(items) if item["guid"] not in seen]
    if not seen and not EPRICE_BOOTSTRAP_ALERT:
        # Do not flood the inbox with the feed's existing history when this
        # monitor is first enabled. The next newly published item alerts.
        monitor["seen_guids"] = [item["guid"] for item in items[:EPRICE_MAX_SAVED_GUIDS]]
        monitor["latest_guid"] = items[0]["guid"]
        monitor["latest_title"] = items[0]["title"]
        monitor["status"] = f"INITIALIZED: Saved {len(items)} existing ePrice RSS item(s); no email sent"
        log_event(state, "EPRICE", monitor["status"])
        return state

    if not new_items:
        monitor["status"] = "OK: ePrice RSS has no new articles"
        log_event(state, "EPRICE", monitor["status"])
        return state

    sent_count = 0
    for item in new_items:
        full_text = item["summary"]
        fetch_note = ""
        try:
            full_text, _ = fetch_eprice_article(item)
        except (HTTPError, URLError, TimeoutError, OSError, RuntimeError) as exc:
            # The RSS summary is still a valid notification fallback. The
            # article URL is included so the full page remains one click away.
            fetch_note = f"Full article fetch unavailable; RSS summary shown ({type(exc).__name__}: {str(exc)[:120]})."
            log_event(state, "EPRICE", f"Full article fetch failed for {item['link']}; using RSS summary.")

        subject = f"ePrice: {item['title']}"
        success = send_email(subject, build_eprice_email(item, full_text, fetch_note))
        if not success:
            monitor["status"] = "EMAIL FAILED: ePrice article detected; will retry next run"
            log_event(state, "EPRICE", f"Email failed for new article: {item['title']}")
            break

        seen.add(item["guid"])
        sent_count += 1
        monitor["latest_guid"] = item["guid"]
        monitor["latest_title"] = item["title"]
        monitor["latest_link"] = item["link"]
        monitor["latest_characters"] = len(full_text)
        log_event(state, "EPRICE", f"New article email sent; {len(full_text)} characters fetched: {item['title']}")

    monitor["seen_guids"] = list(seen)[-EPRICE_MAX_SAVED_GUIDS:]
    if sent_count:
        monitor["status"] = f"ALERTING: {sent_count} new ePrice article email(s) sent"
    return state

if __name__ == "__main__":
    main()
