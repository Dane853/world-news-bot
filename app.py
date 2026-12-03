
import os
import json
import re
import html
import requests
import feedparser
from datetime import datetime, timezone, timedelta
from time import mktime

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]

RSS_URL = "https://news.google.com/rss?hl=fa&gl=IR&ceid=IR:fa"
SEEN_FILE = "seen.json"

def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()

def translate_to_farsi(text):
    if not text:
        return ""

    try:
        response = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "fa",
                "dt": "t",
                "q": text
            },
            timeout=20
        )
        response.raise_for_status()
        data = response.json()
        translated = "".join(
            part[0] for part in data[0] if part[0]
        )
        return translated.strip() or text
    except Exception:
        return text

def shorten(text, limit=350):
    text = clean(text)
    if not text:
        return "توضیحات بیشتری از منبع خبر دریافت نشد."

    sentences = re.split(r"(?<=[.!?؟])\s+", text)
    short_text = " ".join(sentences[:2])

    if len(short_text) > limit:
        short_text = short_text[:limit].rsplit(" ", 1)[0] + "..."

    return short_text

def send_message(text):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"

    response = requests.post(
        url,
        data={
            "chat_id": CHANNEL,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        },
        timeout=30
    )

    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Telegram send failed")

def main():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            seen = set(json.load(f))
    else:
        seen = set()

    feed = feedparser.parse(RSS_URL)
    now = datetime.now(timezone.utc)
    new_items = []

    for item in feed.entries:
        link = item.get("link", "")

        if not link or link in seen:
            continue

        published = item.get("published_parsed")

        if published:
            published_at = datetime.fromtimestamp(
                mktime(published), timezone.utc
            )

            if now - published_at > timedelta(hours=24):
                continue

        new_items.append(item)

    new_items.sort(
        key=lambda x: x.get("published_parsed") or (),
        reverse=True
    )

    limit = 3 if not seen else 5

    for item in new_items[:limit]:
        title = clean(item.get("title", ""))
        summary = clean(item.get("summary", ""))

        source_data = item.get("source", {})
        source = clean(
            source_data.get("title", "Google News")
            if hasattr(source_data, "get")
            else "Google News"
        )

        if not title:
            continue

        title_fa = translate_to_farsi(title)
        summary_fa = translate_to_farsi(summary)
        summary_fa = shorten(summary_fa)

        message = (
            "🌍 <b>اخبار جهان</b>\n\n"
            f"📰 <b>{html.escape(title_fa)}</b>\n\n"
            f"📝 {html.escape(summary_fa)}\n\n"
            f"📌 منبع: {html.escape(source)}"
        )

        send_message(message)
        seen.add(item.get("link", ""))

    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen)[-2000:], f, ensure_ascii=False)

if __name__ == "__main__":
    main()
