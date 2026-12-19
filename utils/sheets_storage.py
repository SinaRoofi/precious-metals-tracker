# utils/sheets_storage.py
"""ماژول مدیریت ذخیره‌سازی داده‌ها در Google Sheets - دو تب (Gold/Silver)"""

import functools
import json
import logging
import math
import threading
from datetime import datetime, timedelta
import pandas as pd
import pytz
from persiantools.jdatetime import JalaliDate
from google.oauth2 import service_account
from googleapiclient.discovery import build

from config import SHEET_ID, SERVICE_ACCOUNT_JSON, TIMEZONE, KEEP_DAYS, SHEET_NAMES, STANDARD_HEADER, is_force_run

logger = logging.getLogger(__name__)

if not SHEET_ID or not SERVICE_ACCOUNT_JSON:
    raise Exception("⚠️ SHEET_ID یا SHEETS_SERVICE_ACCOUNT در Secrets تنظیم نشده!")

NUM_COLS = len(STANDARD_HEADER)  # 16
LAST_COL_LETTER = "P"  # ستون شانزدهم — اگه STANDARD_HEADER عوض شد باید این هم عوض بشه
LEGACY_NUM_COLS = NUM_COLS - 1       # 15 — قبل از اضافه‌شدن global_change_percent
LEGACY_NUM_COLS_V0 = NUM_COLS - 2    # 14 — قبل از اضافه‌شدن trade_value
LEGACY_NUM_COLS_V00 = NUM_COLS - 3   # 13 — طرح اولیه، قبل از اضافه‌شدن shams_bubble_percent


class SheetsReadError(Exception):
    """خواندن از شیت شکست خورد (≠ شیت خالی). برای جلوگیری از نوشتن «تغییرِ صفرِ ساختگی»."""


def _sheet_name(commodity):
    if commodity not in SHEET_NAMES:
        raise ValueError(f"کالای نامعتبر: {commodity}")
    return SHEET_NAMES[commodity]


# سرویس googleapiclient روی httplib2 سوار است که thread-safe نیست؛ دو تماس هم‌زمان از دو thread
# روی همین سرویس مشترک (کش‌شده) می‌تونه کل پروسه رو با Segmentation fault بکشه.
# پس همه‌ی عملیات شیت پشت یک قفل سراسری سریال می‌شن (RLock چون ensure_header از داخل read/save صدا زده می‌شه).
_API_LOCK = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _API_LOCK:
            return fn(*args, **kwargs)
    return wrapper


# کش خواندنِ شیت (فقط داخل همین پروسه/ران): هر ران قبلاً ۸-۱۰ بار کل تب رو از Google دانلود می‌کرد
# (قیمت دیروز، state قبلی، ارزش معاملات دیروز، بازده شمش، چارت...). حالا یک‌بار می‌خونیم و تا
# قبل از نوشتن (save/clear) از حافظه جواب می‌دیم. بعد از هر نوشتن، کش اون کالا باطل می‌شه.
_VALUES_CACHE = {}

# FORCE_RUN: ردیف‌ها فقط تو حافظه‌ی همین پروسه نگه داشته می‌شن (چیزی تو شیت نوشته نمی‌شه)، ولی
# read_from_sheets اون‌ها رو آخر ردیف‌های شیت اضافه می‌کنه تا هشدارها/چارت (که فرض می‌کنن ردیف
# همین ران تو شیته: prev=rows[-2]، last=rows[-1]) دقیقاً مثل ران عادی کار کنن.
_FORCE_RUN_ROWS = {}


def _invalidates_cache(fn):
    @functools.wraps(fn)
    def wrapper(commodity, *args, **kwargs):
        try:
            return fn(commodity, *args, **kwargs)
        finally:
            _VALUES_CACHE.pop(commodity, None)
    return wrapper


_service = None  # کش سراسری در سطح پروسه — یک‌بار در هر اجرای main.py ساخته می‌شه
_headers_ensured = set()  # {commodity} — برای جلوگیری از چک تکراری هدر/تب در هر خوندن/نوشتن


def get_sheets_service():
    """اتصال به Google Sheets API — نتیجه در سطح پروسه کش می‌شه تا credentials/token فقط یک‌بار ساخته بشه"""
    global _service
    if _service is not None:
        return _service
    try:
        creds_info = json.loads(SERVICE_ACCOUNT_JSON)
        credentials = service_account.Credentials.from_service_account_info(
            creds_info,
            scopes=['https://www.googleapis.com/auth/spreadsheets']
        )
        _service = build('sheets', 'v4', credentials=credentials, cache_discovery=False)
        return _service
    except Exception as e:
        logger.error(f"❌ خطا در اتصال به Google Sheets: {e}")
        raise


def _ensure_sheet_tab(service, sheet_name):
    """مطمئن می‌شه تب sheet_name وجود داره؛ اگه نبود می‌سازدش. sheetId عددی رو برمی‌گردونه."""
    meta = service.spreadsheets().get(spreadsheetId=SHEET_ID).execute(num_retries=3)

    for sheet in meta.get("sheets", []):
        props = sheet["properties"]
        if props["title"] == sheet_name:
            return props["sheetId"]

    logger.info(f"📝 تب '{sheet_name}' وجود ندارد، در حال ساخت...")
    response = service.spreadsheets().batchUpdate(
        spreadsheetId=SHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": sheet_name}}}]},
    ).execute(num_retries=3)
    new_sheet_id = response["replies"][0]["addSheet"]["properties"]["sheetId"]
    logger.info(f"✅ تب '{sheet_name}' ساخته شد")
    return new_sheet_id


@_locked
def ensure_header(commodity):
    """بررسی و ایجاد/آپدیت خودکار هدر برای تب یک کالا — فقط بار اول در هر پروسه واقعاً چک می‌کنه"""
    if commodity in _headers_ensured:
        return True

    sheet_name = _sheet_name(commodity)
    try:
        service = get_sheets_service()
        _ensure_sheet_tab(service, sheet_name)

        rng = f"{sheet_name}!A1:{LAST_COL_LETTER}1"
        result = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=rng
        ).execute(num_retries=3)

        existing_values = result.get('values', [])
        existing_header = existing_values[0] if existing_values else []

        if not existing_header:
            logger.info(f"📝 [{commodity}] هدر وجود ندارد، در حال ساخت...")
            service.spreadsheets().values().update(
                spreadsheetId=SHEET_ID, range=rng,
                valueInputOption='RAW', body={'values': [STANDARD_HEADER]}
            ).execute(num_retries=3)
            logger.info(f"✅ [{commodity}] هدر جدید ساخته شد ({NUM_COLS} ستون)")
            _headers_ensured.add(commodity)
            return True

        if len(existing_header) == NUM_COLS:
            logger.debug(f"✓ [{commodity}] هدر معتبر است ({NUM_COLS} ستون)")
            _headers_ensured.add(commodity)
            return True

        logger.warning(f"⚠️ [{commodity}] هدر نامعتبر ({len(existing_header)} ستون)")
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=rng,
            valueInputOption='RAW', body={'values': [STANDARD_HEADER]}
        ).execute(num_retries=3)
        logger.info(f"✅ [{commodity}] هدر آپدیت شد")
        _headers_ensured.add(commodity)
        return True

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در بررسی/ساخت هدر: {e}", exc_info=True)
        return False


def is_today(date_str):
    """چک می‌کنه که تاریخ داده شده مال امروز هست یا نه"""
    try:
        tz = pytz.timezone(TIMEZONE)
        today = datetime.now(tz).strftime('%Y-%m-%d')
        return date_str == today
    except Exception:
        return False


def _clean_number(v, nd=2):
    """None/NaN/inf/غیرعددی → '' (خونه‌ی خالی)؛ وگرنه float خالصِ گردشده (numpy → float برای JSON).
    NaN توی بدنه‌ی JSON توکن غیراستانداردِ NaN تولید می‌کنه و ردیف رو خراب می‌کنه."""
    if v is None:
        return ''
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ''
    if not math.isfinite(f):
        return ''
    return round(f, nd)


def _required_number(row_dict, key):
    """فیلد الزامی: باید عددِ متناهی و > 0 باشه، وگرنه ValueError (بدون نوشتن ردیف)."""
    v = _clean_number(row_dict.get(key), 6)
    if v == '' or v <= 0:
        raise ValueError(f"مقدار الزامی '{key}' نامعتبر است: {row_dict.get(key)!r}")
    return v


def _build_row(row_dict, timestamp):
    """ساخت ردیف شیت (۱۶ ستون) بدون هیچ جایگزینِ ساختگی؛ مقدار نامعتبرِ اختیاری → خونه‌ی خالی."""
    shams_change = row_dict.get('shams_change')
    shams_date = row_dict.get('shams_date', None)

    if shams_date and not is_today(shams_date):
        # بدون صفرِ ساختگی: تغییرِ شمشِ کهنه خونه‌ی خالی می‌شه (صفر با «بدون تغییر» قاطی می‌شد)
        logger.warning(f"⚠️ داده شمش مال امروز نیست (تاریخ: {shams_date}) — تغییر شمش خالی ذخیره می‌شود")
        shams_change = None

    # ستون‌های صندوق می‌تونن None باشن (روزی که صندوق‌ها معامله ندارن، مثلاً پنج‌شنبه):
    # خونه‌ی خالی نوشته می‌شه تا تو میانگین‌ها/گزارش‌ها NaN بشه و نه صفر یا مقدار کهنه.
    return [
        timestamp,
        round(_required_number(row_dict, 'global_price'), 2),
        int(_required_number(row_dict, 'dollar_price')),
        int(_required_number(row_dict, 'shams_price')),
        _clean_number(row_dict.get('dollar_change')),
        _clean_number(shams_change),
        _clean_number(row_dict.get('fund_change_weighted')),
        _clean_number(row_dict.get('fund_final_price_avg')),
        _clean_number(row_dict.get('fund_bubble_weighted')),
        _clean_number(row_dict.get('sarane_kharid_w')),
        _clean_number(row_dict.get('sarane_forosh_w')),
        _clean_number(row_dict.get('ekhtelaf_sarane_w')),
        _clean_number(row_dict.get('pol_hagigi')),
        _clean_number(row_dict.get('shams_bubble')),
        _clean_number(row_dict.get('trade_value')),
        _clean_number(row_dict.get('global_change')),
    ]


@_locked
@_invalidates_cache
def save_to_sheets(commodity, row_dict):
    """
    ذخیره یک ردیف جدید در تب مربوط به یک کالا (Gold یا Silver).

    ورودی (row_dict): global_price, dollar_price, shams_price (الزامی، > 0)؛ بقیه اختیاری
    (None/NaN → خونه‌ی خالی): dollar_change, shams_change, shams_date, fund_change_weighted,
    fund_final_price_avg, fund_bubble_weighted, sarane_kharid_w, sarane_forosh_w,
    ekhtelaf_sarane_w, pol_hagigi, shams_bubble, trade_value, global_change.

    Returns:
        True اگه ردیف واقعاً نوشته شد؛ False در هر شکستی (تا caller بتونه ارسال/هشدار رو رد کنه).
    """
    sheet_name = _sheet_name(commodity)
    try:
        if is_force_run():
            # حالت تست: هیچ تماس نوشتنی با Google نمی‌گیریم (حتی ensure_header)؛ ردیف فقط تو حافظه می‌مونه
            tz = pytz.timezone(TIMEZONE)
            timestamp = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')
            new_row = _build_row(row_dict, timestamp)
            _FORCE_RUN_ROWS.setdefault(commodity, []).append(
                ["" if v is None else str(v) for v in new_row]  # شبیه مقدارهای رشته‌ایِ Sheets
            )
            logger.warning(f"🧪 [{commodity}] FORCE_RUN: ردیف تو Sheet ذخیره نشد (فقط تو حافظه‌ی این اجرا): {timestamp}")
            return True

        ensure_header(commodity)
        service = get_sheets_service()
        tz = pytz.timezone(TIMEZONE)
        timestamp = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')

        new_row = _build_row(row_dict, timestamp)

        service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID,
            range=f"{sheet_name}!A:{LAST_COL_LETTER}",
            valueInputOption='RAW',
            insertDataOption='INSERT_ROWS',
            body={'values': [new_row]}
        ).execute(num_retries=2)  # append غیرایدمپوتنته؛ تعداد retry عمداً کمتره

        logger.info(f"✅ [{commodity}] داده در Sheet ذخیره شد: {timestamp}")
        return True

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در ذخیره‌سازی در Google Sheet: {e}", exc_info=True)
        return False


@_locked
def read_from_sheets(commodity, limit=None, raise_on_error=False):
    """
    خواندن داده‌ها از تب مربوط به یک کالا

    Args:
        commodity: 'gold' یا 'silver'
        limit: حداکثر تعداد ردیف‌های برگشتی (از انتها). None = همه‌ی ردیف‌ها.
               کل شیت به‌هرحال یک‌بار دانلود می‌شه (کش)، پس limit فقط برش حافظه‌ایه؛ برای نیازهای «چند روز
               اخیر» از limit ردیفی استفاده نکنید (با اجرای هر ۱ دقیقه ≈ ۳۶۰ ردیف/روز، ۳۰۰۰ ردیف فقط ≈ ۸ روزه)
               و بر اساس تاریخ فیلتر کنید.
        raise_on_error: اگه True، خطای خواندن به‌جای [] به‌صورت SheetsReadError بالا میاد

    Returns:
        list: لیستی از ردیف‌ها (هر ردیف یک لیست 13 عنصری)
    """
    sheet_name = _sheet_name(commodity)
    try:
        values = _VALUES_CACHE.get(commodity)
        if values is None:
            ensure_header(commodity)
            service = get_sheets_service()
            result = service.spreadsheets().values().get(
                spreadsheetId=SHEET_ID,
                range=f"{sheet_name}!A:{LAST_COL_LETTER}"
            ).execute(num_retries=3)

            values = result.get('values', [])
            if not values:
                logger.warning(f"⚠️ [{commodity}] Sheet خالی است")
                return []
            _VALUES_CACHE[commodity] = values

        data_rows = values[1:]
        valid_rows = []
        invalid_count = 0

        for row in data_rows:
            if len(row) == NUM_COLS:
                valid_rows.append(list(row))  # کپی: caller نباید کش رو دست‌کاری کنه
            elif len(row) == LEGACY_NUM_COLS:
                # ردیف قدیمی (قبل از اضافه‌شدن global_change_percent) — پد با مقدار خنثی
                valid_rows.append(list(row) + [""])
            elif len(row) == LEGACY_NUM_COLS_V0:
                # ردیف قدیمی‌تر (قبل از اضافه‌شدن trade_value)
                valid_rows.append(list(row) + ["", ""])
            elif len(row) == LEGACY_NUM_COLS_V00:
                # ردیف خیلی قدیمی (قبل از shams_bubble_percent و trade_value)
                valid_rows.append(list(row) + ["", "", ""])
            else:
                invalid_count += 1

        if invalid_count > 0:
            logger.warning(f"⚠️ [{commodity}] {invalid_count} ردیف نامعتبر نادیده گرفته شد")

        # FORCE_RUN: ردیف‌های حافظه‌ای همین اجرا (ذخیره‌نشده تو شیت) آخر لیست می‌آن
        valid_rows.extend(list(r) for r in _FORCE_RUN_ROWS.get(commodity, []))

        if limit is not None and len(valid_rows) > limit:
            valid_rows = valid_rows[-limit:]

        logger.info(f"✅ [{commodity}] {len(valid_rows)} ردیف از Sheet خوانده شد")
        return valid_rows

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در خواندن از Google Sheet: {e}", exc_info=True)
        if raise_on_error:
            raise SheetsReadError(str(e)) from e
        return []


@_locked
@_invalidates_cache
def clear_old_data(commodity, keep_days=None):
    """پاک کردن داده‌های قدیمی‌تر از X روز در تب یک کالا"""
    if keep_days is None:
        keep_days = KEEP_DAYS

    if is_force_run():
        logger.warning(f"🧪 [{commodity}] FORCE_RUN: پاک‌سازی داده‌های قدیمی انجام نشد")
        return

    sheet_name = _sheet_name(commodity)
    try:
        service = get_sheets_service()
        sheet_id = _ensure_sheet_tab(service, sheet_name)
        tz = pytz.timezone(TIMEZONE)
        cutoff_date = datetime.now(tz) - timedelta(days=keep_days)

        result = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID,
            range=f"{sheet_name}!A:{LAST_COL_LETTER}"
        ).execute(num_retries=3)

        values = result.get('values', [])
        if len(values) <= 1:
            logger.info(f"ℹ️ [{commodity}] داده‌ای برای پاکسازی وجود ندارد")
            return

        first_valid_row = 2
        for i, row in enumerate(values[1:], start=2):
            if not row or len(row) < 1:
                continue
            try:
                row_date = datetime.strptime(row[0], '%Y-%m-%d %H:%M:%S')
                row_date = tz.localize(row_date)
                if row_date >= cutoff_date:
                    first_valid_row = i
                    break
            except Exception:
                continue

        if first_valid_row > 2:
            rows_to_delete = first_valid_row - 2
            service.spreadsheets().batchUpdate(
                spreadsheetId=SHEET_ID,
                body={
                    'requests': [{
                        'deleteDimension': {
                            'range': {
                                'sheetId': sheet_id,
                                'dimension': 'ROWS',
                                'startIndex': 1,
                                'endIndex': first_valid_row - 1
                            }
                        }
                    }]
                }
            ).execute(num_retries=3)
            logger.info(f"🗑️ [{commodity}] {rows_to_delete} ردیف قدیمی پاک شد")
        else:
            logger.info(f"✅ [{commodity}] داده قدیمی برای پاک کردن پیدا نشد")

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در پاک‌سازی: {e}", exc_info=True)


# ════════════════════════════════════════════════════════════════
# 📅 خلاصه‌ی روزانه‌ی دائمی (تب «Gold_Daily» / «Silver_Daily») — فقط قیمت/مقدار «بسته» (close) هر روز
# ════════════════════════════════════════════════════════════════
# تب اصلی هر دقیقه ردیف می‌گیره و clear_old_data ردیف‌های قدیمی‌تر از KEEP_DAYS رو پاک می‌کنه؛ پس تاریخچه‌ی
# بلندمدت از بین می‌رفت. اینجا برای هر روز «کامل‌شده» یک ردیف (آخرین مقدار معتبر هر ستون اون روز) تو تب جدا نگه‌داری
# می‌شه که هیچ‌وقت پاک نمی‌شه (≈۳۶۵ ردیف در سال). اسم ستون‌های مقدار همون STANDARD_HEADER است تا گزارش‌های
# هفتگی/ماهانه (load_daily_closes) بدون تغییر ستون‌ها ازش بخونن. قبل از هر پاک‌سازی صدا زده می‌شه (main.py).

DAILY_SHEET_SUFFIX = "_Daily"

DAILY_VALUE_COLUMNS = [  # (ستون STANDARD_HEADER، تعداد رقم اعشار)
    ('global_price_usd', 2), ('dollar_price', 0), ('shams_price', 0),
    ('fund_weighted_change_percent', 2), ('fund_weighted_bubble_percent', 2), ('shams_bubble_percent', 2),
    ('sarane_kharid_weighted', 2), ('sarane_forosh_weighted', 2), ('ekhtelaf_sarane_weighted', 2),
    ('pol_hagigi', 2), ('trade_value', 2),
]
DAILY_HEADER = ['date', 'jalali_date', 'last_time'] + [c for c, _ in DAILY_VALUE_COLUMNS]
DAILY_NUM_COLS = len(DAILY_HEADER)  # 14
DAILY_LAST_COL_LETTER = "N"         # ستون چهاردهم — اگه DAILY_HEADER عوض شد باید این هم عوض بشه
# ستون‌های وابسته به بازار صندوق‌ها (روز بدون معامله‌ی صندوق‌ها خالی می‌شن)
_FUND_DAILY_COLS = [
    'fund_weighted_change_percent', 'fund_weighted_bubble_percent', 'sarane_kharid_weighted',
    'sarane_forosh_weighted', 'ekhtelaf_sarane_weighted', 'pol_hagigi', 'trade_value',
]

# نسخه‌ی قبلی تب (۲۵ ستونی: باز/بالا/پایین/بسته) → مپ ستون‌های «close» به ستون‌های فعلی برای مهاجرت بی‌ضرر
_OLD_DAILY_CLOSE_MAP = {
    'global_price_usd': 'global_close', 'dollar_price': 'dollar_close', 'shams_price': 'shams_close',
    'fund_weighted_change_percent': 'fund_weighted_change_close', 'fund_weighted_bubble_percent': 'fund_bubble_close',
    'shams_bubble_percent': 'shams_bubble_close', 'sarane_kharid_weighted': 'sarane_kharid_close',
    'sarane_forosh_weighted': 'sarane_forosh_close', 'ekhtelaf_sarane_weighted': 'ekhtelaf_close',
    'pol_hagigi': 'pol_hagigi_close', 'trade_value': 'trade_value_close',
}


def _daily_sheet_name(commodity):
    return _sheet_name(commodity) + DAILY_SHEET_SUFFIX


def build_daily_rows(rows, cutoff_str, existing_dates=()):
    """ردیف‌های تب اصلی (رشته‌ای، ۱۶ ستون STANDARD_HEADER) → ردیف‌های خلاصه‌ی روزانه (DAILY_HEADER) برای روزهایی با
    تاریخ < cutoff_str که هنوز تو existing_dates نیستن. تابع خالص است (بدون شبکه).
    مقدار هر ستون = آخرین مقدار معتبر (غیرخالی) همون روز؛ last_time = ساعت آخرین ردیف روز.
    روزی که ارزش معاملات صفر بوده (تعطیلی ثبت‌نشده) ستون‌های صندوقش خالی می‌شه (صفر ساختگی ذخیره نمی‌شه)."""
    if not rows:
        return []
    padded = [list(r) + [''] * (NUM_COLS - len(r)) for r in rows if r and str(r[0]).strip()]
    if not padded:
        return []
    df = pd.DataFrame([r[:NUM_COLS] for r in padded], columns=STANDARD_HEADER)
    df['_date'] = df['timestamp'].astype(str).str[:10]
    for col in STANDARD_HEADER[1:]:
        df[col] = pd.to_numeric(df[col], errors='coerce')

    existing = set(existing_dates)
    out = []
    for date_str, g in df.groupby('_date', sort=True):
        if date_str >= cutoff_str or date_str in existing:
            continue
        try:
            y, m, d = (int(x) for x in date_str.split('-'))
            jalali = JalaliDate(datetime(y, m, d).date()).strftime('%Y/%m/%d')
        except (ValueError, TypeError):
            continue  # تاریخ نامعتبر

        rec = {'date': date_str, 'jalali_date': jalali, 'last_time': str(g['timestamp'].iloc[-1])[11:19]}
        for col, nd in DAILY_VALUE_COLUMNS:
            s_ = g[col].dropna()
            rec[col] = _clean_number(s_.iloc[-1], nd) if len(s_) else ''
        tv = rec['trade_value']
        if tv != '' and tv <= 0:
            for k in _FUND_DAILY_COLS:
                rec[k] = ''
        out.append([rec[h] for h in DAILY_HEADER])
    return out


def _prepare_daily_tab(service, sheet_name):
    """تب خلاصه رو آماده می‌کنه: ساخت تب/هدر، و مهاجرت بی‌ضرر از نسخه‌ی قبلی ۲۵ستونی. True = آماده است."""
    _ensure_sheet_tab(service, sheet_name)
    got = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID, range=f"{sheet_name}!A1:Z1",
    ).execute(num_retries=3)
    header = (got.get('values') or [[]])[0]

    if header == DAILY_HEADER:
        return True

    new_header_rng = f"{sheet_name}!A1:{DAILY_LAST_COL_LETTER}1"
    if not header:
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=new_header_rng, valueInputOption='RAW', body={'values': [DAILY_HEADER]},
        ).execute(num_retries=3)
        logger.info(f"📝 هدر تب {sheet_name} ساخته شد")
        return True

    if header[:2] == ['date', 'jalali_date'] and 'global_close' in header:
        # نسخه‌ی قبلی (باز/بالا/پایین/بسته): فقط ستون‌های close رو نگه می‌داریم و بقیه‌ی تب رو دوباره می‌نویسیم
        data = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A2:Z",
        ).execute(num_retries=3).get('values', [])
        idx = {name: i for i, name in enumerate(header)}

        def cell(row, name):
            i = idx.get(name)
            return row[i] if i is not None and i < len(row) else ''

        migrated = [
            [cell(r, 'date'), cell(r, 'jalali_date'), cell(r, 'last_time')]
            + [cell(r, _OLD_DAILY_CLOSE_MAP[c]) for c, _ in DAILY_VALUE_COLUMNS]
            for r in data if r and str(r[0]).strip()
        ]
        service.spreadsheets().values().clear(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A:Z", body={},
        ).execute(num_retries=3)
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A1:{DAILY_LAST_COL_LETTER}{len(migrated) + 1}",
            valueInputOption='RAW', body={'values': [DAILY_HEADER] + migrated},
        ).execute(num_retries=3)
        logger.warning(f"🔄 تب {sheet_name} از قالب قبلی (۲۵ستونی) به قالب close-only مهاجرت داده شد ({len(migrated)} روز)")
        return True

    logger.error(f"❌ هدر تب {sheet_name} ناشناخته است ({header[:4]}…) — دست‌نخورده موند؛ خلاصه‌ی روزانه نوشته نشد")
    return False


@_locked
def summarize_days(commodity, include_today=False):
    """روزهای کامل‌شده‌ی تب اصلی که هنوز تو تب خلاصه نیستن رو (idempotent) به تب «<کالا>_Daily» اضافه می‌کنه.
    باید قبل از clear_old_data صدا زده بشه تا داده‌ی ردیف‌های قدیمی گم نشه.

    include_today=True: «امروز» هم نوشته می‌شه (فقط وقتی امن است که آخرین ران بازار گذشته باشد؛ مثلاً گزارش هفتگی
    پنج‌شنبه‌شب). روز نوشته‌شده بعداً دوباره نوشته نمی‌شه (existing_dates)، پس بعد از اون روز تغییر نمی‌کنه.

    Returns: (ok, appended) — ok=False یعنی خلاصه‌سازی ناموفق بود (caller نباید پاک‌سازی کنه)؛
    appended = تعداد روز اضافه‌شده تو این فراخوانی. تو FORCE_RUN چیزی نوشته نمی‌شه."""
    if is_force_run():
        logger.warning(f"🧪 [{commodity}] FORCE_RUN: خلاصه‌ی روزانه نوشته نشد")
        return True, 0

    sheet_name = _daily_sheet_name(commodity)
    try:
        service = get_sheets_service()
        if not _prepare_daily_tab(service, sheet_name):
            return False, 0

        existing = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A2:A",
        ).execute(num_retries=3).get('values', [])
        existing_dates = {str(r[0]).strip() for r in existing if r}

        rows = read_from_sheets(commodity, raise_on_error=True)
        now_tehran = datetime.now(pytz.timezone(TIMEZONE))
        cutoff_str = (now_tehran + timedelta(days=1) if include_today else now_tehran).strftime('%Y-%m-%d')
        new_rows = build_daily_rows(rows, cutoff_str, existing_dates)
        if not new_rows:
            logger.info(f"ℹ️ [{commodity}] خلاصه‌ی روزانه‌ی جدیدی برای اضافه‌کردن نیست")
            return True, 0

        service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A:{DAILY_LAST_COL_LETTER}",
            valueInputOption='RAW', insertDataOption='INSERT_ROWS', body={'values': new_rows},
        ).execute(num_retries=2)  # append غیرایدمپوتنته؛ ولی چون existing_dates هر بار خونده می‌شه تکرار نمی‌شه
        logger.info(f"📅 [{commodity}] {len(new_rows)} روز به {sheet_name} اضافه شد "
                    f"({new_rows[0][0]} … {new_rows[-1][0]})")
        return True, len(new_rows)

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در خلاصه‌ی روزانه: {e}", exc_info=True)
        return False, 0


def _daily_rows_to_frame(rows):
    """ردیف‌های DAILY_HEADER → DataFrame هم‌شکل خروجی قدیمی گزارش‌ها: ستون date (python date)، timestamp (آخرین زمان
    روز)، و همه‌ی ستون‌های STANDARD_HEADER (ستون‌های ذخیره‌نشده NaN)، مرتب بر اساس تاریخ."""
    padded = [list(r) + [''] * (DAILY_NUM_COLS - len(r)) for r in rows if r and str(r[0]).strip()]
    if not padded:
        return None
    df = pd.DataFrame([r[:DAILY_NUM_COLS] for r in padded], columns=DAILY_HEADER)
    df = df.drop_duplicates(subset='date', keep='last')
    for col in STANDARD_HEADER[1:]:
        df[col] = pd.to_numeric(df[col], errors='coerce') if col in df.columns else float('nan')
    df['timestamp'] = pd.to_datetime(df['date'] + ' ' + df['last_time'].replace('', '00:00:00'), errors='coerce')
    df['date'] = pd.to_datetime(df['date'], errors='coerce').dt.date
    df = df.dropna(subset=['date', 'timestamp']).sort_values('date').reset_index(drop=True)
    return df[['date', 'timestamp'] + STANDARD_HEADER[1:]] if not df.empty else None


@_locked
def read_daily_history(commodity):
    """تاریخچه‌ی روزانه (یک ردیف/روز) = تب «<کالا>_Daily» + روزهای کامل‌نشده یا ثبت‌نشده‌ی تب اصلی (امروز و هر روزی که
    هنوز خلاصه نشده) که از ردیف‌های تب اصلی ساخته می‌شن. خروجی None یعنی هیچ داده‌ای نبود."""
    sheet_name = _daily_sheet_name(commodity)
    stored, existing_dates = [], set()
    try:
        service = get_sheets_service()
        header = (service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"{sheet_name}!A1:Z1",
        ).execute(num_retries=3).get('values') or [[]])[0]
        if header == DAILY_HEADER:
            got = service.spreadsheets().values().get(
                spreadsheetId=SHEET_ID, range=f"{sheet_name}!A2:{DAILY_LAST_COL_LETTER}",
            ).execute(num_retries=3).get('values', [])
            stored = [r for r in got if r and str(r[0]).strip()]
            existing_dates = {str(r[0]).strip() for r in stored}
        elif header:
            # قالب قدیمی/ناشناخته: ستون‌ها جابه‌جا خونده می‌شد؛ تا مهاجرت (تو اولین نگهداری روزانه) ازش استفاده نمی‌کنیم
            logger.warning(f"⚠️ [{commodity}] قالب {sheet_name} با قالب فعلی نمی‌خونه — فعلاً از تب اصلی ساخته می‌شه")
    except Exception as e:  # تب هنوز نیست/خونده نشد: فقط از تب اصلی ساخته می‌شه
        logger.warning(f"⚠️ [{commodity}] خواندن {sheet_name} ممکن نشد ({type(e).__name__}) — از تب اصلی ساخته می‌شه")

    tomorrow_str = (datetime.now(pytz.timezone(TIMEZONE)) + timedelta(days=1)).strftime('%Y-%m-%d')
    # raise_on_error: اگه تب اصلی خونده نشه، نباید بی‌صدا گزارشی بدون «امروز» ساخته بشه (خطا → مسیر پشتیبان → گزارش لغو + خطا)
    raw = read_from_sheets(commodity, raise_on_error=True)
    fresh = build_daily_rows(raw, tomorrow_str, existing_dates)   # شامل امروز (ناقص) + روزهای خلاصه‌نشده
    return _daily_rows_to_frame(stored + fresh)


def _daily_closes_from_raw(commodity):
    """مسیر پشتیبان (قدیمی): کل تب اصلی رو می‌خونه و آخرین ردیف هر روز رو برمی‌داره."""
    rows = read_from_sheets(commodity)
    if not rows:
        logger.warning(f"⚠️ [{commodity}] داده‌ای از Sheets دریافت نشد")
        return None
    df = pd.DataFrame(rows, columns=STANDARD_HEADER)
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    numeric_cols = df.columns[1:]
    df[numeric_cols] = df[numeric_cols].apply(pd.to_numeric, errors="coerce")
    df["date"] = df["timestamp"].dt.date
    # .last() روی هر گروهِ‌روز = «آخرین مقدار معتبر همون روز» برای هر ستون (نه جمع/میانگین)
    daily = df.sort_values("timestamp").groupby("date", as_index=False).last()
    return daily.sort_values("date").reset_index(drop=True)


def load_daily_closes(commodity):
    """منبع داده‌ی گزارش‌های هفتگی و ماهانه: یک ردیف (آخرین مقدار) برای هر روز، از تب «<کالا>_Daily» (+ امروز از تب
    اصلی). اگه تب خالی/ناخونا بود به همون روش قدیمی (خواندن کل تب اصلی) برمی‌گرده. None = هیچ داده‌ای نبود."""
    try:
        df = read_daily_history(commodity)
        if df is not None and not df.empty:
            return df
        logger.warning(f"⚠️ [{commodity}] تاریخچه‌ی روزانه خالی بود — از تب اصلی خونده می‌شه")
    except Exception as e:
        logger.warning(f"⚠️ [{commodity}] خواندن تاریخچه‌ی روزانه شکست خورد ({e}) — از تب اصلی خونده می‌شه")
    return _daily_closes_from_raw(commodity)


# ════════════════════════════════════════════════════════════════
# 🗂️ ذخیره‌گاه کوچک وضعیت (تب «State»)
# ════════════════════════════════════════════════════════════════
# وضعیت هشدارها و چند وضعیت دیگه‌ی ربات تو این تب ذخیره می‌شه (قبلاً تو Gist؛ سهمیه‌ی API گیت‌هاب تموم می‌شد و نوشتن شکست می‌خورد). اگه نوشتنش شکست بخوره، وضعیت «ارسال‌شده» ذخیره نمی‌شه و همون هشدار هر دقیقه
# دوباره می‌ره (اسپم). برای همین یک کپی دوم تو یک سلول این تب نگه‌داری می‌شه (دامنه‌ی خرابی مستقل از GitHub).

STATE_SHEET_NAME = "State"
_STATE_CELLS = {                        # هر کلید یک سلول؛ کلید جدید = سلول جدید (با utils/state_store.GIST_FILES هم‌کلید)
    "alert_status": "A1",
    "error_notify_state": "A2",
    "daily_maintenance": "A3",
    "sarane_kharid_baseline": "A4",
    "sarane_forosh_baseline": "A5",
    "message_id": "A6",
}
_STATE_CELL_LIMIT = 45_000              # حد گوگل ۵۰٬۰۰۰ کاراکتر برای هر سلوله


@_locked
def read_state_json(name):
    """Returns: (data, state) — state: "ok" | "missing" (سلول خالی/تب جدید) | "error" (خواندن/پارس ناموفق)"""
    try:
        service = get_sheets_service()
        _ensure_sheet_tab(service, STATE_SHEET_NAME)
        got = service.spreadsheets().values().get(
            spreadsheetId=SHEET_ID, range=f"{STATE_SHEET_NAME}!{_STATE_CELLS[name]}",
        ).execute(num_retries=3).get('values')
        if not got or not got[0] or not str(got[0][0]).strip():
            return None, "missing"
        return json.loads(got[0][0]), "ok"
    except Exception as e:
        logger.warning(f"⚠️ خواندن وضعیت «{name}» از تب {STATE_SHEET_NAME} ناموفق: {type(e).__name__}: {e}")
        return None, "error"


@_locked
def write_state_json(name, data):
    """وضعیت رو تو سلول تب State می‌نویسه. True = موفق."""
    try:
        text = json.dumps(data, ensure_ascii=False)
        if len(text) > _STATE_CELL_LIMIT:
            logger.error(f"❌ وضعیت «{name}» ({len(text)} کاراکتر) از حد یک سلول بزرگ‌تره — تو {STATE_SHEET_NAME} ذخیره نشد")
            return False
        service = get_sheets_service()
        _ensure_sheet_tab(service, STATE_SHEET_NAME)
        service.spreadsheets().values().update(
            spreadsheetId=SHEET_ID, range=f"{STATE_SHEET_NAME}!{_STATE_CELLS[name]}",
            valueInputOption='RAW', body={'values': [[text]]},
        ).execute(num_retries=3)
        return True
    except Exception as e:
        logger.warning(f"⚠️ نوشتن وضعیت «{name}» تو تب {STATE_SHEET_NAME} ناموفق: {type(e).__name__}: {e}")
        return False
