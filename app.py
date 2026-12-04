
import os
import json
import re
import html
import calendar
import requests
import feedparser
from difflib import SequenceMatcher
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]
CF_TOKEN = os.environ["CLOUDFLARE_API_TOKEN"]
CF_ACCOUNT = os.environ["CLOUDFLARE_ACCOUNT_ID"]

RSS_URL = "https://news.google.com/rss?hl=fa&gl=IR&ceid=IR:fa"
SEEN_FILE = "seen.json"

MODEL = "@cf/meta/llama-3.1-8b-instruct"
AI_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{CF_ACCOUNT}/ai/v1/chat/completions"
)

CATEGORIES = {
    "سیاست": "🏛",
    "اقتصاد": "💰",
    "فناوری": "💻",
    "علم": "🔬",
    "ورزش": "⚽",
    "حوادث": "🚨",
    "محیط زیست": "🌱",
    "سلامت": "🏥",
    "سایر": "🌍"
}


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def load_history():
    if not os.path.exists(SEEN_FILE):
        return set(), []

    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        # سازگاری با نسخهٔ قدیمی که فقط فهرست لینک‌ها داشت
        if isinstance(data, list):
            return set(data), []

        return set(data.get("links", [])), data.get("titles", [])

    except Exception:
        return set(), []


def save_history(links, titles):
    data = {
        "links": list(links)[-2000:],
        "titles": titles[-1000:]
    }

    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def is_similar(title, old_titles):
    normalized = re.sub(r"[^\w\s]", "", title.lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()

    for old in old_titles:
        old_normalized = re.sub(r"[^\w\s]", "", old.lower())
        old_normalized = re.sub(r"\s+", " ", old_normalized).strip()

        if normalized and old_normalized:
            if SequenceMatcher(
                None, normalized, old_normalized
            ).ratio() >= 0.84:
                return True

    return False


def summarize_with_ai(items):
    news_data = []

    for i, item in enumerate(items):
        source_data = item.get("source", {})
        source = (
            source_data.get("title", "Google News")
            if hasattr(source_data, "get")
            else "Google News"
        )

        news_data.append({
            "id": i,
            "title": clean(item.get("title", "")),
            "description": clean(item.get("summary", "")),
            "source": clean(source)
        })

    prompt = f"""
خبرهای زیر را بررسی کن و فقط خبرهای مهم و قابل انتشار را انتخاب کن.

قوانین:
- خروجی حتماً JSON معتبر باشد و هیچ متن اضافه‌ای ننویس.
- خبرهای تکراری یا بسیار مشابه را فقط یک بار نگه دار.
- خبرهای کم‌اهمیت، شایعات، تبلیغات و خبرهای بدون اطلاعات کافی را حذف کن.
- فقط از اطلاعات داده‌شده استفاده کن؛ چیزی اختراع نکن.
- عنوان را به فارسی روان و کوتاه بنویس.
- خلاصه فقط یک جملهٔ کوتاه و طبیعی فارسی باشد.
- از ترجمهٔ کلمه‌به‌کلمه و عبارت‌های اضافی خودداری کن.
- دسته‌بندی فقط یکی از این موارد باشد:
  سیاست، اقتصاد، فناوری، علم، ورزش، حوادث،
  محیط زیست، سلامت، سایر
- اهمیت را از ۱ تا ۵ تعیین کن.
- فقط خبرهایی با اهمیت ۳ یا بیشتر را نگه دار.

ساختار خروجی:
{{
  "items": [
    {{
      "id": 0,
      "keep": true,
      "category": "فناوری",
      "importance": 4,
      "title": "عنوان فارسی کوتاه",
      "summary": "خلاصهٔ یک‌جمله‌ای فارسی."
    }}
  ]
}}

خبرها:
{json.dumps(news_data, ensure_ascii=False)}
"""

    response = requests.post(
        AI_URL,
        headers={
            "Authorization": f"Bearer {CF_TOKEN}",
            "Content-Type": "application/json"
        },
        json={
            "model": MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": "تو دبیر حرفه‌ای یک رسانه خبری فارسی هستی."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            "temperature": 0.2,
            "max_tokens": 1800
        },
        timeout=90
    )

    response.raise_for_status()
    result = response.json()

    content = result["choices"][0]["message"]["content"]
    content = content.strip()

    # حذف احتمالی علامت‌های Markdown
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)

    return json.loads(content)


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
    seen_links, seen_titles = load_history()

    feed = feedparser.parse(RSS_URL)
    now = datetime.now(timezone.utc)

    candidates = []

    for item in feed.entries:
        link = item.get("link", "")
        if not link or link in seen_links:
            continue

        published = item.get("published_parsed")

        if published:
            published_at = datetime.fromtimestamp(
                calendar.timegm(published),
                timezone.utc
            )

            if now - published_at > timedelta(hours=24):
                continue

        if not clean(item.get("title", "")):
            continue

        candidates.append(item)

    candidates.sort(
        key=lambda x: x.get("published_parsed") or (),
        reverse=True
    )

    # در هر اجرا حداکثر ۸ خبر برای هوش مصنوعی
    candidates = candidates[:8]

    if not candidates:
        print("No new news.")
        return

    print(f"Sending {len(candidates)} news items to AI...")

    # اگر درخواست هوش مصنوعی شکست بخورد، خبرها را منتشر نمی‌کنیم
    ai_result = summarize_with_ai(candidates)
    results = ai_result.get("items", [])

    published_count = 0

    for result in results:
        try:
            index = int(result.get("id", -1))

            if index < 0 or index >= len(candidates):
                continue

            item = candidates[index]
            link = item.get("link", "")

            if not result.get("keep", False):
                seen_links.add(link)
                continue

            title = clean(result.get("title", ""))
            summary = clean(result.get("summary", ""))
            category = clean(result.get("category", "سایر"))

            importance = int(result.get("importance", 0))

            if not title or not summary or importance < 3:
                seen_links.add(link)
                continue

            if category not in CATEGORIES:
                category = "سایر"

            if is_similar(title, seen_titles):
                seen_links.add(link)
                continue

            source_data = item.get("source", {})
            source = (
                source_data.get("title", "Google News")
                if hasattr(source_data, "get")
                else "Google News"
            )

            emoji = CATEGORIES[category]

            message = (
                f"🌍 <b>اخبار جهان</b>\n\n"
                f"{emoji} <b>{html.escape(category)}</b>\n\n"
                f"📰 <b>{html.escape(title)}</b>\n\n"
                f"📝 {html.escape(summary)}\n\n"
                f"📌 منبع: {html.escape(clean(source))}\n"
                f'<a href="{html.escape(link, quote=True)}">'
                f"مشاهده خبر</a>"
            )

            send_message(message)

            seen_links.add(link)
            seen_titles.append(title)
            published_count += 1

        except Exception as error:
            print(f"Skipping one item: {error}")

    save_history(seen_links, seen_titles)

    print(f"Published {published_count} news items.")


if __name__ == "__main__":
    main()
