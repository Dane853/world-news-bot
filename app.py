
import os
import re
import json
import html
import time
import hashlib
import logging
import calendar
import requests
import feedparser

from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from urllib.parse import urlparse

# ================ CONFIG ================

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]

CF_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "")
CF_ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
GROQ_KEY = os.getenv("GROQ_API_KEY", "")

CF_MODEL = "@cf/qwen/qwen3.8-27b"
GROQ_MODEL = "openai/gpt-oss-120b"

CF_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{CF_ACCOUNT}/ai/v1/chat/completions"
)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

STATE_FILE = "seen.json"

MAX_NEWS_PER_RUN = 10
MAX_HISTORY = 3000
MIN_IMPORTANCE = 3

RSS_FEEDS = [
    "https://news.google.com/rss?hl=fa&gl=IR&ceid=IR:fa",
    "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en",
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://www.theguardian.com/world/rss",
]

CATEGORIES = {
    "سیاست": "🏛",
    "اقتصاد": "💰",
    "فناوری": "💻",
    "علم": "🔬",
    "ورزش": "⚽",
    "حوادث": "🚨",
    "محیط زیست": "🌱",
    "سلامت": "🏥",
    "سایر": "🌍",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

# ================ TEXT ================

def clean(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def normalize(value):
    value = clean(value).lower()
    value = value.replace("ي", "ی").replace("ك", "ک")
    value = re.sub(r"[^\w\s]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def similarity(a, b):
    a = normalize(a)
    b = normalize(b)

    if not a or not b:
        return 0

    return SequenceMatcher(None, a, b).ratio()


def is_duplicate(title, old_titles):
    for old in old_titles:
        if similarity(title, old) >= 0.84:
            return True
    return False


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ================ HISTORY ================

def load_state():
    today = datetime.now(timezone.utc).date().isoformat()

    default = {
        "links": [],
        "titles": [],
        "usage": {
            "date": today,
            "requests": 0,
            "provider": ""
        }
    }

    if not os.path.exists(STATE_FILE):
        return default

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

        # سازگاری با نسخه قدیمی که فقط لیست لینک داشت
        if isinstance(data, list):
            data = {
                "links": data,
                "titles": [],
                "usage": {}
            }

        if not isinstance(data, dict):
            return default

        data.setdefault("links", [])
        data.setdefault("titles", [])
        data.setdefault("usage", {})

        if not isinstance(data["links"], list):
            data["links"] = []

        if not isinstance(data["titles"], list):
            data["titles"] = []

        if data["usage"].get("date") != today:
            data["usage"] = {
                "date": today,
                "requests": 0,
                "provider": ""
            }

        return data

    except Exception:
        logging.exception("History loading failed")
        raise


def save_state(state):
    state["links"] = state["links"][-MAX_HISTORY:]
    state["titles"] = state["titles"][-MAX_HISTORY:]

    temporary = STATE_FILE + ".tmp"

    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False)

    os.replace(temporary, STATE_FILE)


# ================ RSS ================

def get_image(entry):
    for item in entry.get("media_content", []):
        url = item.get("url")
        if url:
            return url

    for item in entry.get("media_thumbnail", []):
        url = item.get("url")
        if url:
            return url

    for item in entry.get("enclosures", []):
        url = item.get("href") or item.get("url")
        mime = item.get("type", "")

        if url and mime.startswith("image/"):
            return url

    summary = entry.get("summary", "")

    match = re.search(
        r'<img[^>]+src=["\']([^"\']+)["\']',
        summary,
        re.IGNORECASE
    )

    return match.group(1) if match else None


def fetch_news(seen_links):
    found = {}

    for feed_url in RSS_FEEDS:
        try:
            response = requests.get(
                feed_url,
                headers={"User-Agent": "WorldNewsBot/1.0"},
                timeout=20
            )
            response.raise_for_status()

            feed = feedparser.parse(response.content)

            for entry in feed.entries:
                link = entry.get("link", "")
                title = clean(entry.get("title", ""))

                if not link or not title or link in seen_links:
                    continue

                published = entry.get("published_parsed")

                if published:
                    published_at = datetime.fromtimestamp(
                        calendar.timegm(published),
                        timezone.utc
                    )

                    if datetime.now(timezone.utc) - published_at > timedelta(hours=24):
                        continue

                key = hashlib.sha256(
                    normalize(title).encode("utf-8")
                ).hexdigest()

                if key not in found:
                    source = entry.get("source", {})
                    source_name = (
                        source.get("title", "")
                        if hasattr(source, "get")
                        else ""
                    )

                    if not source_name:
                        source_name = urlparse(feed_url).netloc

                    found[key] = {
                        "title": title,
                        "description": clean(entry.get("summary", "")),
                        "link": link,
                        "source": clean(source_name),
                        "image": get_image(entry),
                    }

        except Exception:
            logging.exception("RSS feed failed: %s", feed_url)

    return list(found.values())


# ================ AI ================

def make_prompt(items):
    data = [
        {
            "id": index,
            "title": item["title"],
            "description": item["description"],
            "source": item["source"],
        }
        for index, item in enumerate(items)
    ]

    return f"""
تو دبیر یک خبرگزاری فارسی هستی.

خبرهای زیر را بررسی کن.

قوانین:
- خبرهای مهم و معتبر را انتخاب کن.
- تبلیغات، شایعات و خبرهای کم اهمیت را حذف کن.
- عنوان را فارسی، کوتاه و طبیعی بنویس.
- خلاصه فقط یک جمله باشد.
- اطلاعات جدید و ساختگی اضافه نکن.
- اگر اطلاعات کافی نیست، خبر را حذف کن.
- خبر تکراری را فقط یک بار نگه دار.
- اهمیت را از ۱ تا ۵ تعیین کن.
- فقط خبرهای اهمیت ۳ به بالا را نگه دار.

دسته‌بندی فقط یکی از این موارد باشد:
سیاست، اقتصاد، فناوری، علم، ورزش،
حوادث، محیط زیست، سلامت، سایر

فقط JSON معتبر برگردان.

ساختار:
{{
  "items": [
    {{
      "id": 0,
      "keep": true,
      "category": "فناوری",
      "importance": 4,
      "title": "عنوان فارسی",
      "summary": "خلاصه یک جمله‌ای فارسی"
    }}
  ]
}}

خبرها:
{json.dumps(data, ensure_ascii=False)}
"""



def call_ai(provider, prompt):
    if provider == "cloudflare":
        if not CF_TOKEN or not CF_ACCOUNT:
            raise RuntimeError("Cloudflare credentials missing")

        url = CF_URL
        headers = {
            "Authorization": f"Bearer {CF_TOKEN}",
            "Content-Type": "application/json",
        }
        model = CF_MODEL

    elif provider == "groq":
        if not GROQ_KEY:
            raise RuntimeError("Groq API key missing")

        url = GROQ_URL
        headers = {
            "Authorization": f"Bearer {GROQ_KEY}",
            "Content-Type": "application/json",
        }
        model = GROQ_MODEL

    else:
        raise ValueError("Unknown provider")

    response = requests.post(
        url,
        headers=headers,
        json={
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": "تو دبیر حرفه‌ای اخبار جهان هستی."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            "temperature": 0.2,
            "max_tokens": 1800,
        },
        timeout=90
    )

    if not response.ok:
        raise RuntimeError(
            f"{provider} error {response.status_code}: "
            f"{response.text[:500]}"
        )

    result = response.json()
    choices = result.get("choices") or []

    if not choices:
        raise RuntimeError("AI returned no choices")

    message = choices[0].get("message") or {}
    content = message.get("content")

    if isinstance(content, list):
        content = "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict)
        )

    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(
            f"AI returned empty content. "
            f"Finish reason: {choices[0].get('finish_reason')}"
        )

    content = content.strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)

    return json.loads(content)


def summarize(items, state):
    prompt = make_prompt(items)

    providers = ["cloudflare", "groq"]

    for provider in providers:
        try:
            result = call_ai(provider, prompt)

            state["usage"]["requests"] += 1
            state["usage"]["provider"] = provider
            save_state(state)

            logging.info("AI provider used: %s", provider)

            return result

        except Exception:
            logging.exception("%s failed", provider)

    return None


# ================ TELEGRAM ================

def send_text(message):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"

    response = requests.post(
        url,
        data={
            "chat_id": CHANNEL,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=30
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram sendMessage failed")


def send_photo(image_url, caption):
    if not image_url:
        send_text(caption)
        return

    url = f"https://api.telegram.org/bot{TOKEN}/sendPhoto"

    try:
        response = requests.post(
            url,
            data={
                "chat_id": CHANNEL,
                "photo": image_url,
                "caption": caption,
                "parse_mode": "HTML",
            },
            timeout=40
        )

        response.raise_for_status()

        if not response.json().get("ok"):
            raise RuntimeError("Telegram sendPhoto failed")

    except Exception:
        logging.exception("Photo failed; sending text instead")
        send_text(caption)


# ================ MAIN ================

def main():
    state = load_state()

    seen_links = set(state["links"])
    seen_titles = list(state["titles"])

    candidates = fetch_news(seen_links)

    if not candidates:
        logging.info("No new news")
        return

    # حذف خبرهایی که عنوانشان شبیه تاریخچه است
    filtered = []

    for item in candidates:
        if not is_duplicate(item["title"], seen_titles):
            filtered.append(item)

    candidates = filtered[:MAX_NEWS_PER_RUN]

    if not candidates:
        logging.info("Only duplicate news found")
        return

    logging.info("Candidates: %s", len(candidates))

    result = summarize(candidates, state)

    if result is None:
        logging.error("Both AI providers failed")
        return

    results = result.get("items", [])

    published_titles = []

    for item in candidates:
        if item["link"]:
            seen_links.add(item["link"])

    for news in results:
        try:
            index = safe_int(news.get("id"), -1)

            if index < 0 or index >= len(candidates):
                continue

            original = candidates[index]

            if not news.get("keep", False):
                continue

            title = clean(news.get("title", ""))
            summary = clean(news.get("summary", ""))
            category = clean(news.get("category", "سایر"))
            importance = safe_int(news.get("importance"), 0)

            if not title or not summary:
                continue

            if importance < MIN_IMPORTANCE:
                continue

            if category not in CATEGORIES:
                category = "سایر"

            if is_duplicate(title, seen_titles + published_titles):
                continue

            source = clean(original["source"])
            emoji = CATEGORIES[category]

            breaking = (
                "🚨 <b>خبر فوری</b>\n\n"
                if importance == 5 else ""
            )

            caption = (
                f"{breaking}"
                f"🌍 <b>اخبار جهان</b>\n\n"
                f"{emoji} <b>{html.escape(category)}</b>\n\n"
                f"📰 <b>{html.escape(title)}</b>\n\n"
                f"📝 {html.escape(summary)}\n\n"
                f"📌 منبع: {html.escape(source)}"
            )

            if len(caption) > 1000:
                caption = caption[:990]

            send_photo(original.get("image"), caption)

            published_titles.append(title)

            logging.info("Published: %s", title)

            time.sleep(2)

        except Exception:
            logging.exception("News item failed")

    state["links"] = list(seen_links)
    state["titles"] = seen_titles + published_titles

    save_state(state)

    logging.info("Published total: %s", len(published_titles))
    logging.info(
        "AI requests today: %s",
        state["usage"]["requests"]
    )


if __name__ == "__main__":
    main()
