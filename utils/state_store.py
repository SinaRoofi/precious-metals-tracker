# utils/state_store.py
"""ذخیره‌گاه وضعیت‌های ربات: فقط Google Sheets (تب «State»).

چرا Gist حذف شد: ربات به Sheets وابسته است (اگه Sheets خراب باشه اجرا از ابتدا متوقف می‌شه)، پس نسخه‌ی پشتیبان تو
Gist وابستگی اضافه بود، نه دامنه‌ی خرابی مستقل. سهمیه‌ی API گیت‌هاب هم «برای هر کاربر» حساب می‌شه و وقتی تموم شد
(HTTP 403) نوشتن وضعیت هشدار شکست می‌خورد و همون هشدار هر دقیقه دوباره می‌رفت.

انتقال یک‌باره: وقتی یک کلید تو Sheets هنوز نیست (اولین اجرای بعد از این تغییر) و GIST_ID/GIST_TOKEN تنظیم باشه،
مقدار قبلیش یک‌بار از Gist خونده و تو Sheets کپی می‌شه تا وضعیت (message_id، baselineها، وضعیت هشدارها) ریست نشه.
بعد از اون Gist دیگه صدا زده نمی‌شه. وقتی مطمئن شدی همه‌ی کلیدها تو تب State هستن (A1..A6)، می‌تونی
MIGRATE_FROM_GIST رو False کنی، secretهای GIST_* و utils/gist_store.py رو پاک کنی.
"""

import logging

from utils import gist_store, sheets_storage

logger = logging.getLogger(__name__)

MIGRATE_FROM_GIST = True

# اسم فایل قبلی تو Gist برای هر کلید (فقط برای انتقال یک‌باره؛ باید با sheets_storage._STATE_CELLS هم‌کلید باشه)
GIST_FILES = {
    "alert_status": "alert_status.json",
    "error_notify_state": "error_notify_state.json",
    "daily_maintenance": "daily_maintenance.json",
    "sarane_kharid_baseline": "sarane_kharid_baseline.json",
    "sarane_forosh_baseline": "sarane_forosh_baseline.json",
    "message_id": "message_id.json",
}


def read(name, label=None):
    """Returns: (data, state, source) — state: "ok" | "missing" (هیچ‌جا ذخیره نشده؛ اولین استفاده) | "error"
    (خواندن Sheets ناموفق بود؛ نمی‌شه مطمئن شد داده نیست). source: "sheets" | "gist-migrated" | None."""
    label = label or name
    data, state = sheets_storage.read_state_json(name)
    if state == "ok" and isinstance(data, dict):
        return data, "ok", "sheets"
    if state != "missing":
        return None, "error", None

    # Sheets سالمه ولی این کلید هنوز نیست → انتقال یک‌باره از Gist (اگه قبلاً اونجا بوده)
    if MIGRATE_FROM_GIST and gist_store.is_configured():
        gdata, gstate = gist_store.read_json(GIST_FILES[name], f"انتقال {label} از Gist")
        if gstate == "ok" and isinstance(gdata, dict):
            if sheets_storage.write_state_json(name, gdata):
                logger.info(f"🔄 {label} از Gist به Sheets منتقل شد")
            return gdata, "ok", "gist-migrated"
        if gstate not in ("missing", "ok"):
            # خواندن Gist خطا داد (مثلاً rate limit): ربات نباید به‌خاطرش متوقف بشه؛ از نو شروع می‌کنیم
            logger.warning(f"⚠️ انتقال {label} از Gist ممکن نشد ({gstate}) — با وضعیت جدید شروع می‌شه")
    return None, "missing", None


def write(name, data, label=None):
    """تو Sheets (تب State) می‌نویسه. True = موفق."""
    label = label or name
    if sheets_storage.write_state_json(name, data):
        return True
    logger.error(f"❌ ذخیره {label} تو Sheets ناموفق بود")
    return False
