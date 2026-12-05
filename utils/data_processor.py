# utils/data_processor.py
"""پردازش و تحلیل داده‌های بازار طلا و نقره (commodity-generic)"""

import pandas as pd
import numpy as np
import logging
from config import ASSET_ORDER, PRICING_FACTORS, TROY_OZ, ESKEH_SLUG, ESKEH_RIAL_SCALE

pd.set_option("future.no_silent_downcasting", True)
logger = logging.getLogger(__name__)

pd.options.display.float_format = "{:,.2f}".format


# ==============================================================================
# ورودی اصلی
# ==============================================================================

def process_market_data(
    commodity, market_data, global_price, dollar_last_trade,
    yesterday_close=None, global_price_yesterday=None,
):
    """
    پردازش کامل داده‌ی یک کالا (gold یا silver).

    Args:
        commodity: 'gold' یا 'silver'
        market_data: خروجی fetch_market_data → {'intrinsic_data':..., 'funds_data':...}
        global_price: قیمت جهانی انس (از fetch_light_chart)
        dollar_last_trade: دلار بازار آزاد (از fetch_dollar_prices/تلگرام)
        yesterday_close: قیمت دلار دیروز (اختیاری)
        global_price_yesterday: قیمت جهانی دیروز (اختیاری)
    """
    try:
        if commodity not in ASSET_ORDER or commodity not in PRICING_FACTORS:
            raise ValueError(f"کالای نامعتبر یا بدون تنظیمات: {commodity}")

        intrinsic_json = market_data["intrinsic_data"]["data"]
        funds_raw = market_data["funds_data"]

        assets_df = pd.DataFrame(intrinsic_json["assets"])
        try:
            # ⚠️ ۱۴۰۵/۰۷/۱۱: رهاورد (اندپوینت intrinsic-values) این کلید رو از
            # 'warehouse_receipt_systems' به 'commodity_contracts' تغییر نام داد
            # (تأیید شده با نمونه‌ی واقعی JSON — ساختار آیتم‌ها یکسانه: slug،
            # trade_symbol، name، value، volume، asset_id, ...، و slug شمش
            # طلا/نقره هنوز دقیقاً 'شمش-طلا'/'شمش-نقره'ست، هم‌خونِ BULLION_KEY).
            warehouse_json = intrinsic_json["commodity_contracts"]
        except KeyError:
            # اگه بازم این کلید نبود (مثلاً دوباره تغییر نام داد)، به‌جای یه
            # traceback خام، کلیدهای سطح بالای واقعی رو لاگ می‌کنیم تا دفعه‌ی
            # بعد بدون حدس زدن مستقیم بفهمیم اسم جدید چیه.
            logger.error(
                f"❌ [{commodity}] کلید 'commodity_contracts' تو پاسخ "
                f"intrinsic-values نیست — احتمالاً API بالادستی دوباره ساختار "
                f"جوابش رو عوض کرده. کلیدهای سطح بالای موجود الان: "
                f"{list(intrinsic_json.keys())}"
            )
            raise
        warehouse_df = pd.DataFrame(warehouse_json)

        assets_df = flatten_entities(assets_df, "related_entities")
        warehouse_df = flatten_entities(warehouse_df, "related_entities")

        assets_df.drop(
            [
                "entity_id", "type", "asset_id", "short_name",
                "intrinsic_value", "price_bubble", "price_bubble_percent",
                "calculated_usdirr", "name",
            ],
            axis=1, inplace=True, errors="ignore",
        )
        assets_df.set_index("slug", inplace=True)

        warehouse_df.drop(
            [
                "entity_id", "type", "asset_id", "short_name",
                "intrinsic_value", "price_bubble", "price_bubble_percent",
                "calculated_usdirr", "trade_symbol", "name", "value", "volume",
            ],
            axis=1, inplace=True, errors="ignore",
        )
        warehouse_df.set_index("slug", inplace=True)

        dfp = pd.concat([warehouse_df, assets_df])
        dfp = dfp[~dfp.index.duplicated(keep="first")]

        dfp["trade_date"] = dfp["last_trade_time"].str[:10]
        dfp["last_trade_time"] = dfp["last_trade_time"].str[11:19]

        dfp["close_price_change_percent"] = (
            pd.to_numeric(dfp["close_price_change_percent"], errors="coerce") * 100
        ).round(2)

        missing_assets = [s for s in ASSET_ORDER[commodity] if s not in dfp.index]
        if missing_assets:
            logger.warning(f"⚠️ [{commodity}] دارایی‌های غایب در پاسخ API (NaN می‌شن): {missing_assets}")
        dfp = dfp.reindex(ASSET_ORDER[commodity])

        dfp = apply_raw_price_scales(dfp)
        dfp.insert(1, "Value", np.nan)
        dfp["pricing_dollar"] = np.nan
        dfp[f"pricing_{commodity}"] = np.nan

        dfp = calculate_values(dfp, commodity, global_price, dollar_last_trade)

        Fund_df = process_funds_data(funds_raw, commodity)

        return {
            "dfp": dfp,
            "Fund_df": Fund_df,
            "commodity": commodity,
            "global_price": global_price,
            "dollar_last_trade": dollar_last_trade,
            "yesterday_close": yesterday_close,
            "global_price_yesterday": global_price_yesterday,
        }

    except Exception as e:
        logger.error(f"❌ [{commodity}] خطا در پردازش داده‌ها: {e}", exc_info=True)
        return None


def flatten_entities(df, list_col="related_entities"):
    if list_col in df.columns:
        records = df.to_dict(orient="records")
        # json_normalize ردیف‌هایی که لیستشون خالی/None هست رو بی‌صدا حذف می‌کنه؛ صریح حذف و لاگ می‌کنیم
        # تا «غیب‌شدن یک دارایی» از API تو لاگ دیده بشه (بعدش close_price اون دارایی NaN می‌شه).
        dropped = [r.get("slug") for r in records if not (isinstance(r.get(list_col), list) and r.get(list_col))]
        if dropped:
            logger.warning(f"⚠️ {len(dropped)} ردیف بدون {list_col} حذف شد: {dropped}")
            records = [r for r in records if isinstance(r.get(list_col), list) and r.get(list_col)]
        return pd.json_normalize(
            records,
            list_col,
            meta=[col for col in df.columns if col != list_col],
            errors="ignore",
        )
    return df


# نمادهایی که رهاورد قیمتشون رو «×۱۰۰ = تومان» می‌ده (مثلاً 2,540,060 → 254,006,000 تومان). اینجا به ریال هم‌مقیاس
# بقیه‌ی دارایی‌ها (×۱۰۰۰) می‌بریمشون تا همه‌جا (نمایش با divisor=10، حباب، دلار/اونس ضمنی) جواب درست بده.
# قبلاً «سطلا» (سکه بورس کالا) این تبدیل رو نداشت و ÷۱۰ نمایش داده می‌شد. نماد جدیدی با همین ویژگی رو اینجا اضافه کن.
RAW_PRICE_SCALE = {
    ESKEH_SLUG: ESKEH_RIAL_SCALE,
    "سطلا": 1000,
}


def apply_raw_price_scales(dfp):
    """close_price نمادهای RAW_PRICE_SCALE رو ضرب می‌کنه. نمادی که تو پاسخ نبود (یا قیمتش NaN) دست نمی‌خوره."""
    present = [slug for slug in RAW_PRICE_SCALE if slug in dfp.index]
    if not present:
        return dfp
    dfp = dfp.copy()
    dfp["close_price"] = pd.to_numeric(dfp["close_price"], errors="coerce").astype(float)
    for slug in present:
        dfp.loc[slug, "close_price"] = dfp.loc[slug, "close_price"] * RAW_PRICE_SCALE[slug]
    return dfp


def weighted_mean(df, col, weight="value"):
    """
    میانگین وزنی که ردیف‌های دارای NaN (در مقدار یا وزن) رو هم از صورت و هم از مخرج حذف می‌کنه.
    (قبلاً مخرج = جمع وزن همه‌ی صندوق‌ها بود، پس صندوقی که مقدارش NaN بود میانگین رو به سمت صفر می‌کشید.)

    Returns:
        float | None: None یعنی هیچ ردیفِ معتبری نبود (داده‌ی ناقص — نه صفر ساختگی)؛
        0.0 یعنی ردیف معتبر بود ولی جمع وزن‌ها صفر بود (مثلاً هنوز معامله‌ای نشده).
    """
    if df is None or df.empty or col not in df.columns or weight not in df.columns:
        return None
    vals = pd.to_numeric(df[col], errors="coerce")
    w = pd.to_numeric(df[weight], errors="coerce")
    mask = vals.notna() & w.notna()
    if not mask.any():
        return None
    denom = w[mask].sum()
    if denom == 0:
        return 0.0
    return float((vals[mask] * w[mask]).sum() / denom)


# ==============================================================================
# صندوق‌ها (تریدرآرنا) — snapshot API جدید (تودرتو، از ۲۰۲۶/۰۵ به بعد)
# ==============================================================================

def _dig(d, *path, default=None):
    """دسترسی امن به کلیدهای تودرتو؛ اگر هرجای مسیر None/غایب بود، default برمی‌گرداند."""
    cur = d
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur if cur is not None else default


def process_funds_data(data, commodity):
    """
    پردازش داده‌ی صندوق‌های یک کالا از تریدرآرنا.

    ⚠️ از ۲۰۲۶/۰۵ اندپوینت قدیمی (CSV آرایه‌ای ایندکس‌محور) با یک snapshot
    JSON تودرتو جایگزین شد: {"rows": [{"symbol":..., "static":{...},
    "risk":{...}, "live":{...}}, ...]}. این تابع همان نام‌ستون‌های قبلی را
    تولید می‌کند تا main.py / alerts.py بدون تغییر کار کنند.
    """
    rows = data.get("rows") if isinstance(data, dict) else data

    if not rows:
        logger.warning(f"⚠️ [{commodity}] داده‌ی صندوق‌ها خالی است")
        return pd.DataFrame()

    extracted_data = []
    for row in rows:
        extracted_row = {
            "symbol": row.get("symbol"),
            "id": row.get("id"),
            "isin": _dig(row, "static", "identity", "cisin"),
            "category": _dig(row, "static", "fund", "classification", "tag"),

            # قیمت‌ها و درصد تغییرات
            "close_price": _dig(row, "live", "market", "prices", "close"),
            "open_price": _dig(row, "live", "market", "prices", "open"),  # قیمت باز شدن (هشدار حرکت روزانه)
            "close_price_change_percent": _dig(row, "live", "market", "changes", "closePercent"),
            "final_price": _dig(row, "live", "market", "prices", "closing"),
            "final_price_change_percent": _dig(row, "live", "market", "changes", "closingPercent"),

            # حجم/ارزش معاملات
            "volume": _dig(row, "live", "market", "trading", "volume"),
            "value": _dig(row, "live", "market", "trading", "value"),

            # سرانه‌ها و پول حقیقی
            "sarane_kharid": _dig(row, "live", "market", "clientType", "realBuyPerCapitaValue"),
            "sarane_forosh": _dig(row, "live", "market", "clientType", "realSellPerCapitaValue"),
            "buy_power": _dig(row, "live", "market", "clientType", "buyPower"),
            # میانگین ۲۰ روزه‌ی قدرت خرید (static.marketHistory.buyPower: پنجره‌های ۵/۱۰/۲۰/۶۰ روز)
            "buy_power_avg20": _dig(row, "static", "marketHistory", "buyPower", "20"),
            "pol_hagigi": _dig(row, "live", "market", "clientType", "moneyFlowValue"),
            "buy_order_value": _dig(row, "live", "market", "orders", "buyValue"),
            "sell_order_value": _dig(row, "live", "market", "orders", "sellValue"),

            # بازدهی‌های دوره‌ای (بر مبنای قیمت پایانی/آخرین)
            "weekly_return": _dig(row, "live", "fund", "priceReturns", "5"),
            "monthly_return": _dig(row, "live", "fund", "priceReturns", "20"),
            "3_month_return": _dig(row, "live", "fund", "priceReturns", "60"),

            # NAV و حباب
            "net_asset": _dig(row, "static", "fund", "netAsset"),
            "NAV": _dig(row, "live", "fund", "currentNav"),
            "nominal_bubble": _dig(row, "live", "fund", "bubblePercent"),
            "NAV_change_percent": _dig(row, "live", "fund", "navReturns", "1"),
            "nav_monthly_return": _dig(row, "live", "fund", "navReturns", "20"),
            "avg_monthly_bubble": _dig(row, "static", "fund", "bubbleHistory", "average", "20"),

            # میانگین ارزش معاملات هفتگی (۵ روزه) و ماهانه (۲۰ روزه)
            "avg_weekly_value": _dig(row, "static", "marketHistory", "averageValue", "5"),
            "avg_monthly_value": _dig(row, "static", "marketHistory", "averageValue", "20"),
            "value_to_avg_ratio": _dig(row, "live", "market", "historyDerived", "valueToAverage", "20"),

            # ورود پول تجمعی ماهانه (۲۰ روز معاملاتی)
            "cumulative_money_flow_20": _dig(row, "static", "marketHistory", "cumulativeMoneyFlow", "20"),

            # میانگین روزانه‌ی پول حقیقی ۵ روز اخیر (علامت‌دار؛ = جمع ۵ روزه ÷ ۵)
            "avg_money_flow_5": _dig(row, "static", "marketHistory", "averageMoneyFlow", "5"),
        }
        extracted_data.append(extracted_row)

    Fund_df = pd.DataFrame(extracted_data)
    Fund_df = Fund_df.set_index("symbol")

    Fund_df["value"] = pd.to_numeric(Fund_df["value"], errors="coerce") / 10_000_000_000
    Fund_df["sarane_kharid"] = pd.to_numeric(Fund_df["sarane_kharid"], errors="coerce") / 10_000_000
    Fund_df["sarane_forosh"] = pd.to_numeric(Fund_df["sarane_forosh"], errors="coerce") / 10_000_000
    Fund_df["pol_hagigi"] = pd.to_numeric(Fund_df["pol_hagigi"], errors="coerce") / 10_000_000_000

    Fund_df["avg_monthly_value"] = (
        Fund_df["avg_monthly_value"].replace("-", pd.NA)
        .pipe(pd.to_numeric, errors="coerce") / 10_000_000_000
    )

    Fund_df["avg_weekly_value"] = (
        Fund_df["avg_weekly_value"].replace("-", pd.NA)
        .pipe(pd.to_numeric, errors="coerce") / 10_000_000_000
    )

    Fund_df["cumulative_money_flow_20"] = (
        pd.to_numeric(Fund_df["cumulative_money_flow_20"], errors="coerce") / 10_000_000_000
    )

    Fund_df["avg_money_flow_5"] = (
        pd.to_numeric(Fund_df["avg_money_flow_5"], errors="coerce") / 10_000_000_000
    )

    Fund_df["NAV_change_percent"] = pd.to_numeric(
        Fund_df["NAV_change_percent"], errors="coerce"
    ).round(2)

    for col in ["weekly_return", "monthly_return", "3_month_return", "nav_monthly_return"]:
        if col in Fund_df.columns:
            Fund_df[col] = pd.to_numeric(Fund_df[col], errors="coerce").round(2)

    Fund_df["net_asset"] = (
        Fund_df["net_asset"].replace("-", pd.NA)
        .pipe(pd.to_numeric, errors="coerce").fillna(0) / 10_000_000_000
    )

    Fund_df["ekhtelaf_sarane"] = Fund_df["sarane_kharid"] - Fund_df["sarane_forosh"]
    Fund_df["pol_to_value_ratio"] = (
        (Fund_df["pol_hagigi"] / Fund_df["avg_monthly_value"].replace(0, np.nan)) * 100
    ).astype(float).round(2)

    Fund_df["final_price_change"] = pd.to_numeric(
        Fund_df["final_price_change_percent"], errors="coerce"
    ).round(2)

    # قدرت خرید (buyPower) از API؛ قبلاً با final_columns حذف می‌شد. انتهای لیست اضافه می‌شه تا ترتیب بقیه ستون‌ها عوض نشه.
    if "buy_power" in Fund_df.columns:
        Fund_df["buy_power"] = pd.to_numeric(Fund_df["buy_power"], errors="coerce")
    if "buy_power_avg20" in Fund_df.columns:
        Fund_df["buy_power_avg20"] = pd.to_numeric(Fund_df["buy_power_avg20"], errors="coerce")

    Fund_df["value_to_avg_ratio"] = pd.to_numeric(
        Fund_df["value_to_avg_ratio"], errors="coerce"
    ).round(2)

    Fund_df["avg_monthly_bubble"] = pd.to_numeric(
        Fund_df["avg_monthly_bubble"], errors="coerce"
    ).round(2)

    Fund_df.sort_values(by="value", ascending=False, inplace=True)

    Fund_df["open_price"] = pd.to_numeric(Fund_df["open_price"], errors="coerce")

    final_columns = [
        "close_price", "open_price", "NAV", "nominal_bubble", "avg_monthly_bubble",
        "NAV_change_percent", "close_price_change_percent", "final_price_change",
        "weekly_return", "monthly_return", "nav_monthly_return", "3_month_return",
        "net_asset", "sarane_kharid", "sarane_forosh", "ekhtelaf_sarane",
        "pol_hagigi", "avg_money_flow_5", "cumulative_money_flow_20", "pol_to_value_ratio",
        "value", "avg_weekly_value", "avg_monthly_value", "value_to_avg_ratio",
        "buy_power", "buy_power_avg20",
    ]
    existing_columns = [col for col in final_columns if col in Fund_df.columns]
    Fund_df = Fund_df[existing_columns]

    logger.info(f"✅ [{commodity}] Fund_df پردازش شد - {len(Fund_df)} صندوق با {len(Fund_df.columns)} ستون")
    return Fund_df


# ==============================================================================
# فرمول ارزش ذاتی (Value) — commodity-generic
# ==============================================================================

def calculate_values(dfp, commodity, global_price, dollar_last_trade):
    """
    Value = (dollar_last_trade * global_price / TROY_OZ) * purity * weight * scale
    ضرایب per-asset از config.PRICING_FACTORS[commodity] خوانده می‌شوند
    (ترتیب باید با ASSET_ORDER[commodity] هم‌راستا باشد).
    """
    factors = PRICING_FACTORS[commodity]

    if len(factors) != len(dfp):
        logger.warning(
            f"⚠️ [{commodity}] تعداد PRICING_FACTORS ({len(factors)}) "
            f"با تعداد دارایی‌ها ({len(dfp)}) برابر نیست"
        )

    base = (dollar_last_trade * global_price) / TROY_OZ

    for i, f in enumerate(factors):
        if i >= len(dfp.index):
            break
        idx = dfp.index[i]
        dfp.loc[idx, "Value"] = base * f["purity"] * f["weight"] * f["scale"]

    dfp["Bubble"] = ((dfp["close_price"] - dfp["Value"]) / dfp["Value"]) * 100

    price_col = f"pricing_{commodity}"

    # pricing_dollar / pricing_{commodity}: فقط برای ۵ دارایی اصلی
    # (برای کالاهایی با کمتر از ۵ دارایی مثل نقره، خودکار روی همه اعمال می‌شود)
    for i in range(min(5, len(dfp))):
        idx = dfp.index[i]
        f = factors[i]
        factor = f["purity"] * f["weight"]
        scale = f["scale"]
        close = dfp.loc[idx, "close_price"]

        dfp.loc[idx, "pricing_dollar"] = (close * TROY_OZ) / (global_price * factor) / scale
        dfp.loc[idx, price_col] = ((close / factor) * TROY_OZ) / dollar_last_trade / scale

    # قبلاً astype(int) اعشار رو truncate می‌کرد: مثلاً اونس ضمنی نقره 47.9$ → 47 (≈۲٪ خطا در diff).
    # Value/close_price (ریال) → گرد به int؛ pricing_* → float با ۴ رقم اعشار (فرمت نمایش تو مصرف‌کننده‌هاست).
    dfp = dfp.copy()
    dfp[["Value", "close_price"]] = (
        dfp[["Value", "close_price"]].replace([np.inf, -np.inf], np.nan).fillna(0).round().astype("int64")
    )
    pricing_cols = ["pricing_dollar", price_col]
    dfp[pricing_cols] = (
        dfp[pricing_cols].replace([np.inf, -np.inf], np.nan).fillna(0).astype(float).round(4)
    )

    dfp = dfp[
        [
            "close_price", "Value", "Bubble", "close_price_change_percent",
            "pricing_dollar", price_col, "trade_date", "last_trade_time",
        ]
    ]

    return dfp
