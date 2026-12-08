# weekly_report_main.py

import logging
import sys
from datetime import datetime

import jdatetime
import pytz

from config import LOG_FILE, LOG_FORMAT, LOG_LEVEL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TIMEZONE
from utils.sheets_storage import summarize_days
from utils.telegram_sender import send_weekly_report


from utils.log_safety import redact
from utils import error_notifier


class JalaliFormatter(logging.Formatter):
    """Formatter که %(asctime)s رو با تاریخ و ساعت شمسی (تهران) پر می‌کند — همان منطق main.py"""

    def formatTime(self, record, datefmt=None):
        tehran_tz = pytz.timezone(TIMEZONE)
        dt = datetime.fromtimestamp(record.created, tz=tehran_tz)
        jalali = jdatetime.datetime.fromgregorian(datetime=dt)
        return jalali.strftime("%Y-%m-%d %H:%M:%S")

    def format(self, record):
        return redact(super().format(record))


_formatter = JalaliFormatter(LOG_FORMAT)
_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(_formatter)
_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(_formatter)

logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), handlers=[_file_handler, _stream_handler])
logger = logging.getLogger(__name__)
error_notifier.install()  # جمع‌آوری لاگ‌های ERROR برای گزارش به کانال خطا

COMMODITIES = ["gold", "silver"]


SUMMARY_WEEKDAY = 3   # پنج‌شنبه (weekday پایتون: دوشنبه=0)
SUMMARY_MIN_HOUR = 18  # قبل از این ساعت ممکنه هنوز ران‌های بازار مونده باشه → ردیف ناقص نوشته می‌شد


def _now_tehran():
    return datetime.now(pytz.timezone(TIMEZONE))


def _write_today_summary(now=None):
    """پنج‌شنبه‌شب (گزارش هفتگی بعد از آخرین ران بازار می‌آد): ردیف «امروز» رو هم تو تب خلاصه‌ی روزانه می‌نویسه تا
    پنج‌شنبه تا شنبه منتظر نمونه. فقط «پنج‌شنبه و بعد از ساعت ۱۸»: اجرای دستی گزارش هفتگی وسط روز یا روز دیگه ردیف
    ناقص نمی‌نویسه (ردیفِ نوشته‌شده دیگه به‌روز نمی‌شه). هیچ‌وقت نتیجه‌ی گزارش رو خراب نمی‌کنه؛ شکستش ERROR لاگ می‌شه."""
    now = now or _now_tehran()
    if now.weekday() != SUMMARY_WEEKDAY or now.hour < SUMMARY_MIN_HOUR:
        logger.info(f"ℹ️ ردیف امروز تو خلاصه‌ی روزانه نوشته نشد (فقط پنج‌شنبه بعد از ساعت {SUMMARY_MIN_HOUR}؛ الان {now:%A %H:%M})")
        return
    for commodity in COMMODITIES:
        try:
            ok, appended = summarize_days(commodity, include_today=True)
            logger.info(f"📅 [{commodity}] ردیف امروز تو خلاصه‌ی روزانه: {'نوشته شد' if appended else 'نیاز به نوشتن نبود'}"
                        if ok else f"⚠️ [{commodity}] ردیف امروز تو خلاصه‌ی روزانه نوشته نشد")
        except Exception as e:  # noqa: BLE001
            logger.error(f"❌ [{commodity}] خطا در نوشتن ردیف امروز تو خلاصه‌ی روزانه: {e}")


def main():
    tehran_tz = pytz.timezone(TIMEZONE)
    now = datetime.now(tehran_tz)

    logger.info("=" * 60)
    logger.info("📅 شروع اجرای گزارش هفتگی")
    logger.info("=" * 60)

    # عمداً چک تعطیلی نداریم: گزارش هفتگی خلاصه‌ی داده‌های ثبت‌شده‌ی هفته‌ست، نه یک اجرای
    # بازار. اگه پنج‌شنبه تعطیل رسمی باشه هم باید گزارش (با داده‌ی شنبه تا چهارشنبه) بیاد.
    # اگه هفته اصلاً داده نداشته باشه (مثلاً تعطیلات نوروز)، send_weekly_report خودش لغو می‌کنه.
    logger.info(f"📆 تاریخ اجرا: {now.strftime('%Y-%m-%d')}")

    # اول ردیف «امروز» (پنج‌شنبه) تو تب خلاصه‌ی روزانه نوشته می‌شه، بعد گزارش ساخته می‌شه تا خودش از همون تب بخونه.
    # (اگه نوشتنش شکست بخوره، گزارش امروز رو زنده از تب اصلی می‌سازه و نتیجه‌ی گزارش خراب نمی‌شه.)
    _write_today_summary()

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("❌ TELEGRAM_BOT_TOKEN یا TELEGRAM_CHAT_ID در Secrets تنظیم نشده!")
        return False

    failed = []
    for commodity in COMMODITIES:
        logger.info(f"▶️ [{commodity}] در حال ساخت و ارسال گزارش هفتگی...")
        success = send_weekly_report(commodity, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
        logger.info(f"{'✅' if success else '⚠️'} [{commodity}] گزارش هفتگی {'ارسال شد' if success else 'ارسال نشد'}")
        if not success:
            failed.append(commodity)

    logger.info("=" * 60)
    if failed:
        # exit code ناصفر تا GitHub Actions قرمز بشه (قبلاً حتی با شکست کامل ارسال، run سبز می‌موند).
        # توجه: «داده‌ی کافی نبود → ارسال لغو شد» هم False برمی‌گردونه و همین‌جا قرمز می‌شه.
        logger.error(f"❌ گزارش هفتگی برای این کالاها ارسال نشد: {', '.join(failed)}")
        logger.info("=" * 60)
        return False
    logger.info("✅ اجرای گزارش هفتگی به پایان رسید")
    logger.info("=" * 60)
    return True


if __name__ == "__main__":
    exit_code = 0
    fatal = None
    try:
        exit_code = 0 if main() is not False else 1
    except Exception as e:
        logger.critical(f"💥 خطای بحرانی: {e}", exc_info=True)
        fatal = e
        exit_code = 1
    error_notifier.notify_run_problems("گزارش هفتگی", failed=exit_code != 0, fatal=fatal, min_consecutive=1)
    sys.exit(exit_code)
