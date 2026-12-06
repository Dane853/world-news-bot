import os
import json
import logging
import requests

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

TEHRAN = ZoneInfo("Asia/Tehran")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
CONFIG_URL = os.getenv("NEWS_CONFIG_URL", "")
CONFIG_SECRET = os.getenv("NEWS_CONFIG_SECRET", "")

STATE_FILE = "market_state.json"
THRESHOLD = 2.0

RATE_URL = "https://nerkhara.com/api/v1/latest.json"
KRAKEN_URL = "https://api.kraken.com/0/public/Ticker"

ASSETS = {
    "usd": "دلار بازار آزاد",
    "usdt": "تتر بازار ایران",
    "eur": "یورو",
    "gold-18k": "طلای ۱۸ عیار"
}


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        if isinstance(data, dict):
            data.setdefault("prices", {})
            data.setdefault("pending", {})
            return data

    except (OSError, ValueError):
        pass

    return {
        "prices": {},
        "pending": {}
    }


def save_state(state):
    temp = STATE_FILE + ".tmp"

    with open(temp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)

    os.replace(temp, STATE_FILE)


def get_channels():
    response = requests.get(
        CONFIG_URL,
        headers={
            "Authorization": f"Bearer {CONFIG_SECRET}"
        },
        timeout=20
    )

    response.raise_for_status()
    data = response.json()

    if data.get("paused"):
        return []

    channels = data.get("channels", [])

    if not isinstance(channels, list):
        raise ValueError("Invalid channel configuration")

    return list(dict.fromkeys(
        str(c).strip()
        for c in channels
        if isinstance(c, str) and c.strip()
    ))


def parse_time(value):
    dt = datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt


def get_iran_prices():
    response = requests.get(RATE_URL, timeout=20)
    response.raise_for_status()

    data = response.json()
    items = data.get("items", [])

    if not isinstance(items, list):
        raise ValueError("Invalid price data")

    now = datetime.now(timezone.utc)
    prices = {}

    for item in items:
        if not isinstance(item, dict):
            continue

        key = item.get("id")

        if key not in ASSETS:
            continue

        try:
            if item.get("stale") is True:
                continue

            price = float(item["price"])
            updated = parse_time(item["updated_utc"])

            age = (now - updated).total_seconds()

            if price <= 0 or age < -300 or age > 1200:
                continue

            unit = item.get("unit", "")

            if unit == "IRT":
                unit = "تومان"

            if key == "gold-18k":
                unit = "تومان برای هر گرم"

            prices[key] = {
                "name": ASSETS[key],
                "price": price,
                "unit": unit,
                "source": "NerkhAra (nerkhara.com)",
                "updated": item["updated_utc"]
            }

        except (KeyError, TypeError, ValueError):
            logging.warning("Invalid price item: %s", key)

    return prices


def get_global_usdt():
    response = requests.get(
        KRAKEN_URL,
        params={"pair": "USDTUSD"},
        timeout=20
    )

    response.raise_for_status()

    data = response.json()

    if data.get("error"):
        raise ValueError("Kraken returned an error")

    result = data.get("result", {})

    if not result:
        raise ValueError("Kraken price is missing")

    ticker = next(iter(result.values()))
    price = float(ticker["c"][0])

    if price <= 0:
        raise ValueError("Invalid global USDT price")

    return {
        "name": "تتر جهانی",
        "price": price,
        "unit": "دلار آمریکا",
        "source": "Kraken",
        "updated": datetime.now(timezone.utc).isoformat()
    }


def send_message(channel, message):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": channel,
                "text": message
            },
            timeout=20
        )

        data = response.json()

        if response.ok and data.get("ok") is True:
            return True

        logging.error(
            "Telegram rejected message for a channel"
        )

    except Exception as error:
        logging.error(
            "Telegram send failed: %s",
            type(error).__name__
        )

    return False


def format_number(value):
    if abs(value) >= 1000:
        return f"{value:,.0f}"

    return f"{value:.4f}".rstrip("0").rstrip(".")


def make_alert(name, old, new, unit, source):
    change = ((new - old) / old) * 100

    if change > 0:
        direction = "افزایش"
        symbol = "📈"
    else:
        direction = "کاهش"
        symbol = "📉"

    now = datetime.now(TEHRAN)

    return (
        f"🚨 هشدار تغییر قیمت بازار\n\n"
        f"{symbol} {name}: {direction} {abs(change):.2f}٪\n\n"
        f"قیمت قبلی: {format_number(old)} {unit}\n"
        f"قیمت جدید: {format_number(new)} {unit}\n"
        f"میزان تغییر: {format_number(abs(new-old))} {unit}\n\n"
        f"منبع: {source}\n"
        f"زمان بررسی: {now.strftime('%Y-%m-%d %H:%M')} تهران"
    )


def main():
    if not TOKEN or not CONFIG_URL or not CONFIG_SECRET:
        logging.error("Required environment variables are missing")
        return

    try:
        channels = get_channels()
    except Exception:
        logging.exception("Could not load channel configuration")
        return

    if not channels:
        logging.info("No active channels or publishing is paused")
        return

    prices = {}

    try:
        prices.update(get_iran_prices())
    except Exception:
        logging.exception("Iran price source failed")

    try:
        prices["global_usdt"] = get_global_usdt()
    except Exception:
        logging.exception("Global USDT source failed")

    if not prices:
        logging.warning("No valid prices available")
        return

    state = load_state()
    previous = state["prices"]
    pending = state["pending"]

    for key, item in prices.items():

        # Retry an alert that was not delivered to every channel.
        if key in pending:
            event = pending[key]

            for channel in list(event["pending_channels"]):
                if send_message(channel, event["message"]):
                    event["pending_channels"].remove(channel)

            if not event["pending_channels"]:
                previous[key] = event["new_price"]
                del pending[key]

            continue

        current = item["price"]
        old = previous.get(key)

        # First run: save prices without sending alerts.
        if old is None:
            previous[key] = current
            logging.info("Initial price saved: %s", key)
            continue

        old = float(old)

        if old <= 0:
            previous[key] = current
            continue

        change = abs((current - old) / old) * 100

        if change < THRESHOLD:
            previous[key] = current
            continue

        message = make_alert(
            item["name"],
            old,
            current,
            item["unit"],
            item["source"]
        )

        pending[key] = {
            "new_price": current,
            "message": message,
            "pending_channels": list(channels)
        }

        event = pending[key]

        for channel in list(event["pending_channels"]):
            if send_message(channel, message):
                event["pending_channels"].remove(channel)

        if not event["pending_channels"]:
            previous[key] = current
            del pending[key]

        logging.info(
            "Price movement detected: %s %.2f%%",
            key,
            change
        )

    save_state(state)
    logging.info("Market alert check completed")


if __name__ == "__main__":
    main()
