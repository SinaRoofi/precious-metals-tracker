# utils/gist_store.py
"""دسترسی به GitHub Gist (فقط خواندن، برای انتقال یک‌باره‌ی وضعیت‌ها به Sheets — utils/state_store.py).

قبلاً همین منطق ۷ جا کپی شده بود (۶ جا تو alerts.py بدون retry، یکی تو telegram_sender.py با retry).
حالا همه از این ماژول استفاده می‌کنن:
  - retry روی خطای گذرا (تایم‌اوت/شبکه/۴۲۹/۵xx/۴۰۳)
  - ۴۰۴ و بقیه‌ی ۴xx عمداً retry نمی‌شن
  - هدر Authorization: Bearer (فرمت پیشنهادی GitHub؛ `token` قدیمی‌تره)
"""

import json
import logging
import time

import requests

from config import GIST_ID, GIST_TOKEN, MAX_RETRIES, RETRY_DELAY, REQUEST_TIMEOUT

logger = logging.getLogger(__name__)

# 403 → معمولاً secondary rate limit گیت‌هاب (نه لزوماً توکن غلط)؛ 429 → rate limit صریح؛ 5xx → مشکل موقت سرور
TRANSIENT_STATUS_CODES = {403, 429, 500, 502, 503, 504}

# سهمیه‌ی API گیت‌هاب «برای هر کاربر» (نه هر توکن/ریپو) حساب می‌شه؛ ریپوهای دیگه‌ی همون حساب هم از همین سهمیه مصرف می‌کنن.
# بعد از خطای rate limit، تکرار فوری (retry با ۲ثانیه فاصله) بی‌فایده‌ست و خودش سهمیه می‌سوزونه؛ پس همون متد (GET/PATCH)
# تا آخر همین اجرا دیگه صدا زده نمی‌شه و caller با وضعیت "rate_limited" سراغ نسخه‌ی پشتیبان می‌ره.
_RATE_LIMITED_METHODS = set()
_RATE_INFO = {"remaining": None, "limit": None, "reset": None}


def last_rate_limit():
    """آخرین سهمیه‌ی دیده‌شده از هدرهای گیت‌هاب: {"remaining", "limit", "reset"(epoch)} — None یعنی هنوز درخواستی نبوده."""
    return dict(_RATE_INFO)


def _record_rate_headers(response):
    try:
        h = response.headers
        for key, hdr in (("remaining", "x-ratelimit-remaining"), ("limit", "x-ratelimit-limit"), ("reset", "x-ratelimit-reset")):
            if h.get(hdr) is not None:
                _RATE_INFO[key] = int(h.get(hdr))
    except (AttributeError, TypeError, ValueError):
        pass


def _is_rate_limit_error(response):
    if response.status_code not in (403, 429):
        return False
    try:
        body = (response.text or "").lower()
    except Exception:  # noqa: BLE001
        body = ""
    remaining = response.headers.get("x-ratelimit-remaining") if getattr(response, "headers", None) else None
    return "rate limit" in body or remaining == "0"


def is_configured():
    return bool(GIST_ID and GIST_TOKEN)


def _url():
    return f"https://api.github.com/gists/{GIST_ID}"


def _headers():
    return {
        "Authorization": f"Bearer {GIST_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def request_with_retry(method, label, json_body=None, max_retries=MAX_RETRIES, retry_delay=RETRY_DELAY):
    """درخواست GET/PATCH به Gist با retry روی خطای گذرا.

    Returns:
        (response یا None, status) — status یکی از:
        "no_config", "ok", "timeout", "network_error", "http_error:CODE"
    """
    if not is_configured():
        return None, "no_config"
    if method in _RATE_LIMITED_METHODS:
        logger.info(f"⏭️ {label}: سهمیه‌ی GitHub API تموم شده بود — {method} تا آخر این اجرا دوباره تلاش نمی‌شه")
        return None, "rate_limited"

    last_status = "unknown_error"
    for attempt in range(1, max_retries + 1):
        start = time.monotonic()
        try:
            if method == "GET":
                response = requests.get(_url(), headers=_headers(), timeout=REQUEST_TIMEOUT)
            else:
                response = requests.patch(_url(), headers=_headers(), json=json_body, timeout=REQUEST_TIMEOUT)
            elapsed = time.monotonic() - start
            _record_rate_headers(response)

            if _is_rate_limit_error(response):
                _RATE_LIMITED_METHODS.add(method)
                logger.error(f"❌ {label}: سهمیه‌ی GitHub API تموم شد (HTTP {response.status_code}) — بدون تکرار؛ "
                             f"{_RATE_INFO.get('remaining')} باقی‌مانده، ریست epoch={_RATE_INFO.get('reset')}")
                return response, "rate_limited"

            if response.status_code == 200:
                logger.info(f"✅ {label} موفق (تلاش {attempt}/{max_retries}, {elapsed:.1f}s)")
                return response, "ok"

            last_status = f"http_error:{response.status_code}"
            if response.status_code == 404:
                return response, last_status

            if response.status_code in TRANSIENT_STATUS_CODES and attempt < max_retries:
                logger.warning(
                    f"⚠️ {label} کد {response.status_code} برگشت (گذرا، تلاش {attempt}/{max_retries}, "
                    f"{elapsed:.1f}s) — {retry_delay}s صبر و تلاش مجدد..."
                )
                time.sleep(retry_delay)
                continue

            logger.error(f"❌ {label} با کد {response.status_code} برگشت ({elapsed:.1f}s) — بدنه: {response.text[:300]}")
            return response, last_status

        except requests.exceptions.Timeout as e:
            last_status = "timeout"
            logger.warning(f"⏱️ {label} TIMEOUT (تلاش {attempt}/{max_retries}, {time.monotonic() - start:.1f}s): {e}")
        except requests.exceptions.RequestException as e:
            last_status = "network_error"
            logger.warning(
                f"🌐 {label} خطای شبکه (تلاش {attempt}/{max_retries}, {time.monotonic() - start:.1f}s): "
                f"{type(e).__name__}: {e}"
            )

        if attempt < max_retries:
            time.sleep(retry_delay)

    logger.error(f"❌ {label} بعد از {max_retries} تلاش ناموفق ماند (status={last_status})")
    return None, last_status


def read_files(label):
    """همه‌ی فایل‌های Gist رو می‌خونه. Returns: (files dict یا None, status)"""
    response, status = request_with_retry("GET", label)
    if status != "ok":
        return None, status
    try:
        return response.json()["files"], "ok"
    except (KeyError, ValueError, TypeError) as e:
        logger.error(f"❌ {label}: کد 200 بود ولی ساختار پاسخ نامعتبره: {type(e).__name__}: {e}")
        return None, "parse_error"


def read_json(filename, label):
    """یک فایل JSON رو از Gist می‌خونه.

    Returns: (data, state)
        state = "ok"        → data = محتوای پارس‌شده
        state = "missing"   → Gist در دسترسه ولی این فایل هنوز ساخته نشده (اولین استفاده؛ data=None)
        state = دیگه        → خواندن/پارس ناموفق (no_config / timeout / network_error / http_error:CODE / parse_error)
    """
    files, status = read_files(label)
    if status != "ok":
        return None, status
    if filename not in files:
        return None, "missing"
    try:
        return json.loads(files[filename]["content"]), "ok"
    except (KeyError, ValueError, TypeError) as e:
        logger.error(f"❌ {label}: پارس محتوای {filename} شکست خورد: {type(e).__name__}: {e}")
        return None, "parse_error"
