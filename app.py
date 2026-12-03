
import os
import json
import re
import html
import requests
import feedparser
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]
RSS_URL = "https://news.google.com/rss?hl=fa&gl=US&ceid=US:fa"

SEEN_FILE = "seen.json"

def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()

def send_message(text):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    response = requests.post(url, data={
        "chat_id": CHANNEL,
        "text": text,
        "disable_web_page_preview": False
    }, timeout=30)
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
            from time import mktime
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

    # فقط سه خبر جدید در اجرای اول
    limit = 3 if not seen else 5

    for item in new_items[:limit]:
        title = clean(item.get("title", ""))
        summary = clean(item.get("summary", ""))
        source = clean(
            item.get("source", {}).get("title", "Google News")
        )
        link = item.get("link", "")

        if not title:
            continue

        if summary:
            summary = summary[:650]
        else:
            summary = "برای جزئیات بیشتر، متن خبر را در منبع اصلی بخوانید."

        message = (
            "🌍 <b>اخبار جهان</b>\n\n"
            f"📰 <b>{html.escape(title)}</b>\n\n"
            f"📝 {html.escape(summary)}\n\n"
            f"📌 منبع: {html.escape(source)}\n"
            f"🔗 <a href=\"{html.escape(link, quote=True)}\">مشاهده خبر اصلی</a>\n\n"
            "🌐 World News"
        )

        send_message(message)
        seen.add(link)

    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen)[-2000:], f, ensure_ascii=False)

if __name__ == "__main__":
    main()
