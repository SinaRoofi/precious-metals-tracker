# utils/alerts.py

import copy
import logging
import time
import requests
import pandas as pd
from datetime import datetime
import pytz
import jdatetime
from config import (
    is_force_run,
    ESKEH_SLUG, ESKEH_ACTIVE, ESKEH_RIAL_SCALE, ESKEH_PRICE_ALERT,
    DOLLAR_HIGH,
    DOLLAR_LOW,
    SHAMS_HIGH,
    SHAMS_LOW,
    GOLD_HIGH,
    GOLD_LOW,
    SILVER_SHAMS_HIGH,
    SILVER_SHAMS_LOW,
    SILVER_HIGH,
    SILVER_LOW,
    BULLION_ASSET,
    ALERT_THRESHOLD_PERCENT,
    EKHTELAF_THRESHOLD,
    BUBBLE_SHARP_CHANGE_THRESHOLD,
    BUBBLE_ZERO_DEAD_BAND,
    SESSION_WARMUP_RUNS,
    HARD_SIGNAL_BUBBLE_THRESHOLD,
    HARD_SIGNAL_PERSIST_RUNS,
    HARD_SIGNAL_COOLDOWN_MIN,
    FUND_PRICE_ALERTS,
    ALERT_STATUS_FILE,
    SARANE_KHARID_BASELINE_FILE,
    SARANE_FOROSH_BASELINE_FILE,
    ALERT_CHANNEL_HANDLE,
    REQUEST_TIMEOUT,
    TIMEZONE,
    POL_SHARP_CHANGE_THRESHOLD,
    STANDARD_HEADER,
    SARANE_KHARID_MA_DAYS,
    SARANE_KHARID_MA_MIN_DAYS,
    SARANE_KHARID_SPIKE_MULTIPLIER,
    SARANE_FOROSH_SPIKE_MULTIPLIER,
    TRADE_VALUE_ABOVE_AVG_MULTIPLIER,
    TRADE_VALUE_SPIKE_MULTIPLIER,
    TRADE_VALUE_DOD_GROWTH_THRESHOLD,
    TRADE_VALUE_SHARP_CHANGE_RATIO,
    TRADE_VALUE_AVG_CROSS_BAND,
    DAY_MOVE_ALERT_PERCENT,
    DAY_MOVE_REPEAT_EVERY_STEP,
    DAY_MOVE_HYSTERESIS_PERCENT,
    MONEY_POWER_STRONG_PCT,
    MONEY_POWER_MIN_VALUE_RATIO,
    MONEY_POWER_HYSTERESIS,
    CURRENT_HOLDING,
    SWITCH_FEE_BUY,
    SWITCH_FEE_SELL,
    SWITCH_MIN_REAL_GAIN,
    SWITCH_DEST_BELOW_AVG_MARGIN,
    SWITCH_HYSTERESIS,
    SWITCH_REALERT_MIN_IMPROVEMENT,
    SWITCH_TOP_N,
)
from utils.sheets_storage import read_from_sheets
from utils.data_processor import weighted_mean
from utils import gist_store


# ✅ کش محلی store‌های baseline (سرانه خرید/فروش) برای جلوگیری از reset در صورت خطای Gist
_BASELINE_CACHE = {"kharid_baseline": None, "forosh_baseline": None}

# هشدار «نوسان نسبت به ران قبل» (دلار/اونس) فقط وقتی معتبره که ردیف قبلی مال همین روز و نزدیک باشه.
# تریگر هر ۱ دقیقه‌ست؛ بیشتر از این فاصله (تأخیر GitHub/قطعی) یعنی «۱ دقیقه پیش» دیگه درست نیست.
PRICE_ALERT_MAX_GAP_MIN = 10

logger = logging.getLogger(__name__)

COMMODITY_LABEL = {"gold": "طلا", "silver": "نقره"}

THRESHOLDS = {
    "gold": {"ounce_high": GOLD_HIGH, "ounce_low": GOLD_LOW,
             "shams_high": SHAMS_HIGH, "shams_low": SHAMS_LOW},
    "silver": {"ounce_high": SILVER_HIGH, "ounce_low": SILVER_LOW,
               "shams_high": SILVER_SHAMS_HIGH, "shams_low": SILVER_SHAMS_LOW},
}

# ✅ کش محلی برای جلوگیری از reset در صورت خطای Gist
ALERT_STATUS_CACHE = None

# FORCE_RUN: چیزی تو Gist نوشته نمی‌شه، ولی مقدارِ «ذخیره‌شده» تو حافظه می‌مونه و getter ها همون رو
# برمی‌گردونن تا چک‌های پشت‌سرهمِ همین ران مثل ران عادی (که بین‌شون Gist رو دوباره می‌خونه) رفتار کنن.
_FORCE_RUN_SAVED = set()


# ════════════════════════════════════════════════════════════════
# تابع کمکی برای تبدیل به تاریخ شمسی
# ════════════════════════════════════════════════════════════════


def get_jalali_timestamp(dt):
    """تبدیل datetime به تاریخ و ساعت شمسی"""
    j = jdatetime.datetime.fromgregorian(datetime=dt)
    return j.strftime("%Y/%m/%d - %H:%M")


def _pct_change(current, reference, skip_zero=False):
    """درصد تغییر current نسبت به reference؛ None اگه هرکدوم نامعتبر باشه.
    skip_zero=True: تغییر دقیقاً صفر هم None می‌شه (برای وقتی که مرجع جایگزین
    قیمت فعلی شده و تغییر صفر ساختگیه)."""
    try:
        if current is None or reference is None or pd.isna(current) or pd.isna(reference):
            return None
        if reference <= 0:
            return None
        pct = (current - reference) / reference * 100
        if skip_zero and abs(pct) < 1e-12:
            return None
        return float(pct)
    except (TypeError, ValueError):
        return None


def _weighted_avg_bubble(df_funds):
    """میانگین وزنی (به ارزش معاملات) avg_monthly_bubble؛ ردیف‌های ناقص کنار گذاشته
    می‌شن (هم از صورت، هم از وزن). None اگه چیزی برای محاسبه نباشه."""
    try:
        if df_funds is None or df_funds.empty or "avg_monthly_bubble" not in df_funds.columns:
            return None
        avg = pd.to_numeric(df_funds["avg_monthly_bubble"], errors="coerce")
        val = pd.to_numeric(df_funds["value"], errors="coerce")
        mask = avg.notna() & val.notna()
        weight = val[mask].sum()
        if weight <= 0:
            return None
        return float((avg[mask] * val[mask]).sum() / weight)
    except Exception:
        return None


def _nz(x, nd=0):
    """صفر منفی رو به صفر معمولی تبدیل می‌کنه: مقداری که بعد از گرد کردن به nd رقم صفر می‌شه
    (مثلاً −0.003) با فرمت {:+.2f} «−0.00» چاپ می‌شه؛ بعد از این «+0.00» چاپ می‌شه."""
    try:
        if x is not None and round(x, nd) == 0:
            return 0.0
    except TypeError:
        pass
    return x


def _sign_dot(x):
    """🟢 برای مثبت، 🔴 برای منفی، ⚪ برای صفر."""
    return "🟢" if x > 0 else ("🔴" if x < 0 else "⚪")


def _fmt_pol(x, sign=True, short=False):
    """پول حقیقی (ورودی بر حسب میلیارد تومان) با واحد مناسب: تا ۹۹۹ میلیون تومان به «میلیون»،
    از ۱ میلیارد به بالا «میلیارد» (قدرمطلق < ۱۰ دو رقم اعشار، وگرنه صحیح). زیر ۱ میلیون: «کمتر از ۱ میلیون»."""
    m = round(x * 1000)
    if m == 0:
        return "کمتر از ۱ میلیون تومان" if not short else "کمتر از ۱ م.ت"
    s = "+" if sign and x > 0 else ("-" if x < 0 else "")
    if abs(m) < 1000:
        num, unit = f"{abs(m):,}", ("م.ت" if short else "میلیون تومان")
    else:
        d = 2 if abs(x) < 10 else 0
        num, unit = f"{abs(x):,.{d}f}", ("ب.ت" if short else "میلیارد تومان")
    return f"{s}{num} {unit}"


def _fmt_mt(x, sign=True, decimals=0):
    """سرانه/اختلاف سرانه (ورودی بر حسب میلیون تومان — در data_processor با ÷۱۰^۷ از ریال ساخته می‌شه):
    تا ۹۹۹ میلیون «میلیون تومان» با decimals رقم اعشار، از ۱٬۰۰۰ میلیون به بالا «میلیارد تومان»."""
    if abs(round(x, decimals)) >= 1000:
        return _fmt_pol(x / 1000, sign=sign)
    r = round(x, decimals)
    s = "+" if sign and r > 0 else ("-" if r < 0 else "")
    return f"{s}{abs(r):,.{decimals}f} میلیون تومان"


def _avg_bubble_line(avg_bubble):
    """خط «میانگین ماهانه حباب» برای ته پیام‌ها؛ رشته‌ی خالی اگه مقدار نامعتبر باشه."""
    if avg_bubble is None or pd.isna(avg_bubble):
        return ""
    return f"\n📊 میانگین ماهانه حباب: {_nz(avg_bubble, 2):+.2f}%"


def _fund_bubble_lines(row, title="حباب صندوق"):
    """خطوط حباب و میانگین ماهانه‌ی حباب یک صندوق (برای پیام‌های مربوط به صندوق)."""
    try:
        bubble = pd.to_numeric(row.get("nominal_bubble"), errors="coerce")
        avg = pd.to_numeric(row.get("avg_monthly_bubble"), errors="coerce")
    except Exception:
        return ""
    if pd.isna(bubble):
        return ""
    if pd.isna(avg):
        return f"🫧 {title}: {bubble:+.2f}%"
    return f"🫧 {title}: {bubble:+.2f}% (میانگین ماهانه {avg:+.2f}%)"


def _default_alert_status():
    status = {"dollar": "normal"}
    for c in ("gold", "silver"):
        status[f"{c}_shams"] = "normal"
        status[f"{c}_ounce"] = "normal"
        status[f"{c}_bubble"] = "normal"
        status[f"{c}_pol_hagigi"] = "normal"
        status[f"{c}_hard_signal"] = "normal"
        status[f"{c}_sarane_kharid_spike"] = "normal"
        status[f"{c}_sarane_forosh_spike"] = "normal"
        status[f"{c}_trade_value_level"] = "normal"
        status[f"{c}_trade_value_dod_growth"] = "normal"
        status[f"{c}_trade_value_avg_cross"] = "normal"
        status[f"{c}_money_power_signal"] = "normal"
        status[f"{c}_switch_signal"] = "normal"
    for symbol in FUND_PRICE_ALERTS:
        status[f"fund_{symbol}"] = "normal"
    status["eskeh_price"] = "normal"
    return status


# ════════════════════════════════════════════════════════════════
# مدیریت Gist
# ════════════════════════════════════════════════════════════════


def get_alert_status():
    """دریافت وضعیت هشدارها از Gist (با retry، از utils/gist_store).

    خروجی None یعنی «نتونستیم وضعیت واقعی رو بخونیم» (خطای شبکه/HTTP، بدون کش):
    caller باید هشدارها رو این ران رد کنه. برگردوندن وضعیتِ پیش‌فرض (همه normal) در این حالت
    باعث ارسال دوباره‌ی همه‌ی هشدارهای فعال و بازنویسی Gist با وضعیت ریست‌شده می‌شد.
    """
    global ALERT_STATUS_CACHE

    if is_force_run() and "alert_status" in _FORCE_RUN_SAVED:
        return copy.deepcopy(ALERT_STATUS_CACHE)

    if not gist_store.is_configured():
        logger.warning("GIST_ID یا GIST_TOKEN تنظیم نشده است")
        return ALERT_STATUS_CACHE or _default_alert_status()

    status, state = gist_store.read_json(ALERT_STATUS_FILE, "خواندن alert_status")

    if state == "ok" and isinstance(status, dict):
        for key in _default_alert_status():
            status.setdefault(key, "normal")
        ALERT_STATUS_CACHE = status
        return status

    if state == "missing":
        # گیست هست ولی فایل وضعیت هنوز ساخته نشده (اولین استفاده) → وضعیت پیش‌فرض واقعیه
        default = _default_alert_status()
        ALERT_STATUS_CACHE = default
        return default

    logger.error(f"خواندن alert_status ناموفق بود (state={state})")
    if ALERT_STATUS_CACHE:
        logger.info("استفاده از کش محلی")
        return ALERT_STATUS_CACHE
    return None


def save_alert_status(status):
    """ذخیره وضعیت هشدارها در Gist"""
    global ALERT_STATUS_CACHE

    if is_force_run():
        ALERT_STATUS_CACHE = copy.deepcopy(status)
        _FORCE_RUN_SAVED.add("alert_status")
        logger.warning("🧪 FORCE_RUN: alert_status تو Gist ذخیره نشد (فقط تو حافظه‌ی این اجرا)")
        return

    if not gist_store.is_configured():
        return

    if gist_store.write_json(ALERT_STATUS_FILE, status, "ذخیره alert_status"):
        ALERT_STATUS_CACHE = status
    else:
        logger.error("ذخیره alert_status ناموفق بود — هشدارهای تکراری محتمله")


# ════════════════════════════════════════════════════════════════
# وضعیت قبلی از شیت (per-commodity — تب Gold یا Silver)
# ════════════════════════════════════════════════════════════════


def get_previous_state_from_sheet(commodity):
    """دریافت وضعیت قبلی یک کالا با بررسی فاصله زمانی، از تب مربوطه در شیت"""
    empty = {
        "dollar_price": None,
        "shams_price": None,
        "global_price": None,
        "ekhtelaf_sarane": None,
        "bubble_weighted": None,
        "pol_hagigi": None,
        "same_day": None,
        "trade_value": None,
        "run_index": 99,   # شماره‌ی ران امروز (1 = اولین ران روز)؛ 99 = نامشخص/عادی
        "time_diff_min": None,  # فاصله‌ی ردیف قبلی تا ردیف فعلی (دقیقه)؛ None = نامشخص
    }

    try:
        rows = read_from_sheets(commodity, limit=3)

        if len(rows) < 2:
            logger.warning(f"[{commodity}] داده کافی برای مقایسه نیست")
            return empty

        prev_row = rows[-2]
        last_row = rows[-1]

        same_day = None
        run_index = 99
        time_diff = None
        try:
            prev_time = datetime.strptime(prev_row[0][:19], "%Y-%m-%d %H:%M:%S")
            last_time = datetime.strptime(last_row[0][:19], "%Y-%m-%d %H:%M:%S")
            time_diff = (last_time - prev_time).total_seconds() / 60
            same_day = prev_time.date() == last_time.date()

            # شماره‌ی ران امروز: ردیف قبلی روز دیگه‌ست → ران ۱؛ ردیف قبلی اولین ردیف امروزه → ران ۲
            if not same_day:
                run_index = 1
            elif len(rows) < 3:
                run_index = 2
            else:
                try:
                    before = datetime.strptime(rows[-3][0][:19], "%Y-%m-%d %H:%M:%S")
                    run_index = 2 if before.date() != last_time.date() else 3
                except Exception:
                    run_index = 3

            if time_diff > 10:
                logger.warning(
                    f"⚠️ [{commodity}] فاصله زمانی غیرعادی: {time_diff:.1f} دقیقه (انتظار: ~۱ دقیقه)"
                )
            else:
                logger.debug(f"✓ [{commodity}] فاصله زمانی: {time_diff:.1f} دقیقه")

        except Exception as e:
            logger.warning(f"[{commodity}] نمی‌تونم فاصله زمانی رو بررسی کنم: {e}")

        return {
            "dollar_price": (
                float(prev_row[2]) if len(prev_row) > 2 and prev_row[2] else None
            ),
            "shams_price": (
                float(prev_row[3]) if len(prev_row) > 3 and prev_row[3] else None
            ),
            "global_price": (
                float(prev_row[1]) if len(prev_row) > 1 and prev_row[1] else None
            ),
            "ekhtelaf_sarane": (
                float(prev_row[11]) if len(prev_row) > 11 and prev_row[11] else None
            ),
            "bubble_weighted": (
                float(prev_row[8]) if len(prev_row) > 8 and prev_row[8] else None
            ),
            "pol_hagigi": (
                float(prev_row[12]) if len(prev_row) > 12 and prev_row[12] else None
            ),
            "same_day": same_day,
            "trade_value": (
                float(prev_row[14]) if len(prev_row) > 14 and prev_row[14] else None
            ),
            "run_index": run_index,
            "time_diff_min": time_diff,
        }

    except Exception as e:
        logger.error(f"[{commodity}] خطا در خواندن وضعیت قبلی: {e}")
        return empty


# ════════════════════════════════════════════════════════════════
# میانگین چند روزه‌ی سرانه خرید بازار (برای هشدار جهش)
# ════════════════════════════════════════════════════════════════


def _default_sarane_kharid_baseline_store():
    return {c: {"date": None, "baseline": None} for c in ("gold", "silver")}


def _default_sarane_forosh_baseline_store():
    return {c: {"date": None, "baseline": None} for c in ("gold", "silver")}


def _get_baseline_store(cache_key, filename, label, default_fn):
    """خواندن یک store‌ی baseline از Gist (فایل جدا، مستقل از alert_status.json) با fallback به کش محلی.
    (قبلاً این منطق برای سرانه خرید و فروش دو بار کپی شده بود.)"""
    if is_force_run() and cache_key in _FORCE_RUN_SAVED:
        return copy.deepcopy(_BASELINE_CACHE[cache_key])

    if not gist_store.is_configured():
        logger.warning("GIST_ID یا GIST_TOKEN تنظیم نشده است")
        return _BASELINE_CACHE[cache_key] or default_fn()

    store, state = gist_store.read_json(filename, f"خواندن {label}")

    if state == "ok" and isinstance(store, dict):
        for key in default_fn():
            store.setdefault(key, {"date": None, "baseline": None})
        _BASELINE_CACHE[cache_key] = store
        return store

    if state != "missing":
        logger.error(f"خطا در خواندن {label} (state={state})")
        if _BASELINE_CACHE[cache_key]:
            logger.info(f"استفاده از کش محلی {label}")
            return _BASELINE_CACHE[cache_key]

    default = default_fn()
    _BASELINE_CACHE[cache_key] = default
    return default


def _save_baseline_store(cache_key, filename, label, store):
    if is_force_run():
        _BASELINE_CACHE[cache_key] = copy.deepcopy(store)
        _FORCE_RUN_SAVED.add(cache_key)
        logger.warning(f"🧪 FORCE_RUN: {label} تو Gist ذخیره نشد (فقط تو حافظه‌ی این اجرا)")
        return

    if not gist_store.is_configured():
        return

    if gist_store.write_json(filename, store, f"ذخیره {label}"):
        _BASELINE_CACHE[cache_key] = store
    else:
        logger.error(f"ذخیره {label} ناموفق بود")


def get_sarane_kharid_baseline_store():
    """baseline سرانه خرید از Gist (فایل SARANE_KHARID_BASELINE_FILE)."""
    return _get_baseline_store("kharid_baseline", SARANE_KHARID_BASELINE_FILE,
                               "sarane_kharid_baseline", _default_sarane_kharid_baseline_store)


def save_sarane_kharid_baseline_store(store):
    """ذخیره‌ی store در Gist — فایل جدا از alert_status.json."""
    _save_baseline_store("kharid_baseline", SARANE_KHARID_BASELINE_FILE, "sarane_kharid_baseline", store)


def get_sarane_kharid_baseline(commodity):
    """
    میانگین سرانه خرید وزنی بازار روی آخرین SARANE_KHARID_MA_DAYS روز کاری «بسته»
    (یعنی به‌جز امروز) را برمی‌گرداند.

    محاسبه‌ی سنگین (خواندن کل تاریخچه‌ی Sheets) فقط یک‌بار در روز انجام می‌شود:
    نتیجه با تاریخ امروز در Gist ذخیره می‌شود، و تا وقتی تاریخ ذخیره‌شده هنوز
    امروز است، هر بار (حتی هر ۱ دقیقه) فقط همون مقدار ذخیره‌شده از Gist خونده
    می‌شود — نه کل شیت. اولین ران هر روز (که تاریخ ذخیره‌شده قدیمی/خالی است)
    محاسبه را دوباره انجام می‌دهد و baseline جدید را برای بقیه‌ی همون روز ذخیره
    می‌کند.

    Returns:
        float | None — None یعنی هنوز baseline معتبری محاسبه نشده
        (کمتر از SARANE_KHARID_MA_MIN_DAYS روز تاریخچه‌ی بسته موجود است).
    """
    tz = pytz.timezone(TIMEZONE)
    today = datetime.now(tz).date()
    today_str = today.isoformat()

    store = get_sarane_kharid_baseline_store()
    entry = store.get(commodity, {"date": None, "baseline": None})

    if entry.get("date") == today_str and entry.get("baseline") is not None:
        return entry["baseline"]

    baseline = _compute_sarane_kharid_baseline(commodity, today)

    store[commodity] = {"date": today_str, "baseline": baseline}
    save_sarane_kharid_baseline_store(store)

    return baseline


def _compute_sarane_kharid_baseline(commodity, today):
    """محاسبه‌ی واقعی میانگین (بدون کش/Gist) — یک‌بار در روز از get_sarane_kharid_baseline صدا زده می‌شود."""
    try:
        rows = read_from_sheets(commodity)
        if not rows:
            return None

        df = pd.DataFrame(rows, columns=STANDARD_HEADER)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df["sarane_kharid_weighted"] = pd.to_numeric(
            df["sarane_kharid_weighted"], errors="coerce"
        )
        df = df.dropna(subset=["timestamp", "sarane_kharid_weighted"])
        if df.empty:
            return None

        df["date"] = df["timestamp"].dt.date

        # یک ردیف در روز (آخرین snapshot همون روز)، فقط روزهای قبل از امروز
        daily = (
            df[df["date"] < today]
            .sort_values("timestamp")
            .groupby("date", as_index=False)
            .last()
            .sort_values("date")
        )

        if len(daily) < SARANE_KHARID_MA_MIN_DAYS:
            logger.debug(
                f"[{commodity}] تاریخچه‌ی کافی برای میانگین سرانه خرید نیست "
                f"({len(daily)} روز < حداقل {SARANE_KHARID_MA_MIN_DAYS} روز)"
            )
            return None

        window = daily["sarane_kharid_weighted"].tail(SARANE_KHARID_MA_DAYS)
        return float(window.mean())

    except Exception as e:
        logger.error(f"[{commodity}] خطا در محاسبه‌ی میانگین سرانه خرید: {e}")
        return None


# ════════════════════════════════════════════════════════════════
# میانگین چند روزه‌ی سرانه فروش (برای خط «سرانه فروش» در کپشن)
# دقیقاً هم‌الگوی بلوک سرانه خرید بالا — فایل Gist جدا (SARANE_FOROSH_BASELINE_FILE)
# و کش محلی جدا، تا به baseline سرانه خرید (که هشدار جهش ازش استفاده می‌کنه) دست نخوره.
#
# ⚠️ نکته‌ی علامت: main.py مقدار سرانه فروش رو با علامت منفی تو شیت ذخیره می‌کنه
# (`"sarane_forosh_w": -sarane_forosh_w`؛ برای نمودارهای هفتگی/ماهانه که سرانه فروش
# رو زیر خط صفر می‌کشن). این baseline از همون ستون شیت می‌خونه، پس قبل از برگردوندن
# علامتش رو برمی‌گردونیم مثبت — چون مقدار لحظه‌ای سرانه فروش تو کپشن (که مستقیم از
# Fund_df محاسبه می‌شه، نه از شیت) همیشه مثبته و باید با baseline هم‌علامت باشه.
# ════════════════════════════════════════════════════════════════

SARANE_FOROSH_BASELINE_CACHE = None


def get_sarane_forosh_baseline_store():
    """baseline سرانه فروش از Gist (فایل SARANE_FOROSH_BASELINE_FILE)."""
    return _get_baseline_store("forosh_baseline", SARANE_FOROSH_BASELINE_FILE,
                               "sarane_forosh_baseline", _default_sarane_forosh_baseline_store)


def save_sarane_forosh_baseline_store(store):
    """ذخیره‌ی store در فایل Gist جدای SARANE_FOROSH_BASELINE_FILE (با اولین PATCH موفق خودکار ساخته می‌شه)."""
    _save_baseline_store("forosh_baseline", SARANE_FOROSH_BASELINE_FILE, "sarane_forosh_baseline", store)


def get_sarane_forosh_baseline(commodity):
    """
    میانگین وزنی «سرانه فروش» بازار (به‌صورت مثبت) روی آخرین SARANE_KHARID_MA_DAYS روز
    کاری «بسته» را برمی‌گرداند — مثل get_sarane_kharid_baseline، همون کش روزانه‌ی Gist.

    Returns:
        float | None — None یعنی هنوز baseline معتبری محاسبه نشده.
    """
    tz = pytz.timezone(TIMEZONE)
    today = datetime.now(tz).date()
    today_str = today.isoformat()

    store = get_sarane_forosh_baseline_store()
    entry = store.get(commodity, {"date": None, "baseline": None})

    if entry.get("date") == today_str and entry.get("baseline") is not None:
        return entry["baseline"]

    baseline = _compute_sarane_forosh_baseline(commodity, today)

    store[commodity] = {"date": today_str, "baseline": baseline}
    save_sarane_forosh_baseline_store(store)

    return baseline


def _compute_sarane_forosh_baseline(commodity, today):
    """محاسبه‌ی واقعی میانگین (بدون کش/Gist) — یک‌بار در روز از get_sarane_forosh_baseline صدا زده می‌شود."""
    try:
        rows = read_from_sheets(commodity)
        if not rows:
            return None

        df = pd.DataFrame(rows, columns=STANDARD_HEADER)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df["sarane_forosh_weighted"] = pd.to_numeric(
            df["sarane_forosh_weighted"], errors="coerce"
        )
        df = df.dropna(subset=["timestamp", "sarane_forosh_weighted"])
        if df.empty:
            return None

        df["date"] = df["timestamp"].dt.date

        daily = (
            df[df["date"] < today]
            .sort_values("timestamp")
            .groupby("date", as_index=False)
            .last()
            .sort_values("date")
        )

        if len(daily) < SARANE_KHARID_MA_MIN_DAYS:
            logger.debug(
                f"[{commodity}] تاریخچه‌ی کافی برای میانگین سرانه فروش نیست "
                f"({len(daily)} روز < حداقل {SARANE_KHARID_MA_MIN_DAYS} روز)"
            )
            return None

        window = daily["sarane_forosh_weighted"].tail(SARANE_KHARID_MA_DAYS)
        # تو شیت منفی ذخیره شده (نگاه کن به یادداشت بالای این بلوک) — برمی‌گردونیم مثبت
        return -float(window.mean())

    except Exception as e:
        logger.error(f"[{commodity}] خطا در محاسبه‌ی میانگین سرانه فروش: {e}")
        return None


def check_sarane_kharid_spike_alert(
    bot_token, chat_id, current_sarane_kharid, baseline, status, tz, now, commodity, label
):
    """
    بررسی و ارسال هشدار جهش سرانه خرید بازار: وقتی سرانه خرید فعلی حداقل
    SARANE_KHARID_SPIKE_MULTIPLIER برابر میانگین SARANE_KHARID_MA_DAYS روزه شود.

    state-based (مثل آستانه‌های قیمتی) — فقط موقع ورود به حالت «جهش» پیام
    می‌رود و دوباره وقتی نسبت به زیر آستانه برگشت، وضعیت به normal ریست می‌شود
    (بدون پیام)، تا هر بار که مقدار بالای آستانه می‌ماند اسپم نشود.

    باید baseline > 0 باشد؛ در غیر این صورت نسبت «دو برابر شدن» بی‌معنی است
    (میانگین پایه صفر/منفی) و بررسی رد می‌شود.
    """
    status_key = f"{commodity}_sarane_kharid_spike"

    if baseline is None or baseline <= 0:
        logger.warning(
            f"⚠️ [{commodity}] بررسی جهش سرانه خرید رد شد — baseline نامعتبر است "
            f"(baseline={baseline}). فعلی: {current_sarane_kharid:,.2f}. "
            f"ممکن است تاریخچه‌ی کافی (حداقل {SARANE_KHARID_MA_MIN_DAYS} روز) در Sheets نباشد، "
            f"یا خواندن Gist/Sheets خطا داده باشد — لاگ‌های بالاتر را چک کن."
        )
        return False

    ratio = current_sarane_kharid / baseline
    logger.info(
        f"📊 [{commodity}] سرانه خرید: فعلی {current_sarane_kharid:,.2f} | "
        f"میانگین {SARANE_KHARID_MA_DAYS}روزه {baseline:,.2f} | "
        f"نسبت {ratio:.2f}× (آستانه {SARANE_KHARID_SPIKE_MULTIPLIER:.1f}×)"
    )

    is_spike = current_sarane_kharid >= baseline * SARANE_KHARID_SPIKE_MULTIPLIER

    if is_spike:
        if status[status_key] != "spike":
            send_sarane_kharid_spike_alert(
                bot_token, chat_id, current_sarane_kharid, baseline, tz, now, label
            )
            status[status_key] = "spike"
            logger.info(
                f"🚀 [{commodity}] جهش سرانه خرید: فعلی {current_sarane_kharid:,.2f} "
                f"≥ {SARANE_KHARID_SPIKE_MULTIPLIER:.0f}× میانگین {baseline:,.2f}"
            )
            return True
        return False

    if status[status_key] != "normal":
        status[status_key] = "normal"
        return True

    return False


def send_sarane_kharid_spike_alert(bot_token, chat_id, current_value, baseline, tz, now, label):
    """ارسال هشدار جهش سرانه خرید بازار"""
    ratio = current_value / baseline if baseline else 0

    main_text = f"""
🚀 هشدار جهش سرانه خرید صندوق‌های {label}

📊 سرانه خرید فعلی: {_fmt_mt(current_value, False, 2)}
📉 میانگین {SARANE_KHARID_MA_DAYS} روزه: {_fmt_mt(baseline, False, 2)}
✖️ نسبت: {ratio:,.2f} برابر
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def check_sarane_forosh_spike_alert(
    bot_token, chat_id, current_sarane_forosh, baseline, status, tz, now, commodity, label
):
    """
    عیناً هم‌الگوی check_sarane_kharid_spike_alert بالا، فقط برای سرانه فروش —
    وقتی سرانه فروش فعلی حداقل SARANE_FOROSH_SPIKE_MULTIPLIER برابر میانگین
    SARANE_KHARID_MA_DAYS روزه‌ش بشه، هشدار می‌ره. state-based، فقط موقع ورود
    به حالت «جهش» پیام می‌ره.

    current_sarane_forosh و baseline باید هر دو مثبت باشن (مثل سرانه خرید) —
    baseline از get_sarane_forosh_baseline میاد که خودش قبلاً علامتش رو
    نسبت به ستون شیت (که منفی ذخیره می‌شه) برگردونده مثبت.
    """
    status_key = f"{commodity}_sarane_forosh_spike"

    if baseline is None or baseline <= 0:
        logger.warning(
            f"⚠️ [{commodity}] بررسی جهش سرانه فروش رد شد — baseline نامعتبر است "
            f"(baseline={baseline}). فعلی: {current_sarane_forosh:,.2f}. "
            f"ممکن است تاریخچه‌ی کافی (حداقل {SARANE_KHARID_MA_MIN_DAYS} روز) در Sheets نباشد، "
            f"یا خواندن Gist/Sheets خطا داده باشد — لاگ‌های بالاتر را چک کن."
        )
        return False

    ratio = current_sarane_forosh / baseline
    logger.info(
        f"📊 [{commodity}] سرانه فروش: فعلی {current_sarane_forosh:,.2f} | "
        f"میانگین {SARANE_KHARID_MA_DAYS}روزه {baseline:,.2f} | "
        f"نسبت {ratio:.2f}× (آستانه {SARANE_FOROSH_SPIKE_MULTIPLIER:.1f}×)"
    )

    is_spike = current_sarane_forosh >= baseline * SARANE_FOROSH_SPIKE_MULTIPLIER

    if is_spike:
        if status[status_key] != "spike":
            send_sarane_forosh_spike_alert(
                bot_token, chat_id, current_sarane_forosh, baseline, tz, now, label
            )
            status[status_key] = "spike"
            logger.info(
                f"🚀 [{commodity}] جهش سرانه فروش: فعلی {current_sarane_forosh:,.2f} "
                f"≥ {SARANE_FOROSH_SPIKE_MULTIPLIER:.0f}× میانگین {baseline:,.2f}"
            )
            return True
        return False

    if status[status_key] != "normal":
        status[status_key] = "normal"
        return True

    return False


def send_sarane_forosh_spike_alert(bot_token, chat_id, current_value, baseline, tz, now, label):
    """ارسال هشدار جهش سرانه فروش بازار"""
    ratio = current_value / baseline if baseline else 0

    main_text = f"""
📉 هشدار جهش سرانه فروش صندوق‌های {label}

📊 سرانه فروش فعلی: {_fmt_mt(current_value, False, 2)}
📈 میانگین {SARANE_KHARID_MA_DAYS} روزه: {_fmt_mt(baseline, False, 2)}
✖️ نسبت: {ratio:,.2f} برابر
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# 💹 هشدار ارزش معاملات — نسبت به میانگین ماهانه‌ی زنده (avg_monthly_value از Fund_df،
# دقیقاً همون فیلدی که در telegram_sender.py برای کپشن استفاده می‌شه، نه baseline
# جدا محاسبه‌شده) — دو سطح + رشد روز به روز + جهش ناگهانی بین دو خوانش پیاپی
# ════════════════════════════════════════════════════════════════

# سطوح به ترتیب صعودی — ترتیب مهمه چون موقع جهش چندسطحی، پیام‌ها به همین ترتیب
# (اول عبور از میانگین، بعد ۲برابر) ارسال می‌شن تا هیچ سطحی جا نمونه.
_TRADE_VALUE_LEVELS = [
    ("above_avg", TRADE_VALUE_ABOVE_AVG_MULTIPLIER, "send_trade_value_above_avg_alert"),
    ("spike_2x", TRADE_VALUE_SPIKE_MULTIPLIER, "send_trade_value_spike_alert"),
]
_TRADE_VALUE_LEVEL_ORDER = ["normal"] + [lvl[0] for lvl in _TRADE_VALUE_LEVELS]


def _format_avg_lines(weekly_avg, monthly_avg, decimals=1):
    """
    خطوط میانگین هفتگی (۵ روزه) و ماهانه (۲۰ روزه) ارزش معاملات برای پیام‌های هشدار.
    مقدار نامعتبر (None / NaN / ≤۰) بی‌صدا حذف می‌شه تا پیام خراب نشه.
    """
    lines = []
    if weekly_avg is not None and pd.notna(weekly_avg) and weekly_avg > 0:
        lines.append(f"📆 میانگین هفتگی: {weekly_avg:,.{decimals}f} میلیارد تومان")
    if monthly_avg is not None and pd.notna(monthly_avg) and monthly_avg > 0:
        lines.append(f"📊 میانگین ماهانه: {monthly_avg:,.{decimals}f} میلیارد تومان")
    return "\n".join(lines)


def check_trade_value_alerts(bot_token, chat_id, current_trade_value, prev_trade_value,
                              monthly_avg, status, tz, now, commodity, label, same_day=None,
                              weekly_avg=None):
    """
    بررسی و ارسال هشدارهای ارزش معاملات نسبت به میانگین ماهانه‌ی زنده:
      ۱) عبور از میانگین ماهانه (سطح «above_avg»)
      ۲) عبور از ۲ برابر میانگین ماهانه (سطح «spike_2x»)
      ۳) جهش ناگهانی بین دو خوانش پیاپی، نسبت به میانگین ماهانه سنجیده می‌شه
         (نه یه عدد ریالی ثابت، چون مقیاس طلا/نقره فرق داره)، فقط در همون روز
         (same_day=True) مقایسه می‌شه — درست مثل تغییر شدید پول حقیقی.

    ۱ و ۲ حالت‌محورن (مثل جهش سرانه): فقط موقع ورود به سطح بالاتر پیام می‌ره،
    برگشت به زیر آستانه بی‌صدا ریست می‌شه. اگه در یک خوانش مستقیم از «normal»
    به «spike_2x» بپره، هر دو پیام («above_avg» و بعدش «spike_2x») به‌ترتیب
    ارسال می‌شن تا سابقه‌ی عبور از میانگین گم نشه.
    """
    status_key = f"{commodity}_trade_value_level"

    if monthly_avg is None or monthly_avg <= 0:
        logger.debug(
            f"[{commodity}] بررسی ارزش معاملات رد شد — avg_monthly_value نامعتبر است "
            f"({monthly_avg}). فعلی: {current_trade_value:,.0f}"
        )
        return False

    ratio = current_trade_value / monthly_avg
    logger.info(
        f"📊 [{commodity}] ارزش معاملات: فعلی {current_trade_value:,.0f} | "
        f"میانگین ماهانه {monthly_avg:,.0f} | نسبت {ratio:.2f}×"
    )

    current_level = "normal"
    for level_name, multiplier, _ in _TRADE_VALUE_LEVELS:
        if ratio >= multiplier:
            current_level = level_name  # صعودیه، پس بالاترین سطح برنده می‌مونه

    prev_level = status.get(status_key, "normal")
    status_changed = False
    sender_by_name = {
        "send_trade_value_above_avg_alert": send_trade_value_above_avg_alert,
        "send_trade_value_spike_alert": send_trade_value_spike_alert,
    }

    prev_idx = _TRADE_VALUE_LEVEL_ORDER.index(prev_level)
    current_idx = _TRADE_VALUE_LEVEL_ORDER.index(current_level)

    if current_idx > prev_idx:
        for level_name, _, sender_name in _TRADE_VALUE_LEVELS:
            level_idx = _TRADE_VALUE_LEVEL_ORDER.index(level_name)
            if prev_idx < level_idx <= current_idx:
                sender_by_name[sender_name](
                    bot_token, chat_id, current_trade_value, monthly_avg, tz, now, label,
                    weekly_avg=weekly_avg,
                )
        status[status_key] = current_level
        status_changed = True
        logger.info(f"📈 [{commodity}] ارزش معاملات وارد سطح «{current_level}» شد ({ratio:.2f}×)")

    elif current_idx < prev_idx:
        status[status_key] = current_level
        status_changed = True

    if prev_trade_value is not None and same_day is True:
        change = current_trade_value - prev_trade_value
        if change >= monthly_avg * TRADE_VALUE_SHARP_CHANGE_RATIO:
            send_trade_value_sharp_change_alert(
                bot_token, chat_id, prev_trade_value, current_trade_value,
                change, monthly_avg, tz, now, label, weekly_avg=weekly_avg,
            )

    return status_changed


def send_trade_value_above_avg_alert(bot_token, chat_id, current_value, monthly_avg, tz, now, label, weekly_avg=None):
    """ارسال هشدار عبور ارزش معاملات از میانگین ماهانه"""
    ratio = current_value / monthly_avg if monthly_avg else 0

    main_text = f"""
📈 هشدار ارزش معاملات صندوق‌های {label}

ارزش معاملات از میانگین ماهانه عبور کرد.
💰 ارزش معاملات فعلی: {current_value:,.1f} میلیارد تومان
{_format_avg_lines(weekly_avg, monthly_avg)}
✖️ نسبت: {ratio:,.2f} برابر
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_trade_value_spike_alert(bot_token, chat_id, current_value, monthly_avg, tz, now, label, weekly_avg=None):
    """ارسال هشدار جهش ارزش معاملات به ۲ برابر میانگین ماهانه"""
    ratio = current_value / monthly_avg if monthly_avg else 0

    main_text = f"""
🚀 هشدار جهش ارزش معاملات صندوق‌های {label}

ارزش معاملات به {TRADE_VALUE_SPIKE_MULTIPLIER:.0f} برابر میانگین ماهانه رسید.
💰 ارزش معاملات فعلی: {current_value:,.1f} میلیارد تومان
{_format_avg_lines(weekly_avg, monthly_avg)}
✖️ نسبت: {ratio:,.2f} برابر
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_trade_value_sharp_change_alert(bot_token, chat_id, prev_value, curr_value, change, monthly_avg, tz, now, label, weekly_avg=None):
    """ارسال هشدار جهش ناگهانی ارزش معاملات بین دو خوانش پیاپی"""
    change_ratio = (change / monthly_avg * 100) if monthly_avg else 0

    main_text = f"""
🚨 جهش ناگهانی ارزش معاملات صندوق‌های {label} 📈

⏱ افزایش در 1 دقیقه: {change:,.1f} میلیارد تومان ({change_ratio:,.0f}% میانگین ماهانه)
🔴 قبلی: {prev_value:,.1f} میلیارد تومان
🟢 فعلی: {curr_value:,.1f} میلیارد تومان
{_format_avg_lines(weekly_avg, monthly_avg)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# 📅 رشد ارزش معاملات نسبت به روز قبل (day-over-day)
# ════════════════════════════════════════════════════════════════


def get_previous_day_trade_value(commodity, today):
    """
    آخرین (پایانی) مقدار trade_value روز کاری قبل رو برمی‌گردونه — بدون کش،
    چون فقط یه خوندن سبک شیته (نه محاسبه‌ی سنگین روی تاریخچه‌ی بلند مثل baseline).

    Returns:
        float | None
    """
    try:
        rows = read_from_sheets(commodity)
        if not rows:
            return None

        df = pd.DataFrame(rows, columns=STANDARD_HEADER)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df["trade_value"] = pd.to_numeric(df["trade_value"], errors="coerce")
        df = df.dropna(subset=["timestamp", "trade_value"])
        df = df[df["timestamp"].dt.date < today]
        if df.empty:
            return None

        yesterday = df["timestamp"].dt.date.max()
        yesterday_rows = df[df["timestamp"].dt.date == yesterday].sort_values("timestamp")
        return float(yesterday_rows["trade_value"].iloc[-1])

    except Exception as e:
        logger.error(f"[{commodity}] خطا در خواندن ارزش معاملات روز قبل: {e}")
        return None


def check_trade_value_dod_growth_alert(bot_token, chat_id, current_trade_value, prev_day_trade_value,
                                        status, tz, now, commodity, label, same_day=None,
                                        weekly_avg=None, monthly_avg=None):
    """
    بررسی رشد ارزش معاملات امروز (تا این لحظه) نسبت به کل ارزش معاملات دیروز.
    وقتی رشد از TRADE_VALUE_DOD_GROWTH_THRESHOLD (پیش‌فرض ۵۰٪) بیشتر بشه، یه‌بار
    پیام می‌ره (حالت‌محور، مثل بقیه). چون trade_value هر روز از صفر شروع می‌شه،
    وضعیت با شروع هر روز جدید (same_day=False) خودکار ریست می‌شه تا فردا دوباره
    بشه هشدار داد.
    """
    status_key = f"{commodity}_trade_value_dod_growth"

    if same_day is False:
        status[status_key] = "normal"

    if prev_day_trade_value is None or prev_day_trade_value <= 0:
        logger.debug(f"[{commodity}] بررسی رشد روز به روز رد شد — ارزش معاملات دیروز نامعتبر است")
        return False

    growth = (current_trade_value - prev_day_trade_value) / prev_day_trade_value

    if growth >= TRADE_VALUE_DOD_GROWTH_THRESHOLD:
        if status.get(status_key, "normal") != "triggered":
            send_trade_value_dod_growth_alert(
                bot_token, chat_id, current_trade_value, prev_day_trade_value, growth, tz, now, label,
                weekly_avg=weekly_avg, monthly_avg=monthly_avg,
            )
            status[status_key] = "triggered"
            logger.info(f"📅 [{commodity}] رشد روز به روز ارزش معاملات: {growth:+.0%}")
            return True
        return False

    if status.get(status_key, "normal") != "normal":
        status[status_key] = "normal"
        return True

    return False


def send_trade_value_dod_growth_alert(bot_token, chat_id, current_value, prev_day_value, growth, tz, now, label,
                                       weekly_avg=None, monthly_avg=None):
    """ارسال هشدار رشد ارزش معاملات نسبت به روز قبل"""
    main_text = f"""
📅 هشدار رشد ارزش معاملات صندوق‌های {label}
📈 رشد نسبت به کل دیروز: {growth:+.0%}

💰 امروز (تاکنون): {current_value:,.0f} میلیارد تومان
📊 کل دیروز: {prev_day_value:,.0f} میلیارد تومان
{_format_avg_lines(weekly_avg, monthly_avg, decimals=0)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")



# ════════════════════════════════════════════════════════════════
# 📊 شکست میانگین ماهانه‌ی ارزش معاملات توسط میانگین هفتگی (۵ روزه)
# ════════════════════════════════════════════════════════════════


def check_trade_value_avg_cross_alert(bot_token, chat_id, weekly_avg, monthly_avg, current_value,
                                       status, tz, now, commodity, label):
    """
    وقتی میانگین ۵ روزه‌ی ارزش معاملات از میانگین ماهانه (۲۰ روزه) به بالا یا پایین
    عبور کنه، یه‌بار پیام می‌ره (حالت‌محور: "above" / "below").

    ضد پیام کاذب:
      - اولین مشاهده (state=normal) فقط ثبت می‌شه و پیام نمی‌ره، چون عبوری دیده نشده.
      - فاصله‌ی ضد نوسان TRADE_VALUE_AVG_CROSS_BAND: بین (1-band) و (1+band) وضعیت قبلی
        حفظ می‌شه تا چرخیدن دور برابری، پیام تکراری نسازه.
    """
    status_key = f"{commodity}_trade_value_avg_cross"

    def _valid(v):
        return v is not None and pd.notna(v) and v > 0

    if not (_valid(weekly_avg) and _valid(monthly_avg)):
        logger.debug(
            f"[{commodity}] بررسی شکست میانگین ارزش معاملات رد شد — "
            f"هفتگی={weekly_avg} ماهانه={monthly_avg}"
        )
        return False

    ratio = weekly_avg / monthly_avg
    if ratio >= 1 + TRADE_VALUE_AVG_CROSS_BAND:
        side = "above"
    elif ratio <= 1 - TRADE_VALUE_AVG_CROSS_BAND:
        side = "below"
    else:
        return False  # داخل فاصله‌ی ضد نوسان؛ وضعیت قبلی حفظ می‌شه

    prev = status.get(status_key, "normal")
    if side == prev:
        return False

    status[status_key] = side
    if prev == "normal":
        logger.info(f"📌 [{commodity}] وضعیت اولیه‌ی میانگین ۵ روزه نسبت به ماهانه: {side} ({ratio:.2f}×)")
        return True

    send_trade_value_avg_cross_alert(
        bot_token, chat_id, side, weekly_avg, monthly_avg, current_value, tz, now, label,
    )
    logger.info(f"📊 [{commodity}] میانگین ۵ روزه ارزش معاملات {side} میانگین ماهانه شد ({ratio:.2f}×)")
    return True


def send_trade_value_avg_cross_alert(bot_token, chat_id, side, weekly_avg, monthly_avg,
                                      current_value, tz, now, label):
    """ارسال هشدار شکست میانگین ماهانه توسط میانگین ۵ روزه‌ی ارزش معاملات"""
    ratio = weekly_avg / monthly_avg if monthly_avg else 0
    if side == "above":
        title = f"📈 میانگین ارزش معاملات صندوق‌های {label} — شکست رو به بالا 🟢"
        desc = "میانگین ۵ روزه از میانگین ماهانه عبور کرد (رو به بالا)."
    else:
        title = f"📉 میانگین ارزش معاملات صندوق‌های {label} — شکست رو به پایین 🔴"
        desc = "میانگین ۵ روزه به زیر میانگین ماهانه رفت (رو به پایین)."

    lines = [
        title, "", desc,
        f"📆 میانگین ۵ روزه: {weekly_avg:,.1f} میلیارد تومان",
        f"📊 میانگین ماهانه: {monthly_avg:,.1f} میلیارد تومان",
        f"✖️ نسبت ۵ روزه به ماهانه: {ratio:,.2f} برابر",
    ]
    if current_value is not None and pd.notna(current_value) and current_value > 0:
        lines.append(f"💰 ارزش معاملات امروز (تاکنون): {current_value:,.1f} میلیارد تومان")

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, "\n".join(lines) + f"\n{footer}")

# ════════════════════════════════════════════════════════════════
# ارکستراسیون اصلی — یک‌بار به ازای هر کالا در main.py صدا زده می‌شود
# ════════════════════════════════════════════════════════════════
# 💪 قدرت پول: خرید قوی / فروش قوی
# ════════════════════════════════════════════════════════════════


def _money_power_metrics(df_funds):
    """
    قدرت پول برای جمع صندوق‌ها (فقط ردیف‌هایی که هر چهار فیلد معتبر دارن، تا امروز و
    میانگین ۵ روزه روی یک مجموعه حساب بشن):
      power_today = پول حقیقی امروز ÷ ارزش معاملات امروز × ۱۰۰   (هر دو تجمعی تا همین لحظه)
      power_5d    = میانگین پول حقیقی ۵ روزه ÷ میانگین ارزش معاملات ۵ روزه × ۱۰۰ (فقط نمایشی)
      value_ratio = ارزش معاملات امروز ÷ میانگین ارزش معاملات ۵ روزه (برای ضدنویز اول صبح)
    None اگه داده‌ی کافی نباشه.
    """
    cols = ["pol_hagigi", "value", "avg_weekly_value", "avg_money_flow_5"]
    if df_funds is None or df_funds.empty or any(c not in df_funds.columns for c in cols):
        return None
    d = df_funds[cols].apply(pd.to_numeric, errors="coerce").dropna()
    if d.empty:
        return None
    value_today = d["value"].sum()
    avg_value_5 = d["avg_weekly_value"].sum()
    if value_today <= 0 or avg_value_5 <= 0:
        return None
    pol_today = d["pol_hagigi"].sum()
    return {
        "pol_today": float(pol_today),
        "value_today": float(value_today),
        "avg_value_5": float(avg_value_5),
        "power_today": float(pol_today / value_today * 100),
        "power_5d": float(d["avg_money_flow_5"].sum() / avg_value_5 * 100),
        "value_ratio": float(value_today / avg_value_5),
    }


def _money_power_state(m, active):
    """
    وضعیت بعدی ("buy" / "sell" / "normal") از روی قدرت پول:
      ورود: قدرت پول ≥ +K (خرید) یا ≤ −K (فروش)
      نگه‌داشتن سیگنال فعال: تا وقتی |قدرت پول| ≥ K×(1−MONEY_POWER_HYSTERESIS) و هم‌جهت باشه
    در همه‌ی حالت‌ها ارزش معاملات امروز باید ≥ MONEY_POWER_MIN_VALUE_RATIO میانگین ۵ روزه باشه.
    """
    if m is None or m["value_ratio"] < MONEY_POWER_MIN_VALUE_RATIO:
        return "normal"
    k = MONEY_POWER_STRONG_PCT
    keep = k * (1 - MONEY_POWER_HYSTERESIS)
    p = m["power_today"]
    if active == "buy" and p >= keep:
        return "buy"
    if active == "sell" and p <= -keep:
        return "sell"
    if p >= k:
        return "buy"
    if p <= -k:
        return "sell"
    return "normal"


def check_money_power_alert(bot_token, chat_id, df_funds, shams_bubble, status, tz, now,
                             commodity, label):
    """
    هشدار حالت‌محور «قدرت پول» (status: normal / buy / sell). پیام فقط موقع ورود به
    buy یا sell می‌ره؛ خروج بی‌صدا ریست می‌شه. حباب شمش فقط برای نمایش تو پیامه (شرط نیست:
    تو بک‌تست شرط‌های حباب هشدار رو بهتر نکردن و علامت حباب، خرید نقره / فروش طلا رو عملاً
    می‌بست). خروجی: True اگه status تغییر کرده.
    """
    status_key = f"{commodity}_money_power_signal"
    m = _money_power_metrics(df_funds)
    if m is None:
        logger.debug(f"[{commodity}] هشدار قدرت پول رد شد — داده‌ی ناقص")
        return False

    active = status.get(status_key, "normal")
    new_state = _money_power_state(m, active)
    if new_state == active:
        return False

    status[status_key] = new_state
    if new_state in ("buy", "sell"):
        send_money_power_alert(bot_token, chat_id, new_state, m, shams_bubble, tz, now, label)
        logger.info(
            f"💪 [{commodity}] {'خرید' if new_state == 'buy' else 'فروش'} قوی | قدرت پول "
            f"{m['power_today']:+.1f}% (۵ روزه {m['power_5d']:+.1f}%) | ارزش معاملات {m['value_ratio']:.0%} میانگین ۵ روزه"
        )
    return True


def send_money_power_alert(bot_token, chat_id, signal, m, shams_bubble, tz, now, label):
    """ارسال هشدار قدرت پول (مثبت/منفی)"""
    title = (
        f"💪 قدرت پول صندوق‌های {label} مثبت 🟢" if signal == "buy"
        else f"💪 قدرت پول صندوق‌های {label} منفی 🔴"
    )

    lines = [
        title, "",
        f"💪 قدرت پول: {m['power_today']:+.1f}% (آستانه: ±{MONEY_POWER_STRONG_PCT:.0f}%)",
        f"💸 ورود پول حقیقی: {_fmt_pol(m['pol_today'])}",
        f"💰 ارزش معاملات: {m['value_today']:,.0f} میلیارد تومان "
        f"({m['value_ratio']:.0%} میانگین هفتگی)",
        f"📆 میانگین هفتگی قدرت پول: {m['power_5d']:+.1f}%",
    ]
    if shams_bubble is not None and pd.notna(shams_bubble):
        lines.append(f"🫧 حباب شمش {label}: {shams_bubble:+.2f}%")
    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, "\n".join(lines) + f"\n{footer}")

# ════════════════════════════════════════════════════════════════


def _check_price_thresholds(bot_token, chat_id, th, commodity, label, current_shams,
                             current_ounce, current_dollar, check_dollar, status):
    """هشدار آستانه‌ی قیمتی شمش/اونس (و دلار وقتی check_dollar). خروجی: True اگه status عوض شد."""
    changed = False
    # آستانه‌های قیمتی
    # نکته: SILVER_SHAMS_HIGH/LOW در config به تومان نوشته می‌شن، ولی current_shams
    # خام/ریال از dfp میاد (dfp تبدیل نمی‌شه) — پس فقط برای نقره، مقدار مقایسه رو
    # به تومان تبدیل می‌کنیم. طلا دست‌نخورده (خام/ریال) می‌مونه.
    shams_for_threshold = current_shams / 10 if commodity == "silver" else current_shams

    threshold_checks = [
        (f"شمش {label}", shams_for_threshold, th["shams_high"], th["shams_low"], f"{commodity}_shams"),
        (f"اونس {label}", current_ounce, th["ounce_high"], th["ounce_low"], f"{commodity}_ounce"),
    ]
    if check_dollar:
        threshold_checks.insert(0, ("دلار", current_dollar, DOLLAR_HIGH, DOLLAR_LOW, "dollar"))

    for asset, price, high, low, key in threshold_checks:
        if high is None or low is None:
            logger.debug(f"آستانه‌ی {asset} تنظیم نشده — رد شد")
            continue

        if price > high:
            if status[key] != "above":
                send_alert_threshold(asset, price, high, above=True,
                                      bot_token=bot_token, chat_id=chat_id)
                status[key] = "above"
                changed = True
        elif price < low:
            if status[key] != "below":
                send_alert_threshold(asset, price, low, above=False,
                                      bot_token=bot_token, chat_id=chat_id)
                status[key] = "below"
                changed = True
        else:
            if status[key] != "normal":
                status[key] = "normal"
                changed = True
    return changed


def _guarded(status, fn, *args, **kwargs):
    """یک «چک هشدار» رو اجرا می‌کنه؛ اگه حین اون ارسال هر پیامی (بعد از retry) به‌خاطر خطای گذرا شکست خورد،
    وضعیت (status) به قبل از همین چک برمی‌گرده تا اجرای بعدی دوباره تلاش کنه و هشدار گم نشه.
    ⚠️ اگه یک چک چند پیام فرستاده باشه و فقط یکی شکسته باشه، هر چک برگردونده می‌شه و پیام‌های موفقش ممکنه
    یک‌بار تکراری برن (تکراری بهتر از گم‌شده).
    خروجی: خروجی خود چک (معمولاً bool: «status تغییر کرده»)، یا False بعد از برگرداندن وضعیت."""
    snapshot = copy.deepcopy(status)
    _SEND_STATE["failed"] = False
    result = fn(*args, **kwargs)
    if _SEND_STATE["failed"]:
        _SEND_STATE["failed"] = False
        status.clear()
        status.update(snapshot)
        logger.error(f"❌ ارسال هشدار «{getattr(fn, '__name__', fn)}» ناموفق — وضعیتش برنگشت داده شد تا اجرای بعدی دوباره تلاش کنه")
        return False
    return result


def check_and_send_alerts(
    commodity,
    bot_token,
    chat_id,
    data,
    dollar_prices,
    global_price,
    yesterday_close,
    global_price_yesterday,
    check_dollar=False,
    funds_open=True,
):
    """
    بررسی و ارسال همه‌ی هشدارهای یک کالا + ذخیره‌ی وضعیت در Gist.

    ذخیره‌ی وضعیت تو finally انجام می‌شه: اگه وسط کار (بعد از ارسال بعضی پیام‌ها) exception بیاد،
    تغییراتی که درجا روی status اعمال شده هم ذخیره می‌شه تا ران بعدی همون هشدار رو دوباره نفرسته.
    """
    if commodity not in THRESHOLDS:
        raise ValueError(f"کالای نامعتبر: {commodity}")

    status = get_alert_status()
    if status is None:
        logger.error(f"❌ [{commodity}] وضعیت هشدارها از Gist خونده نشد — هشدارهای این ران رد شد (جلوگیری از هشدار تکراری)")
        return

    snapshot = copy.deepcopy(status)
    completed = False
    dirty = False
    try:
        dirty = _check_and_send_alerts(
            commodity, bot_token, chat_id, data, dollar_prices, global_price,
            yesterday_close, global_price_yesterday, check_dollar, funds_open, status,
        )
        completed = True
    finally:
        if dirty or (not completed and status != snapshot):
            save_alert_status(status)


def _check_and_send_alerts(
    commodity,
    bot_token,
    chat_id,
    data,
    dollar_prices,
    global_price,
    yesterday_close,
    global_price_yesterday,
    check_dollar,
    funds_open,
    status,
):
    """
    بدنه‌ی بررسی هشدارها. True = status عوض شده و باید ذخیره بشه (ذخیره با caller است).

    check_dollar=True فقط باید در یکی از دو فراخوانی (مثلاً طلا) ست بشه،
    چون دلار داده‌ی مشترکه و نباید دوبار در هر ران هشدار بده.

    funds_open=False (روزی که بازار صندوق‌ها بسته‌ست، مثل پنج‌شنبه): فقط هشدارهای
    دلار/شمش/اونس (نوسان، حرکت روزانه، آستانه‌ی قیمتی) کار می‌کنن؛ هر چی به
    داده‌ی صندوق‌ها وابسته‌ست رد می‌شه چون داده‌ی صندوق‌ها اون روز کهنه یا صفره.
    """
    if commodity not in THRESHOLDS:
        raise ValueError(f"کالای نامعتبر: {commodity}")

    label = COMMODITY_LABEL[commodity]
    bullion_key = BULLION_ASSET[commodity]
    th = THRESHOLDS[commodity]

    prev = get_previous_state_from_sheet(commodity)

    # ران‌های اول روز: داده‌ی صندوق‌ها ناقصه و مقایسه‌ی بعدی هم با همون داده‌ست (SESSION_WARMUP_RUNS)
    warmup = (prev.get("run_index") or 99) <= SESSION_WARMUP_RUNS
    if warmup:
        logger.info(
            f"⏳ [{commodity}] ران {prev.get('run_index')} امروز — سرانه/پول حقیقی/سخت/نوسان ۱ دقیقه‌ی شمش نادیده گرفته می‌شن"
        )

    current_dollar = dollar_prices.get("last_trade", 0) if dollar_prices else 0
    current_shams = (
        data["dfp"].loc[bullion_key, "close_price"]
        if bullion_key in data["dfp"].index
        else 0
    )
    current_ounce = global_price

    df_funds = data["Fund_df"] if funds_open else data["Fund_df"].iloc[0:0]
    total_value = df_funds["value"].sum() if not df_funds.empty else 0

    def _wm(col):
        # میانگین وزنی NaN-safe؛ «بدون داده‌ی معتبر» اینجا 0 حساب می‌شه (مثل رفتار قبلی وقتی total_value=0)
        v = weighted_mean(df_funds, col)
        return 0.0 if v is None else v

    current_ekhtelaf = _wm("ekhtelaf_sarane")
    current_bubble = _wm("nominal_bubble")
    current_pol = df_funds["pol_hagigi"].sum() if not df_funds.empty else 0
    current_avg_bubble = _weighted_avg_bubble(df_funds)
    current_sarane_kharid = _wm("sarane_kharid")
    current_sarane_forosh = _wm("sarane_forosh")

    changed = False
    bubble_status_changed = False
    pol_status_changed = False
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)

    # ردیف قبلی فقط وقتی «ران قبل» حساب می‌شه که همین روز باشه و فاصله‌ش معقول باشه؛ وگرنه (اولین ران روز)
    # مقایسه با آخرین ردیف دیروزه و پیامِ «نسبت به ۱ دقیقه پیش» غلط/کاذب می‌شد (برای شمش هم warmup داریم).
    gap = prev.get("time_diff_min")
    prev_is_recent = prev.get("same_day") is True and gap is not None and gap <= PRICE_ALERT_MAX_GAP_MIN
    if not prev_is_recent:
        logger.info(f"⏭️ [{commodity}] ردیف قبلی «ران قبل» محسوب نمی‌شه (same_day={prev.get('same_day')}, gap={gap}) — نوسان دلار/اونس چک نشد")

    # نوسان ۱ دقیقه‌ای دلار — فقط یک‌بار در کل ران
    if prev_is_recent and check_dollar and prev["dollar_price"] and prev["dollar_price"] > 0:
        change = (current_dollar - prev["dollar_price"]) / prev["dollar_price"] * 100
        if abs(change) >= ALERT_THRESHOLD_PERCENT["dollar"]:
            send_price_alert(
                bot_token, chat_id, "دلار", current_dollar, change, "تومان",
                change_vs_yesterday=_pct_change(current_dollar, yesterday_close, skip_zero=True),
            )

    # نوسان ۱ دقیقه‌ای شمش (تو ران‌های اول روز نه: مقایسه با آخرین ردیف دیروزه، نه «۱ دقیقه پیش»)
    if not warmup and prev_is_recent and prev["shams_price"] and prev["shams_price"] > 0:
        change = (current_shams - prev["shams_price"]) / prev["shams_price"] * 100
        if abs(change) >= ALERT_THRESHOLD_PERCENT[commodity]:
            shams_divisor = 10 if commodity == "silver" else 1
            shams_unit = "تومان" if commodity == "silver" else "ریال"
            shams_vs_yesterday = None
            if bullion_key in data["dfp"].index:
                v = data["dfp"].loc[bullion_key, "close_price_change_percent"]
                shams_vs_yesterday = float(v) if pd.notna(v) else None
            send_price_alert(
                bot_token, chat_id, f"شمش {label}",
                current_shams / shams_divisor, change, shams_unit,
                change_vs_yesterday=shams_vs_yesterday,
            )

    # نوسان ۱ دقیقه‌ای انس جهانی
    if prev_is_recent and prev["global_price"] and prev["global_price"] > 0:
        change = (current_ounce - prev["global_price"]) / prev["global_price"] * 100
        if abs(change) >= ALERT_THRESHOLD_PERCENT[commodity]:
            send_price_alert(
                bot_token, chat_id, f"اونس {label}", current_ounce, change,
                "دلار", is_ounce=True,
                change_vs_yesterday=_pct_change(current_ounce, global_price_yesterday),
            )

    # 🌅 حرکت نسبت به قیمت اول روز: دلار، شمش، و صندوق خودت (CURRENT_HOLDING)
    day_assets = []
    if check_dollar and current_dollar and pd.notna(current_dollar):
        day_assets.append({
            "key": "dollar", "name": "دلار", "price": current_dollar,
            "unit": "تومان", "percent_key": "dollar",
        })
    if current_shams and pd.notna(current_shams):
        shams_div = 10 if commodity == "silver" else 1
        day_assets.append({
            "key": f"{commodity}_shams", "name": f"شمش {label}",
            "price": current_shams / shams_div,
            "unit": "تومان" if commodity == "silver" else "ریال",
            "percent_key": commodity,
        })
    holding = CURRENT_HOLDING.get(commodity)
    if holding and not df_funds.empty and holding in df_funds.index:
        holding_row = df_funds.loc[holding]
        day_assets.append({
            "key": f"{commodity}_fund_{holding}", "name": f"صندوق {holding}",
            "price": holding_row["close_price"], "unit": "ریال",
            "percent_key": commodity, "extra": _fund_bubble_lines(holding_row, title="حباب"),
            "value": holding_row.get("value"),  # ارزش معاملات امروز؛ تا معامله‌ای نشده قیمت باز شدن ثبت نمی‌شه
        })
    if _guarded(status, check_day_move_alerts, bot_token, chat_id, day_assets, status, now):
        changed = True

    # هشدار قیمتی عسکه (از دارایی‌های rahavard؛ تو روز بدون صندوق هم چک می‌شه)
    if commodity == "gold" and _guarded(status, check_eskeh_price_alert, bot_token, chat_id, data["dfp"], status):
        changed = True

    if not funds_open:
        # روز بدون صندوق (مثلاً پنج‌شنبه): بقیه‌ی هشدارها به داده‌ی صندوق‌ها وابسته‌ن و رد می‌شن
        if _guarded(status, _check_price_thresholds, 
            bot_token, chat_id, th, commodity, label, current_shams, current_ounce,
            current_dollar, check_dollar, status,
        ):
            changed = True
        return changed

    # تغییر شدید اختلاف سرانه
    if not warmup and prev["ekhtelaf_sarane"] is not None:
        diff = current_ekhtelaf - prev["ekhtelaf_sarane"]
        if abs(diff) >= EKHTELAF_THRESHOLD:
            send_alert_ekhtelaf_fast(
                bot_token, chat_id, prev["ekhtelaf_sarane"], current_ekhtelaf,
                diff, label,
            )

    # هشدارهای حباب و پول حقیقی
    bubble_status_changed = _guarded(status, check_bubble_alerts, 
        bot_token, chat_id, current_bubble, prev["bubble_weighted"],
        status, tz, now, commodity, label, avg_bubble=current_avg_bubble,
    )
    if bubble_status_changed:
        changed = True

    if not warmup:
        pol_status_changed = _guarded(status, check_pol_alerts, 
            bot_token, chat_id, current_pol, prev["pol_hagigi"],
            status, tz, now, commodity, label, same_day=prev["same_day"],
        )
        if pol_status_changed:
            changed = True

    # هشدار سخت خرید/فروش
    if not warmup:
        hard_signal_changed = _guarded(status, check_hard_signal_alert, 
            bot_token, chat_id, current_bubble, current_pol, current_ekhtelaf,
            status, tz, now, commodity, label, avg_bubble=current_avg_bubble,
        )
        if hard_signal_changed:
            changed = True
    elif prev.get("run_index") == 1:
        # اولین ران روز: سیگنال و شمارنده‌ی دیروز بی‌صدا ریست می‌شه
        if reset_hard_signal(status, commodity):
            changed = True

    # 💪 قدرت پول: خرید/فروش قوی (جدا از هشدار سخت بالا؛ حباب شمش فقط برای نمایش تو پیام)
    shams_bubble_now = None
    if bullion_key in data["dfp"].index and "Bubble" in data["dfp"].columns:
        v = data["dfp"].loc[bullion_key, "Bubble"]
        shams_bubble_now = float(v) if pd.notna(v) else None
    if _guarded(status, check_money_power_alert, 
        bot_token, chat_id, df_funds, shams_bubble_now,
        status, tz, now, commodity, label,
    ):
        changed = True

    # هشدار جهش سرانه خرید بازار نسبت به میانگین چند روزه
    sarane_baseline = get_sarane_kharid_baseline(commodity)
    sarane_spike_changed = _guarded(status, check_sarane_kharid_spike_alert, 
        bot_token, chat_id, current_sarane_kharid, sarane_baseline,
        status, tz, now, commodity, label,
    )
    if sarane_spike_changed:
        changed = True

    # هشدار جهش سرانه فروش بازار نسبت به میانگین چند روزه
    sarane_forosh_baseline = get_sarane_forosh_baseline(commodity)
    sarane_forosh_spike_changed = _guarded(status, check_sarane_forosh_spike_alert, 
        bot_token, chat_id, current_sarane_forosh, sarane_forosh_baseline,
        status, tz, now, commodity, label,
    )
    if sarane_forosh_spike_changed:
        changed = True

    # هشدار ارزش معاملات: عبور از میانگین ماهانه، ۲برابر میانگین، جهش ناگهانی
    # میانگین ماهانه از همون فیلد زنده‌ی avg_monthly_value در Fund_df میاد —
    # دقیقاً همونی که telegram_sender.py برای کپشن استفاده می‌کنه، نه baseline جدا.
    total_avg_monthly = df_funds["avg_monthly_value"].sum() if not df_funds.empty else 0
    # میانگین هفتگی (۵ روزه) هم از همون Fund_df زنده؛ فقط برای نمایش تو پیام‌هاست،
    # در منطق آستانه‌ها نقشی نداره
    total_avg_weekly = (
        df_funds["avg_weekly_value"].sum()
        if not df_funds.empty and "avg_weekly_value" in df_funds.columns else None
    )
    trade_value_changed = _guarded(status, check_trade_value_alerts, 
        bot_token, chat_id, total_value, prev["trade_value"], total_avg_monthly,
        status, tz, now, commodity, label, same_day=prev["same_day"],
        weekly_avg=total_avg_weekly,
    )
    if trade_value_changed:
        changed = True

    # شکست میانگین ماهانه توسط میانگین ۵ روزه‌ی ارزش معاملات (به بالا/پایین)
    trade_cross_changed = _guarded(status, check_trade_value_avg_cross_alert, 
        bot_token, chat_id, total_avg_weekly, total_avg_monthly, total_value,
        status, tz, now, commodity, label,
    )
    if trade_cross_changed:
        changed = True

    # هشدار رشد ارزش معاملات امروز نسبت به کل دیروز (>=۵۰٪)
    prev_day_trade_value = get_previous_day_trade_value(commodity, now.date())
    trade_value_dod_changed = _guarded(status, check_trade_value_dod_growth_alert, 
        bot_token, chat_id, total_value, prev_day_trade_value,
        status, tz, now, commodity, label, same_day=prev["same_day"],
        weekly_avg=total_avg_weekly, monthly_avg=total_avg_monthly,
    )
    if trade_value_dod_changed:
        changed = True

    # آستانه‌های قیمتی
    if _guarded(status, _check_price_thresholds, 
        bot_token, chat_id, th, commodity, label, current_shams, current_ounce,
        current_dollar, check_dollar, status,
    ):
        changed = True

    # هشدار قیمتی نمادهای صندوق
    fund_changed = _guarded(status, check_fund_price_alerts, 
        bot_token, chat_id, df_funds, status,
    )
    if fund_changed:
        changed = True

    # فیلتر آربیتراژ داینامیک — سوئیچ بین صندوق‌های هم‌کالا
    switch_changed = _guarded(status, check_switch_alert, 
        bot_token, chat_id, df_funds, status, tz, now, commodity, label,
    )
    if switch_changed:
        changed = True

    return bool(changed or bubble_status_changed or pol_status_changed or sarane_spike_changed)


# ════════════════════════════════════════════════════════════════
# حباب
# ════════════════════════════════════════════════════════════════


def check_bubble_alerts(bot_token, chat_id, current_bubble, prev_bubble,
                         status, tz, now, commodity, label, avg_bubble=None):
    """بررسی و ارسال هشدارهای حباب - کراس صفر + تغییر شدید"""
    status_changed = False
    status_key = f"{commodity}_bubble"

    # dead-band (BUBBLE_ZERO_DEAD_BAND): بین −band و +band وضعیت قبلی می‌مونه و پیامی نمی‌ره
    if current_bubble > BUBBLE_ZERO_DEAD_BAND:
        if status[status_key] != "positive":
            send_bubble_state_alert(bot_token, chat_id, current_bubble, "positive", tz, now, label,
                                    avg_bubble=avg_bubble)
            status[status_key] = "positive"
            status_changed = True
            logger.info(f"🟢 [{commodity}] حباب مثبت شد (کراس صفر): {current_bubble:+.2f}%")

    elif current_bubble < -BUBBLE_ZERO_DEAD_BAND:
        if status[status_key] != "negative":
            send_bubble_state_alert(bot_token, chat_id, current_bubble, "negative", tz, now, label,
                                    avg_bubble=avg_bubble)
            status[status_key] = "negative"
            status_changed = True
            logger.info(f"🔴 [{commodity}] حباب منفی شد (کراس صفر): {current_bubble:+.2f}%")

    if prev_bubble is not None:
        bubble_change = current_bubble - prev_bubble
        if abs(bubble_change) >= BUBBLE_SHARP_CHANGE_THRESHOLD:
            send_bubble_sharp_change_alert(
                bot_token, chat_id, prev_bubble, current_bubble, bubble_change, tz, now, label,
                avg_bubble=avg_bubble,
            )

    return status_changed


def send_bubble_state_alert(bot_token, chat_id, bubble_value, state, tz, now, label, avg_bubble=None):
    """ارسال هشدار کراس صفر حباب"""
    if state == "positive":
        dir_emoji, verb = "🟢", "مثبت شد"
    else:
        dir_emoji, verb = "🔴", "منفی شد"

    bubble_value = _nz(bubble_value, 2)
    main_text = f"""
🫧 حباب صندوق‌های {label} {verb} {dir_emoji}

💹 حباب فعلی (میانگین وزنی): {bubble_value:+.2f}%{_avg_bubble_line(avg_bubble)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_bubble_sharp_change_alert(bot_token, chat_id, prev_value, curr_value, change, tz, now, label, avg_bubble=None):
    """ارسال هشدار تغییر شدید حباب"""
    direction = "افزایش" if change > 0 else "کاهش"
    dir_emoji = "📈" if change > 0 else "📉"
    prev_value, curr_value, change = _nz(prev_value, 2), _nz(curr_value, 2), _nz(change, 2)
    change_text = f"{change:+.2f}%".replace("+-", "−")

    main_text = f"""
🚨 تغییر شدید حباب صندوق‌های {label} {dir_emoji}

⏱ {direction} در 1 دقیقه: {change_text}
🔴 قبلی: {prev_value:+.2f}%
🟢 فعلی: {curr_value:+.2f}%{_avg_bubble_line(avg_bubble)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# پول حقیقی
# ════════════════════════════════════════════════════════════════


def check_pol_alerts(bot_token, chat_id, current_pol, prev_pol, status, tz, now, commodity, label, same_day=None):
    """بررسی و ارسال هشدارهای پول حقیقی - کراس صفر + تغییر شدید (1 دقیقه، فقط همون روز)"""
    status_changed = False
    status_key = f"{commodity}_pol_hagigi"

    if current_pol > 0:
        if status[status_key] != "positive":
            send_pol_state_alert(bot_token, chat_id, current_pol, "positive", tz, now, label)
            status[status_key] = "positive"
            status_changed = True
            logger.info(f"🟢 [{commodity}] پول حقیقی مثبت شد: {current_pol:+,.0f} م.ت")

    elif current_pol < 0:
        if status[status_key] != "negative":
            send_pol_state_alert(bot_token, chat_id, current_pol, "negative", tz, now, label)
            status[status_key] = "negative"
            status_changed = True
            logger.info(f"🔴 [{commodity}] پول حقیقی منفی شد: {current_pol:+,.0f} م.ت")

    else:
        if status[status_key] != "normal":
            status[status_key] = "normal"
            status_changed = True
            logger.info(f"⚪ [{commodity}] پول حقیقی صفر است: {current_pol:,.0f} م.ت")

    if prev_pol is not None:
        try:
            if same_day is True:
                pol_change = current_pol - prev_pol
                if abs(pol_change) >= POL_SHARP_CHANGE_THRESHOLD:
                    send_pol_sharp_change_alert(
                        bot_token, chat_id, prev_pol, current_pol, pol_change, tz, now, label
                    )
            elif same_day is False:
                logger.debug(f"[{commodity}] پول حقیقی در روزهای مختلف - هشدار ارسال نمیشه")
        except Exception as e:
            logger.warning(f"[{commodity}] خطا در بررسی تاریخ پول حقیقی: {e}")

    return status_changed


def send_pol_state_alert(bot_token, chat_id, pol_value, state, tz, now, label):
    """ارسال هشدار کراس صفر ورود پول حقیقی"""
    if state == "positive":
        dir_emoji, verb = "🟢", "مثبت شد"
    else:
        dir_emoji, verb = "🔴", "منفی شد"

    main_text = f"""
💸 ورود پول حقیقی صندوق‌های {label} {verb} {dir_emoji}

💰 ورود پول حقیقی: {_fmt_pol(pol_value)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_pol_sharp_change_alert(bot_token, chat_id, prev_value, curr_value, change, tz, now, label):
    """ارسال هشدار ورود/خروج شدید پول حقیقی (جهت از علامت تغییر ۱ دقیقه‌ای)"""
    title = "📈 ورود شدید" if change > 0 else "📉 خروج شدید"

    main_text = f"""
{title} پول حقیقی صندوق‌های {label}

⏱ تغییر ۱ دقیقه‌ای: {_fmt_pol(change)}
{_sign_dot(prev_value)} قبلی: {_fmt_pol(prev_value)}
{_sign_dot(curr_value)} فعلی: {_fmt_pol(curr_value)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# هشدار سخت خرید / سخت فروش
# ════════════════════════════════════════════════════════════════


def _hard_signal_meta(status, commodity):
    """وضعیت کمکی سخت خرید/فروش (تعداد ران‌های پشت‌سرهم + زمان آخرین پیام هر جهت) تو status."""
    store = status.get("hard_signal_meta")
    if not isinstance(store, dict):
        store = {}
        status["hard_signal_meta"] = store
    meta = store.get(commodity)
    if not isinstance(meta, dict):
        meta = {"dir": None, "streak": 0, "last": {}}
        store[commodity] = meta
    meta.setdefault("last", {})
    return meta


def reset_hard_signal(status, commodity):
    """اولین ران روز: وضعیت سخت خرید/فروش و شمارنده بی‌صدا ریست می‌شه (سیگنال دیروز به امروز نمی‌رسه).
    خروجی: True اگه چیزی عوض شد."""
    key = f"{commodity}_hard_signal"
    meta = _hard_signal_meta(status, commodity)
    changed = status.get(key, "normal") != "normal" or meta["dir"] is not None or meta["streak"] != 0
    status[key] = "normal"
    meta["dir"], meta["streak"] = None, 0
    return changed


def check_hard_signal_alert(bot_token, chat_id, current_bubble, current_pol,
                             current_ekhtelaf, status, tz, now, commodity, label, avg_bubble=None):
    """
    بررسی و ارسال هشدار سخت خرید/فروش (state-based: فقط موقع ورود به buy یا sell پیام می‌ره).

    ورود: سخت خرید = حباب > +HARD_SIGNAL_BUBBLE_THRESHOLD و پول حقیقی و اختلاف سرانه مثبت؛
          سخت فروش = حباب < −HARD_SIGNAL_BUBBLE_THRESHOLD و هر دو منفی. این شرط‌ها باید
          HARD_SIGNAL_PERSIST_RUNS ران پشت‌سرهم برقرار باشن.
    خروج: سیگنال فعال تا وقتی حباب علامتش رو حفظ کنه (خرید >0 ، فروش <0) و پول حقیقی و
          اختلاف سرانه هم‌علامت بمونن فعال می‌مونه.
    cooldown: بین دو پیام هم‌جهت حداقل HARD_SIGNAL_COOLDOWN_MIN دقیقه؛ وضعیت تو این فاصله
          آپدیت می‌شه ولی پیام تکراری نمی‌ره.
    خروجی: True اگه status عوض شده (باید ذخیره بشه).
    """
    status_key = f"{commodity}_hard_signal"
    meta = _hard_signal_meta(status, commodity)
    changed = False

    t = HARD_SIGNAL_BUBBLE_THRESHOLD
    if current_bubble > t and current_pol > 0 and current_ekhtelaf > 0:
        cand = "buy"
    elif current_bubble < -t and current_pol < 0 and current_ekhtelaf < 0:
        cand = "sell"
    else:
        cand = None

    # شمارنده‌ی ران‌های پشت‌سرهم (بعد از رسیدن به سقف دیگه عوض نمی‌شه تا ذخیره‌ی بی‌مورد نشه)
    if cand is None:
        if meta["dir"] is not None or meta["streak"]:
            meta["dir"], meta["streak"] = None, 0
            changed = True
    elif meta["dir"] == cand:
        if meta["streak"] < HARD_SIGNAL_PERSIST_RUNS:
            meta["streak"] += 1
            changed = True
    else:
        meta["dir"], meta["streak"] = cand, 1
        changed = True

    active = status.get(status_key, "normal")
    keep = (
        (active == "buy" and current_bubble > 0 and current_pol > 0 and current_ekhtelaf > 0)
        or (active == "sell" and current_bubble < 0 and current_pol < 0 and current_ekhtelaf < 0)
    )
    if keep:
        new_state = active
    elif cand is not None and meta["streak"] >= HARD_SIGNAL_PERSIST_RUNS:
        new_state = cand
    else:
        new_state = "normal"

    if new_state == active:
        return changed

    status[status_key] = new_state
    changed = True
    if new_state in ("buy", "sell"):
        # cooldown هم‌جهت
        last = meta["last"].get(new_state)
        allowed = True
        if last:
            try:
                last_dt = datetime.fromisoformat(last)
                allowed = (now - last_dt).total_seconds() / 60 >= HARD_SIGNAL_COOLDOWN_MIN
            except Exception:
                allowed = True
        if allowed:
            send_hard_signal_alert(bot_token, chat_id, new_state, current_bubble,
                                    current_pol, current_ekhtelaf, tz, now, label,
                                    avg_bubble=avg_bubble)
            meta["last"][new_state] = now.isoformat()
            logger.info(
                f"{'🟢' if new_state == 'buy' else '🔴'} [{commodity}] هشدار سخت {'خرید' if new_state == 'buy' else 'فروش'}: "
                f"حباب {current_bubble:+.2f}% | پول {current_pol:+,.0f} | اختلاف سرانه {current_ekhtelaf:+,.0f}"
            )
        else:
            logger.debug(f"[{commodity}] سخت {new_state}: داخل cooldown ({HARD_SIGNAL_COOLDOWN_MIN} دقیقه) — پیام نرفت")
    return changed


def send_hard_signal_alert(bot_token, chat_id, signal, bubble, pol, ekhtelaf, tz, now, label, avg_bubble=None):
    """ارسال هشدار سخت خرید/فروش"""
    if signal == "buy":
        title, dir_emoji = "هشدار سخت خرید", "🟢"
    else:
        title, dir_emoji = "هشدار سخت فروش", "🔴"

    bubble = _nz(bubble, 2)
    main_text = f"""
🚨 {title} — صندوق‌های {label} {dir_emoji}

🫧 حباب (میانگین وزنی): {bubble:+.2f}%{_avg_bubble_line(avg_bubble)}
💸 ورود پول حقیقی: {_fmt_pol(pol)}
📊 اختلاف سرانه: {_fmt_mt(ekhtelaf)}
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# هشدار قیمتی نمادهای صندوق (FUND_PRICE_ALERTS در config)
# ════════════════════════════════════════════════════════════════


def check_fund_price_alerts(bot_token, chat_id, df_funds, status):
    """بررسی و ارسال هشدار سقف/کف قیمت برای نمادهای صندوق تنظیم‌شده در config."""
    status_changed = False

    if df_funds is None or df_funds.empty:
        return status_changed

    for symbol, thresholds in FUND_PRICE_ALERTS.items():
        high = thresholds.get("high")
        low = thresholds.get("low")
        key = f"fund_{symbol}"

        if symbol not in df_funds.index:
            logger.debug(f"⚠️ نماد صندوق '{symbol}' در Fund_df پیدا نشد — رد شد")
            continue

        price = df_funds.loc[symbol, "close_price"]

        if high is None or low is None:
            logger.debug(f"آستانه‌ی نماد '{symbol}' تنظیم نشده — رد شد")
            continue

        if price > high:
            if status[key] != "above":
                send_alert_threshold(symbol, price, high, above=True,
                                      bot_token=bot_token, chat_id=chat_id,
                                      extra_lines=_fund_bubble_lines(df_funds.loc[symbol]))
                status[key] = "above"
                status_changed = True
        elif price < low:
            if status[key] != "below":
                send_alert_threshold(symbol, price, low, above=False,
                                      bot_token=bot_token, chat_id=chat_id,
                                      extra_lines=_fund_bubble_lines(df_funds.loc[symbol]))
                status[key] = "below"
                status_changed = True
        else:
            if status[key] != "normal":
                status[key] = "normal"
                status_changed = True

    return status_changed


# ════════════════════════════════════════════════════════════════
# 🪙 هشدار قیمتی عسکه (ESKEH_PRICE_ALERT در config — عدد خام rahavard)
# ════════════════════════════════════════════════════════════════


def check_eskeh_price_alert(bot_token, chat_id, dfp, status):
    """هشدار عبور قیمت عسکه از سقف/کف (واحد: عدد خام rahavard، مثلاً 2,540,060).
    عسکه تو جدول صندوق‌ها (Fund_df) نیست و از دارایی‌های rahavard میاد؛ پس جدا از FUND_PRICE_ALERTS چک می‌شه.
    منطق وضعیت مثل بقیه‌ی هشدارهای آستانه‌ایه: بالای سقف → یک پیام؛ تا وقتی برنگرده تو بازه تکرار نمی‌شه.
    خروجی: True اگه status عوض شده (باید ذخیره بشه)."""
    if not ESKEH_ACTIVE or dfp is None or ESKEH_SLUG not in dfp.index:
        return False

    high = ESKEH_PRICE_ALERT.get("high")
    low = ESKEH_PRICE_ALERT.get("low")
    if high is None or low is None:
        return False
    if high <= low:
        logger.warning(f"⚠️ ESKEH_PRICE_ALERT نامعتبره (high={high} باید بزرگ‌تر از low={low} باشه) — رد شد")
        return False

    rial = pd.to_numeric(dfp.loc[ESKEH_SLUG, "close_price"], errors="coerce")
    if pd.isna(rial) or rial <= 0:
        return False  # بدون داده (تو calculate_values داده‌ی ناموجود صفر می‌شه)

    price = float(rial) / ESKEH_RIAL_SCALE  # برگشت به عدد خام rahavard
    key = "eskeh_price"
    current = status.get(key, "normal")

    extra = [f"🪙 معادل {price * 100:,.0f} تومان"]
    bubble = pd.to_numeric(dfp.loc[ESKEH_SLUG].get("Bubble"), errors="coerce")
    if pd.notna(bubble):
        extra.append(f"🫧 حباب: {bubble:+.2f}%")
    extra_lines = "\n".join(extra)

    if price > high:
        if current != "above":
            send_alert_threshold("عسکه", price, high, above=True, bot_token=bot_token, chat_id=chat_id,
                                 extra_lines=extra_lines)
            status[key] = "above"
            return True
    elif price < low:
        if current != "below":
            send_alert_threshold("عسکه", price, low, above=False, bot_token=bot_token, chat_id=chat_id,
                                 extra_lines=extra_lines)
            status[key] = "below"
            return True
    elif current != "normal":
        status[key] = "normal"
        return True
    return False


# ════════════════════════════════════════════════════════════════
# 🌅 حرکت نسبت به قیمت باز شدن (دلار، شمش، صندوق خودت)
# ════════════════════════════════════════════════════════════════


def check_day_move_alerts(bot_token, chat_id, assets, status, now):
    """
    برای هر دارایی، قیمت فعلی رو با «قیمت باز شدن» مقایسه می‌کنه و با هر پله‌ی
    DAY_MOVE_ALERT_PERCENT (بالا یا پایین) پیام می‌ده.

    assets: لیست دیکشنری با کلیدهای key, name, price, unit, percent_key و اختیاری extra / open_price.
    قیمت باز شدن:
      - صندوق (دارایی با کلید open_price): prices.open رسمی هر ران از دیتا؛ ذخیره نمی‌شه
        (فقط پله‌ی هشدار تو status["day_open"])؛ بدون open معتبر → هشدار نمی‌ره.
      - دلار و شمش: اولین قیمت معتبری که ربات اون روز می‌بینه؛ تو status["day_open"]
        (همون Gist وضعیت هشدارها) ذخیره می‌شه.
    رکوردهای روزهای قبل با عوض‌شدن روز خودکار پاک می‌شن.

    منطق پله (level = int(تغییر٪ / پله)، یعنی بریده به سمت صفر):
      - پیام: وقتی از level=0 خارج بشه، جهتش عوض بشه، یا (اگه DAY_MOVE_REPEAT_EVERY_STEP)
        پله‌ی دورتری از اولین‌بار برسه.
      - ریست بی‌صدا: فقط وقتی حرکت به‌اندازه‌ی DAY_MOVE_HYSTERESIS_PERCENT پایین‌تر از
        پله‌ی اعلام‌شده برگرده (ضد اسپم دور مرز).
    خروجی: True اگه status تغییر کرده (باید ذخیره بشه).
    """
    changed = False
    store = status.get("day_open")
    if not isinstance(store, dict):
        store = {}
        status["day_open"] = store

    today = now.strftime("%Y-%m-%d")
    for k in [k for k, v in store.items() if not isinstance(v, dict) or v.get("date") != today]:
        del store[k]  # قیمت‌های اول روزِ روزهای قبل
        changed = True

    for asset in assets:
        try:
            price = asset["price"]
            if price is None or pd.isna(price) or price <= 0:
                continue
            step = DAY_MOVE_ALERT_PERCENT.get(asset["percent_key"])
            if not step:
                continue

            rec = store.get(asset["key"])
            # قیمت باز شدن برای همه (دلار، شمش، صندوق): اولین قیمت معتبری که ربات اون روز می‌بینه،
            # تو Gist ثابت می‌مونه. open دیتای صندوق (prices.open) قابل‌اعتماد نیست
            # (گاهی ۲۰۸٬۰۰۰ و گاهی برابر قیمت فعلی برمی‌گردونه) پس استفاده نمی‌شه.
            if rec is None or not rec.get("open"):
                if "value" in asset:
                    # صندوق: قبل از اولین معامله‌ی امروز، قیمت فعلی همون قیمت دیروز/مرجعه، نه باز شدن واقعی
                    traded = pd.to_numeric(asset.get("value"), errors="coerce")
                    if pd.isna(traded) or traded <= 0:
                        logger.info(f"⏳ {asset['name']}: هنوز معامله‌ای نشده — قیمت باز شدن ثبت نشد")
                        continue
                store[asset["key"]] = {"date": today, "open": float(price), "level": 0}
                changed = True
                logger.info(f"🌅 قیمت باز شدن {asset['name']} ثبت شد: {price:,.0f}")
                continue
            open_price = rec["open"]
            if open_price <= 0:
                continue

            change = (price - open_price) / open_price * 100
            level_now = int(change / step)
            last = int(rec.get("level", 0))
            new_last = last
            send = False
            logger.info(
                f"🔎 {asset['name']}: price={price:,.0f} open={open_price:,.0f} "
                f"change={change:+.2f}% level_now={level_now} last={last}"
            )

            if level_now != 0 and (
                last == 0
                or level_now * last < 0
                or (DAY_MOVE_REPEAT_EVERY_STEP and abs(level_now) > abs(last))
            ):
                send, new_last = True, level_now
            elif (
                last != 0
                and level_now * last >= 0
                and abs(level_now) < abs(last)
                and abs(change) < abs(last) * step - DAY_MOVE_HYSTERESIS_PERCENT
            ):
                new_last = level_now  # برگشت قابل‌توجه؛ ریست بی‌صدا

            if send:
                send_day_move_alert(
                    bot_token, chat_id, asset["name"], price, open_price, change,
                    asset["unit"], now, extra_lines=asset.get("extra"),
                )
                logger.info(f"🌅 {asset['name']}: {change:+.2f}% نسبت به قیمت باز شدن")

            if new_last != last:
                rec["level"] = new_last
                changed = True
                # (ذخیره‌ی میان‌راهی حذف شد: با rollback وضعیت وقتی ارسال شکست بخوره سازگار نبود؛ ذخیره‌ی نهایی تو
                # finally بخش check_and_send_alerts حتی با exception هم انجام می‌شه)
        except Exception as e:
            logger.warning(f"⚠️ خطا در هشدار حرکت روزانه‌ی {asset.get('name')}: {e}")

    return changed


def send_day_move_alert(bot_token, chat_id, name, price, open_price, change, unit, now,
                         extra_lines=None):
    """ارسال هشدار حرکت نسبت به قیمت باز شدن (اولین قیمت معتبر ربات تو روز)"""
    up = change > 0
    arrow, dot = ("📈", "🟢") if up else ("📉", "🔴")
    diff = price - open_price

    lines = [
        f"{arrow} {name} {'بالاتر' if up else 'پایین‌تر'} از قیمت باز شدن {dot}",
        "",
        f"💰 قیمت فعلی: {int(round(price)):,} {unit}",
        f"🌅 قیمت باز شدن: {int(round(open_price)):,} {unit}",
        f"📊 تغییر: {change:+.2f}% ({diff:+,.0f} {unit})",
    ]
    if extra_lines:
        lines.append(extra_lines)

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, "\n".join(lines) + f"\n{footer}")

# ════════════════════════════════════════════════════════════════
# 🔄 فیلتر آربیتراژ داینامیک (سوئیچ بین صندوق‌های هم‌کالا)
# ════════════════════════════════════════════════════════════════


def _switch_gain_percent(from_bubble, to_bubble):
    """
    افزایش طلای واقعی (٪) پس از کارمزد رفت‌وبرگشت (دقیق، نه تقریب خطی):
    gold_ratio = (1-fee_sell)(1-fee_buy) × (1+bubble_from/100)/(1+bubble_to/100)
    """
    ratio = (
        (1 - SWITCH_FEE_SELL) * (1 - SWITCH_FEE_BUY)
        * (1 + from_bubble / 100) / (1 + to_bubble / 100)
    )
    return (ratio - 1) * 100


def _switch_conditions_met(cur_bubble, cur_avg, to_bubble, to_avg, slack=0.0):
    """
    سه شرط هم‌زمان برای سیگنال سوئیچ:
      ۱) سود واقعی پس از کارمزد > SWITCH_MIN_REAL_GAIN
      ۲) حباب صندوق فعلی بالای میانگین ماهانه‌ی خودش
      ۳) حباب صندوق مقصد حداقل SWITCH_DEST_BELOW_AVG_MARGIN زیر میانگین ماهانه‌ی خودش
    slack=0 برای ورود؛ slack=SWITCH_HYSTERESIS برای نگه‌داشتن سیگنال فعال (هر سه آستانه
    به‌اندازه‌ی slack شل می‌شن). اگه میانگین هرکدام NaN باشه محافظه‌کارانه False.
    """
    if pd.isna(cur_avg) or pd.isna(to_avg):
        return False
    gain = _switch_gain_percent(cur_bubble, to_bubble)
    return (
        gain > SWITCH_MIN_REAL_GAIN * 100 - slack
        and cur_bubble > cur_avg - slack
        and to_bubble < to_avg - (SWITCH_DEST_BELOW_AVG_MARGIN - slack)
    )


def check_switch_alert(bot_token, chat_id, df_funds, status, tz, now, commodity, label):
    """
    بررسی سیگنال سوئیچ بین صندوق‌های هم‌کالا (طلا با طلا، نقره با نقره).

    صندوق فعلی (CURRENT_HOLDING[commodity]) با هر یک از SWITCH_TOP_N صندوق پرحجم‌تر
    (به‌جز خودش) مقایسه می‌شود. مقصدی «واجد شرایط» است که هر سه شرط
    _switch_conditions_met را داشته باشد. بین واجدین شرایط، کم‌حباب‌ترین (= بیشترین
    سود واقعی) انتخاب می‌شود — نه صرفاً کم‌حباب‌ترین کل صندوق‌ها که ممکن است ساختاری
    همیشه ارزان باشد و فیلتر میانگین را رد کند و جلوی مقصد درست را بگیرد.

    ضد اسپم (state-based + هیسترزیس):
      - پیام فقط موقع تغییر وضعیت می‌رود (سیگنال جدید یا رفع سیگنال).
      - سیگنال فعال تا وقتی شروط شل‌شده‌ی خروج (slack=SWITCH_HYSTERESIS) برقرارند پاک
        نمی‌شود، تا نوسان دور مرز ۱٪ پیام تکراری نسازد.
      - اگه سیگنال فعاله و مقصد دیگری بهتر شد، فقط وقتی پیام جدید می‌رود که سودش
        حداقل SWITCH_REALERT_MIN_IMPROVEMENT از مقصد فعال بیشتر باشد.
    """
    status_key = f"{commodity}_switch_signal"
    current_symbol = CURRENT_HOLDING.get(commodity)

    if not current_symbol:
        logger.debug(f"[{commodity}] CURRENT_HOLDING تنظیم نشده — چک سوئیچ رد شد")
        return False

    if df_funds is None or df_funds.empty or current_symbol not in df_funds.index:
        logger.debug(f"[{commodity}] صندوق فعلی '{current_symbol}' در Fund_df پیدا نشد")
        return False

    current_bubble = df_funds.loc[current_symbol, "nominal_bubble"]
    current_avg_bubble = df_funds.loc[current_symbol, "avg_monthly_bubble"]
    if pd.isna(current_bubble):
        logger.debug(f"[{commodity}] nominal_bubble برای '{current_symbol}' نامعتبر است")
        return False

    # Fund_df از قبل بر اساس value نزولی مرتب است
    top = df_funds.head(SWITCH_TOP_N)
    top = top[~top.index.duplicated(keep="first")]
    dests = top.drop(index=current_symbol, errors="ignore").dropna(subset=["nominal_bubble"])

    qualified = [
        sym for sym, row in dests.iterrows()
        if _switch_conditions_met(
            current_bubble, current_avg_bubble,
            row["nominal_bubble"], row["avg_monthly_bubble"],
        )
    ]
    best_symbol = dests.loc[qualified, "nominal_bubble"].idxmin() if qualified else None

    active = status.get(status_key, "normal")
    active_ok = False
    active_gain = None
    if active != "normal" and active in dests.index:
        row = dests.loc[active]
        active_ok = _switch_conditions_met(
            current_bubble, current_avg_bubble,
            row["nominal_bubble"], row["avg_monthly_bubble"],
            slack=SWITCH_HYSTERESIS,
        )
        active_gain = _switch_gain_percent(current_bubble, row["nominal_bubble"])

    new_state = "normal"
    if best_symbol is not None:
        best_gain = _switch_gain_percent(current_bubble, dests.loc[best_symbol, "nominal_bubble"])
        keep_active = (
            active_ok
            and active != best_symbol
            and best_gain - active_gain < SWITCH_REALERT_MIN_IMPROVEMENT
        )
        new_state = active if keep_active else best_symbol
    elif active_ok:
        new_state = active

    if new_state == active:
        if new_state == "normal":
            logger.debug(
                f"[{commodity}] سوئیچ: فعلی {current_symbol} حباب {current_bubble:+.2f}% "
                f"(میانگین {current_avg_bubble:+.2f}%) — مقصد واجد شرایط پیدا نشد"
            )
        return False

    status[status_key] = new_state
    if new_state != "normal":
        row = dests.loc[new_state]
        gain = _switch_gain_percent(current_bubble, row["nominal_bubble"])
        send_switch_alert(
            bot_token, chat_id, current_symbol, current_bubble, current_avg_bubble,
            new_state, row["nominal_bubble"], row["avg_monthly_bubble"],
            row["close_price"], gain, tz, now, label,
        )
        logger.info(
            f"🔄 [{commodity}] سیگنال سوئیچ: {current_symbol} → {new_state} "
            f"| افزایش طلای واقعی: {gain:+.2f}% "
            f"| فعلی: حباب {current_bubble:+.2f}% (میانگین {current_avg_bubble:+.2f}%) "
            f"| مقصد: حباب {row['nominal_bubble']:+.2f}% (میانگین {row['avg_monthly_bubble']:+.2f}%)"
        )
    return True


def send_switch_alert(bot_token, chat_id, from_symbol, from_bubble, from_avg_bubble,
                       to_symbol, to_bubble, to_avg_bubble, to_price,
                       gold_gain_percent, tz, now, label):
    """ارسال هشدار سیگنال سوئیچ بین دو صندوق هم‌کالا"""
    main_text = f"""
🔄 سیگنال سوئیچ بین صندوق‌های {label}

📤 از: {from_symbol} (حباب {from_bubble:+.2f}% | میانگین ماهانه {from_avg_bubble:+.2f}%)
📥 به: {to_symbol} (حباب {to_bubble:+.2f}% | میانگین ماهانه {to_avg_bubble:+.2f}%)
💰 قیمت ورودی {to_symbol}: {to_price:,.0f} ریال
🪙 افزایش واقعی {label} (پس از کارمزد): {gold_gain_percent:+.2f}%
""".strip()

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


# ════════════════════════════════════════════════════════════════
# پیام‌های هشدار قیمتی عمومی
# ════════════════════════════════════════════════════════════════


def send_price_alert(bot_token, chat_id, asset_name, price, change_5min, unit="تومان", is_ounce=False,
                     change_vs_yesterday=None):
    """ارسال هشدار نوسان قیمتی"""
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)
    change_text = f"{change_5min:+.2f}%".replace("+-", "−")

    price_formatted = f"${price:,.2f}" if is_ounce else f"{int(round(price)):,} {unit}"

    main_text = f"🚨 هشدار نوسان {asset_name}\n\n💰 قیمت: {price_formatted}\n📊 تغییر نسبت به 1 دقیقه پیش: {change_text}"
    if change_vs_yesterday is not None and pd.notna(change_vs_yesterday):
        main_text += f"\n📅 تغییر نسبت به دیروز: {change_vs_yesterday:+.2f}%"
    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_alert_ekhtelaf_fast(bot_token, chat_id, prev_val, curr_val, diff, label):
    """ارسال هشدار تغییر شدید اختلاف سرانه"""
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)
    direction = "افزایش شدید (مثبت)" if diff > 0 else "کاهش شدید (منفی)"
    dir_emoji = "🟢" if diff > 0 else "🔴"
    diff_text = _fmt_mt(diff)
    prev_text = _fmt_mt(prev_val)

    main_text = (
        f"🚨 هشدار اختلاف سرانه صندوق‌های {label}\n\n{dir_emoji} {direction}\n"
        f"⏱ تغییر: {diff_text}\n📉 اختلاف سرانه قبلی: {prev_text}"
    )
    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


def send_alert_threshold(asset, price, threshold, above, bot_token, chat_id, extra_lines=None):
    """ارسال هشدار عبور از آستانه قیمتی"""
    tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tz)
    direction = "بالای" if above else "زیر"
    dir_emoji = "📈" if above else "📉"

    # price_display/threshold_display فقط برای نمایشن — منطق مقایسه با مقدار خام (price/threshold) قبلاً انجام شده
    if asset == "دلار":
        unit, asset_emoji = "تومان", "💵"
        price_display, threshold_display = price, threshold
    elif asset == "شمش طلا":
        unit, asset_emoji = "ریال", "✨"
        price_display, threshold_display = price, threshold
    elif asset == "شمش نقره":
        unit, asset_emoji = "تومان", "⚪"
        price_display, threshold_display = price, threshold
    elif asset == "اونس طلا":
        unit, asset_emoji = "دلار", "🔆"
        price_display, threshold_display = price, threshold
    elif asset == "اونس نقره":
        unit, asset_emoji = "دلار", "🌕"
        price_display, threshold_display = price, threshold
    elif asset == "عسکه":
        # عدد خام rahavard (بدون واحد)؛ معادل تومان تو extra_lines میاد
        unit, asset_emoji = "", "🪙"
        price_display, threshold_display = price, threshold
    else:
        # نمادهای صندوق (FUND_PRICE_ALERTS) هم از همین مسیر رد می‌شوند
        unit, asset_emoji = "ریال", "📌"
        price_display, threshold_display = price, threshold

    # نمادهای صندوق فقط اسم نمادن؛ پیشوند «صندوق» تا با شمش/اونس اشتباه نشن (فقط نمایش)
    asset_display = asset if asset in ("دلار", "شمش طلا", "شمش نقره", "اونس طلا", "اونس نقره", "عسکه") else f"صندوق {asset}"

    is_ounce_asset = "اونس" in asset
    price_formatted = f"{price_display:,.2f}" if is_ounce_asset else f"{int(round(price_display)):,}"
    threshold_formatted = f"{threshold_display:,.2f}" if is_ounce_asset else f"{int(round(threshold_display)):,}"

    main_text = f"""
🔔 هشدار قیمتی {dir_emoji} {asset_emoji} {asset_display}

📈 قیمت به {direction} {threshold_formatted} رسید.
💰 قیمت فعلی: {price_formatted} {unit}
""".strip()
    if extra_lines:
        main_text += f"\n{extra_lines}"

    footer = f"\n🕐 {get_jalali_timestamp(now)}\n🔗 {ALERT_CHANNEL_HANDLE}"
    send_alert_message(bot_token, chat_id, f"{main_text}\n{footer}")


ALERT_SEND_MAX_ATTEMPTS = 3

# اگه ارسال یک هشدار بعد از همه‌ی تلاش‌ها به‌خاطر خطای «گذرا» (شبکه/۵xx/۴۲۹) شکست بخوره، این پرچم true می‌شه و
# _guarded وضعیت اون چک رو برمی‌گردونه تا اجرای بعدی دوباره تلاش کنه (قبلاً status «ارسال‌شده» می‌شد و هشدار گم بود).
_SEND_STATE = {"failed": False}


def send_alert_message(bot_token, chat_id, caption):
    """ارسال پیام هشدار به تلگرام با retry روی خطای گذرا (reset اتصال، تایم‌اوت، ۵xx، ۴۲۹).

    قبلاً یک reset لحظه‌ای اتصال (ConnectionResetError) فقط لاگ می‌شد و هشدار برای همیشه گم می‌شد (چون
    status هشدار «ارسال‌شده» ذخیره می‌شه). ۴xx غیر از ۴۲۹ (مثلاً متن HTML نامعتبر) retry نمی‌شه.
    Returns: True اگه پیام رفت، وگرنه False (بعد از لاگ ERROR → گزارش به کانال خطا).
    ⚠️ ممکنه نادر باشه که پیام برسه ولی پاسخش گم بشه و retry پیام تکراری بسازه؛ برای هشدار، تکراری بهتر از گم‌شده است.
    """
    last_error = None
    for attempt in range(1, ALERT_SEND_MAX_ATTEMPTS + 1):
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                data={"chat_id": chat_id, "text": caption, "parse_mode": "HTML"},
                timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"⚠️ ارسال هشدار شکست خورد (تلاش {attempt}/{ALERT_SEND_MAX_ATTEMPTS}): {last_error}")
            if attempt < ALERT_SEND_MAX_ATTEMPTS:
                time.sleep(1.5 * attempt)
            continue
        except Exception as e:  # noqa: BLE001 — خطای غیرمنتظره: retry نمی‌کنیم
            logger.error(f"❌ خطا در ارسال هشدار: {e}")
            return False

        if response.status_code == 200:
            logger.info("✅ هشدار ارسال شد" + (f" (تلاش {attempt})" if attempt > 1 else ""))
            return True

        if response.status_code == 429:
            try:
                retry_after = response.json().get("parameters", {}).get("retry_after", 5)
            except ValueError:
                retry_after = 5
            last_error = "HTTP 429"
            logger.warning(f"⚠️ Rate limit hit, waiting {retry_after}s (تلاش {attempt}/{ALERT_SEND_MAX_ATTEMPTS})")
            if attempt < ALERT_SEND_MAX_ATTEMPTS:
                time.sleep(min(retry_after, 30))
            continue

        if response.status_code >= 500:
            last_error = f"HTTP {response.status_code}"
            logger.warning(f"⚠️ ارسال هشدار با خطای سرور {response.status_code} (تلاش {attempt}/{ALERT_SEND_MAX_ATTEMPTS})")
            if attempt < ALERT_SEND_MAX_ATTEMPTS:
                time.sleep(1.5 * attempt)
            continue

        # ۴xx دیگه (توکن/چت/متن نامعتبر) با تکرار درست نمی‌شه: ERROR (برای کانال خطا) ولی وضعیت برنمی‌گرده،
        # وگرنه همین هشدار هر دقیقه برای همیشه دوباره ارسال و رد می‌شد
        logger.error(f"❌ ارسال هشدار با خطای غیرقابل‌تکرار {response.status_code} رد شد: {response.text[:200]}")
        return False

    logger.error(f"❌ ارسال هشدار بعد از {ALERT_SEND_MAX_ATTEMPTS} تلاش ناموفق ماند: {last_error}")
    _SEND_STATE["failed"] = True
    return False
