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
from zoneinfo import ZoneInfo

# ================= CONFIG =================

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]

CF_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "")
CF_ACCOUNT = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
GROQ_KEY = os.getenv("GROQ_API_KEY", "")

# Model IDs checked against the providers' published catalogs.
CF_MODEL = "@cf/qwen/qwen3.8-27b"
GROQ_MODEL = "openai/gpt-oss-120b"

CF_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{CF_ACCOUNT}/ai/v1/chat/completions"
)
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

STATE_FILE = "seen.json"
STORIES_FILE = "stories.json"
MAX_NEWS_PER_RUN = 5
MAX_HISTORY = 3000
MIN_IMPORTANCE = 3
TEHRAN = ZoneInfo("Asia/Tehran")

RSS_FEEDS = [
    "https://news.google.com/rss?hl=fa&gl=IR&ceid=IR:fa",
    "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en",
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://rss.dw.com/rdf/rss-en-world",
]

CATEGORIES = {
    "جنگ و امنیت": "🛡",
    "سیاست": "🏛",
    "دیپلماسی": "🤝",
    "اقتصاد": "💰",
    "فناوری": "💻",
    "علم": "🔬",
    "ورزش": "⚽",
    "حوادث": "🚨",
    "محیط زیست": "🌱",
    "سلامت": "🏥",
    "سایر": "🌍",
}

REACTIONS = {
    "جنگ و امنیت": "😮",
    "سیاست": "🤔",
    "دیپلماسی": "🤝",
    "اقتصاد": "📈",
    "فناوری": "🤩",
    "علم": "💡",
    "ورزش": "🔥",
    "حوادث": "😮",
    "محیط زیست": "🌱",
    "سلامت": "❤️",
    "سایر": "👍",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
# ================= REMOTE CONFIG =================

NEWS_CONFIG_URL = os.getenv("NEWS_CONFIG_URL", "")
NEWS_CONFIG_SECRET = os.getenv("NEWS_CONFIG_SECRET", "")

def get_remote_config():
    fallback = {
        "paused": False,
        "channels": [CHANNEL]
    }

    if not NEWS_CONFIG_URL or not NEWS_CONFIG_SECRET:
        logging.warning("Remote config credentials missing")
        return fallback

    try:
        response = requests.get(
            NEWS_CONFIG_URL,
            headers={
                "Authorization": f"Bearer {NEWS_CONFIG_SECRET}"
            },
            timeout=20
        )
        response.raise_for_status()
        data = response.json()

        if not isinstance(data, dict):
            raise ValueError("Invalid config format")

        channels = data.get("channels", [])
        if not isinstance(channels, list):
            raise ValueError("Invalid channels list")

        channels = list(dict.fromkeys(
            str(channel).strip()
            for channel in channels
            if isinstance(channel, str) and channel.strip()
        ))

        return {
            "paused": bool(data.get("paused", False)),
            "channels": channels
        }

    except Exception:
        logging.exception("Could not load remote config")
        return fallback
# ================= TEXT HELPERS =================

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
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def is_duplicate(title, old_titles, threshold=0.86):
    return any(similarity(title, old) >= threshold for old in old_titles)


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_json_object(content):
    """Safely parse and repair malformed AI JSON responses."""

    if isinstance(content, list):
        content = "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict)
        )

    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("AI returned empty content")

    text = content.strip()
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```\s*$", "", text)

    start = text.find("{")

    if start < 0:
        raise RuntimeError("AI response contains no JSON object")

    candidate = text[start:]

    try:
        parsed = json.loads(candidate)

    except json.JSONDecodeError:
        from json_repair import loads as repair_json_loads

        try:
            parsed = repair_json_loads(candidate)
            logging.warning("AI JSON was malformed and repaired")
        except Exception as exc:
            raise RuntimeError("AI JSON repair failed") from exc

    if not isinstance(parsed, dict):
        raise RuntimeError("AI response JSON is not an object")

    if not isinstance(parsed.get("items"), list):
        raise RuntimeError("AI JSON does not contain a valid items list")

    return parsed


# ================= STATE =================

def load_state():
    today = datetime.now(TEHRAN).date().isoformat()
    default = {
        "links": [],
        "titles": [],
        "usage": {"date": today, "requests": 0, "provider": ""},
        "daily": {"date": today, "published": 0, "categories": {}},
        "last_report_date": "",
    }

    if not os.path.exists(STATE_FILE):
        return default

    with open(STATE_FILE, "r", encoding="utf-8") as file:
        data = json.load(file)

    # Keep compatibility with the earliest format: a plain list of links.
    if isinstance(data, list):
        data = {"links": data, "titles": [], "usage": {}}
    if not isinstance(data, dict):
        raise RuntimeError("seen.json has an unsupported structure")

    data.setdefault("links", [])
    data.setdefault("titles", [])
    data.setdefault("usage", {})
    data.setdefault("daily", {})
    data.setdefault("last_report_date", "")

    if not isinstance(data["links"], list):
        data["links"] = []
    if not isinstance(data["titles"], list):
        data["titles"] = []
    if not isinstance(data["usage"], dict):
        data["usage"] = {}
    if not isinstance(data["daily"], dict):
        data["daily"] = {}

    if data["usage"].get("date") != today:
        data["usage"] = {"date": today, "requests": 0, "provider": ""}
    if data["daily"].get("date") != today:
        data["daily"] = {"date": today, "published": 0, "categories": {}}
    data["daily"].setdefault("published", 0)
    data["daily"].setdefault("categories", {})
    return data


def save_state(state):
    state["links"] = state["links"][-MAX_HISTORY:]
    state["titles"] = state["titles"][-MAX_HISTORY:]
    temp = STATE_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False)
    os.replace(temp, STATE_FILE)


def load_stories():
    if not os.path.exists(STORIES_FILE):
        return {}
    try:
        with open(STORIES_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except Exception:
        logging.exception("Could not read stories.json; starting with empty story index")
        return {}


def save_stories(stories):
    # Keep the story index bounded to avoid unbounded repository growth.
    ordered = sorted(
        stories.items(),
        key=lambda pair: pair[1].get("updated_at", ""),
        reverse=True
    )[:250]
    temp = STORIES_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as file:
        json.dump(dict(ordered), file, ensure_ascii=False)
    os.replace(temp, STORIES_FILE)


def recent_stories(stories, hours=96):
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    result = []
    for story_id, story in stories.items():
        try:
            updated = datetime.fromisoformat(story.get("updated_at", ""))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if updated >= cutoff and story.get("message_id"):
                result.append({
                    "story_id": story_id,
                    "title": story.get("title", ""),
                    "category": story.get("category", ""),
                })
        except (ValueError, TypeError):
            continue
    return result[:35]


# ================= RSS =================

def get_media(entry):
    """Return a direct image/video URL only when the feed exposes one."""
    for item in entry.get("media_content", []) or []:
        url = item.get("url")
        media_type = (item.get("type") or "").lower()
        medium = (item.get("medium") or "").lower()
        if url and (medium == "video" or media_type.startswith("video/")):
            return {"type": "video", "url": url}
        if url and (medium == "image" or media_type.startswith("image/")):
            return {"type": "photo", "url": url}

    for item in entry.get("media_thumbnail", []) or []:
        if item.get("url"):
            return {"type": "photo", "url": item["url"]}

    for item in entry.get("enclosures", []) or []:
        url = item.get("href") or item.get("url")
        mime = (item.get("type") or "").lower()
        if url and mime.startswith("video/"):
            return {"type": "video", "url": url}
        if url and mime.startswith("image/"):
            return {"type": "photo", "url": url}

    summary = entry.get("summary", "")
    match = re.search(
        r'<img[^>]+src=["\']([^"\']+)["\']',
        summary,
        re.IGNORECASE
    )
    if match:
        return {"type": "photo", "url": match.group(1)}
    return None


def fetch_news(seen_links):
    found = {}
    for feed_url in RSS_FEEDS:
        try:
            response = requests.get(
                feed_url,
                headers={"User-Agent": "WorldNewsBot/2.0"},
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
                        calendar.timegm(published), timezone.utc
                    )
                    if datetime.now(timezone.utc) - published_at > timedelta(hours=36):
                        continue

                key = hashlib.sha256(
                    normalize(title).encode("utf-8")
                ).hexdigest()
                if key in found:
                    continue

                source_obj = entry.get("source", {})
                source_name = (
                    source_obj.get("title", "")
                    if hasattr(source_obj, "get") else ""
                )
                if not source_name:
                    source_name = urlparse(feed_url).netloc.replace("www.", "")

                found[key] = {
                    "title": title[:350],
                    "description": clean(entry.get("summary", ""))[:900],
                    "link": link,
                    "source": clean(source_name)[:100],
                    "media": get_media(entry),
                }
        except Exception:
            logging.exception("RSS feed failed: %s", feed_url)

    return list(found.values())


# ================= AI =================

def make_prompt(items, story_list):
    compact_items = [
        {
            "id": index,
            "title": item["title"][:300],
            "description": item["description"][:650],
            "source": item["source"],
        }
        for index, item in enumerate(items)
    ]

    schema = {
        "items": [{
            "id": 0,
            "keep": True,
            "category": "جنگ و امنیت",
            "importance": 5,
            "breaking": True,
            "title": "تیتر فارسی دقیق و جذاب",
            "summary": "خلاصه روشن و محاوره‌ای",
            "details": "توضیح تکمیلی فقط برای خبرهای بسیار مهم؛ در غیر این صورت رشته خالی",
            "related_story_id": None
        }]
    }

    return f"""
تو دبیر تحریریه یک رسانه خبری فارسی‌زبان هستی. خبرها را دقیق، بی‌طرف و جذاب تنظیم کن.

قواعد:
- خبرهای مهم جهان را از سیاست، دیپلماسی، اقتصاد، فناوری، سلامت، محیط زیست، ورزش، حوادث و جنگ و امنیت پوشش بده.
- در موضوع جنگ، گزارش همه‌جانبه سیاسی، دیپلماتیک، انسانی و اقتصادی ارائه کن؛ جزئیات عملیاتی حساس، موقعیت دقیق نیروها، روش حمله یا اطلاعاتی که می‌تواند برای اجرای خشونت استفاده شود را بازگو نکن.
- ادعاهای طرف‌های درگیر را به‌عنوان ادعا معرفی کن؛ آن‌ها را واقعیت قطعی جلوه نده.
- خبر تأییدنشده را قطعی ننویس. اگر منبع یا جزئیات کافی نیست، خبر را حذف کن.
- تیتر فارسی قوی، دقیق، طبیعی و غیراغراق‌آمیز باشد؛ تیتر گمراه‌کننده یا کلیک‌بیتی ممنوع.
- لحن خلاصه محاوره‌ایِ حرفه‌ای و روان باشد؛ نه عامیانه افراطی.
- خلاصه معمولاً ۲ تا ۴ جمله باشد. برای خبر اهمیت ۵، توضیح تکمیلی ۳ تا ۵ جمله‌ای در details بنویس.
- خبرهای تبلیغاتی، تکراری و کم‌اهمیت را حذف کن.
- importance عددی بین 1 تا 5 باشد؛ فقط خبرهای 3 تا 5 را نگه دار.
- breaking فقط برای رویداد واقعاً فوری و مهم true باشد.
- category فقط یکی از این‌ها باشد:
  جنگ و امنیت، سیاست، دیپلماسی، اقتصاد، فناوری، علم، ورزش، حوادث، محیط زیست، سلامت، سایر
- اگر خبر جدید ادامه مستقیم یکی از پرونده‌های قبلی است، related_story_id را دقیقاً از فهرست زیر انتخاب کن.
- فقط شباهت موضوعی کافی نیست؛ باید همان رویداد یا ادامه روشن همان ماجرا باشد.
- اگر هیچ ارتباط روشنی ندارد related_story_id را null قرار بده.
- منبع را در متن خلاصه نیاور؛ کد خودش نام منبع را اضافه می‌کند.
- هیچ URL یا لینکی در عنوان، خلاصه یا جزئیات قرار نده.
- فقط یک JSON معتبر و کامل برگردان؛ متن اضافه و Markdown ننویس.

ساختار دقیق خروجی:
{json.dumps(schema, ensure_ascii=False)}

پرونده‌های خبری باز:
{json.dumps(story_list, ensure_ascii=False)}

خبرهای جدید:
{json.dumps(compact_items, ensure_ascii=False)}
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
                {"role": "system", "content": "خروجی باید فقط JSON معتبر باشد."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            "max_tokens": 3200,
        },
        timeout=100
    )

    if not response.ok:
        raise RuntimeError(
            f"{provider} error {response.status_code}: {response.text[:400]}"
        )

    payload = response.json()
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError(f"{provider} returned no choices")

    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content")
    parsed = safe_json_object(content)

    # Valid JSON is accepted even if a provider reports a length finish reason.
    # Incomplete JSON is rejected by safe_json_object and triggers fallback.
    return parsed


def summarize(items, stories, state):
    story_list = recent_stories(stories)
    prompt = make_prompt(items, story_list)

    for provider in ("cloudflare", "groq"):
        try:
            result = call_ai(provider, prompt)
            state["usage"]["requests"] = safe_int(
                state["usage"].get("requests"), 0
            ) + 1
            state["usage"]["provider"] = provider
            logging.info("AI provider used: %s", provider)
            return result
        except Exception:
            logging.exception("%s failed", provider)

    logging.error("Both AI providers failed")
    return None


# ================= TELEGRAM =================

def telegram_call(method, data, timeout=40):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    response = requests.post(url, data=data, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {payload}")
    return payload["result"]


def format_caption(news, original):
    category = clean(news.get("category", "سایر"))
    if category not in CATEGORIES:
        category = "سایر"

    importance = safe_int(news.get("importance"), 3)
    title = clean(news.get("title", ""))
    summary = clean(news.get("summary", ""))
    details = clean(news.get("details", ""))

    parts = []
    if news.get("breaking") is True:
        parts.append("🚨 <b>خبر فوری</b>")
    elif importance >= 5:
        parts.append("⭐ <b>خبر مهم</b>")

    parts.append(
        f"{CATEGORIES[category]} <b>{html.escape(category)}</b>"
    )
    parts.append(f"📰 <b>{html.escape(title)}</b>")
    parts.append(html.escape(summary))

    if importance >= 5 and details:
        parts.append("📌 <b>جزئیات بیشتر</b>")
        parts.append(html.escape(details))

    parts.append(f"منبع: <b>{html.escape(clean(original.get('source', '')))}</b>")
    return "\n\n".join(parts)


def publish_news(news, original, reply_to=None):
    config = get_remote_config()

    if config.get("paused"):
        logging.info("Publishing is paused")
        return None

    channels = config.get("channels") or [CHANNEL]
    channels = list(dict.fromkeys(channels))

    caption = format_caption(news, original)
    media = original.get("media") or {}

    if len(caption) > 950:
        media = {}

    if media.get("type") == "video":
        method = "sendVideo"
        media_field = "video"
    elif media.get("type") == "photo":
        method = "sendPhoto"
        media_field = "photo"
    else:
        method = "sendMessage"
        media_field = None

    first_message_id = None
    primary_message_id = None

    for channel in channels:
        data = {
            "chat_id": channel,
            "parse_mode": "HTML"
        }

        # Reply only in the original primary channel.
        if reply_to and channel == CHANNEL:
            data["reply_parameters"] = json.dumps(
                {"message_id": int(reply_to)}
            )

        if media_field:
            data[media_field] = media["url"]
            data["caption"] = caption
        else:
            data["text"] = caption
            data["disable_web_page_preview"] = "true"

        try:
            result = telegram_call(method, data)

        except Exception:
            if not media_field:
                logging.exception(
                    "News send failed for %s", channel
                )
                continue

            logging.exception(
                "Media send failed for %s; retrying as text",
                channel
            )

            text_data = {
                "chat_id": channel,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true"
            }

            if reply_to and channel == CHANNEL:
                text_data["reply_parameters"] = json.dumps(
                    {"message_id": int(reply_to)}
                )

            try:
                result = telegram_call(
                    "sendMessage", text_data
                )
            except Exception:
                logging.exception(
                    "Text fallback failed for %s", channel
                )
                continue

        message_id = result.get("message_id")

        if message_id:
            if first_message_id is None:
                first_message_id = message_id

            if channel == CHANNEL:
                primary_message_id = message_id

    return primary_message_id or first_message_id


def set_reaction(message_id, category, importance):
    emoji = REACTIONS.get(category, "👍")
    if importance >= 5 and category not in ("جنگ و امنیت", "حوادث"):
        emoji = "🔥"
    try:
        telegram_call(
            "setMessageReaction",
            {
                "chat_id": CHANNEL,
                "message_id": message_id,
                "reaction": json.dumps(
                    [{"type": "emoji", "emoji": emoji}],
                    ensure_ascii=False
                ),
                "is_big": "false",
            },
            timeout=20
        )
    except Exception:
        # Reaction permission/support should never block news publication.
        logging.exception("Could not set reaction on message %s", message_id)


# ================= DAILY REPORT =================

def maybe_send_daily_report(state):
    now = datetime.now(TEHRAN)
    today = now.date().isoformat()

    if now.hour < 21 or state.get("last_report_date") == today:
        return

    daily = state.get("daily", {})
    categories = daily.get("categories", {})
    lines = [
        "📊 <b>گزارش روزانه کانال</b>",
        "",
        f"🗞 تعداد خبرهای منتشرشده: <b>{safe_int(daily.get('published'))}</b>",
    ]

    if categories:
        lines.append("")
        lines.append("<b>دسته‌بندی خبرها:</b>")
        for category, count in sorted(
            categories.items(), key=lambda pair: pair[1], reverse=True
        ):
            lines.append(
                f"{CATEGORIES.get(category, '🌍')} "
                f"{html.escape(category)}: {safe_int(count)}"
            )
    else:
        lines.extend(["", "امروز خبری منتشر نشده است."])

    telegram_call(
        "sendMessage",
        {
            "chat_id": os.getenv("TELEGRAM_ADMIN_ID"), 
            "text": "\n".join(lines),
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
    )
    state["last_report_date"] = today
    save_state(state)
    logging.info("Daily report published")


# ================= MAIN =================

def main():
    state = load_state()
    stories = load_stories()

    seen_links = set(state["links"])
    seen_titles = list(state["titles"])

    candidates = fetch_news(seen_links)
    logging.info("RSS candidates: %s", len(candidates))

    filtered = []
    for item in candidates:
        if not is_duplicate(item["title"], seen_titles):
            filtered.append(item)

    candidates = filtered[:MAX_NEWS_PER_RUN]
    if candidates:
        logging.info("Candidates for AI: %s", len(candidates))
        result = summarize(candidates, stories, state)

        if result is None:
            # Do not mark anything as seen if both AI services failed.
            save_state(state)
            return

        ai_items = result.get("items", [])
        if not isinstance(ai_items, list):
            raise RuntimeError("AI JSON did not contain an items list")

        processed_links = set()
        published_titles = []

        for news in ai_items:
            if not isinstance(news, dict):
                continue

            index = safe_int(news.get("id"), -1)
            if index < 0 or index >= len(candidates):
                continue

            original = candidates[index]
            if not news.get("keep", False):
                processed_links.add(original["link"])
                continue

            title = clean(news.get("title", ""))[:220]
            summary = clean(news.get("summary", ""))[:1200]
            category = clean(news.get("category", "سایر"))
            importance = safe_int(news.get("importance"), 0)

            if (
                not title or not summary
                or importance < MIN_IMPORTANCE
            ):
                processed_links.add(original["link"])
                continue

            if category not in CATEGORIES:
                category = "سایر"

            if is_duplicate(title, seen_titles + published_titles):
                processed_links.add(original["link"])
                continue

            related_id = news.get("related_story_id")
            if related_id is not None:
                related_id = str(related_id)
            if related_id not in stories:
                related_id = None

            reply_to = (
                stories[related_id].get("message_id")
                if related_id else None
            )

            try:
                message_id = publish_news(
                    news, original, reply_to=reply_to
                )

                # A new story starts with its first successfully published message.
                if not related_id:
                    related_id = hashlib.sha1(
                        (original["link"] + title).encode("utf-8")
                    ).hexdigest()[:16]
                    stories[related_id] = {
                        "title": title,
                        "category": category,
                        "message_id": message_id,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                else:
                    stories[related_id]["updated_at"] = (
                        datetime.now(timezone.utc).isoformat()
                    )

                set_reaction(message_id, category, importance)

                processed_links.add(original["link"])
                published_titles.append(title)
                state["daily"]["published"] = safe_int(
                    state["daily"].get("published"), 0
                ) + 1
                state["daily"]["categories"][category] = safe_int(
                    state["daily"]["categories"].get(category), 0
                ) + 1

                logging.info(
                    "Published message_id=%s reply_to=%s title=%s",
                    message_id, reply_to, title
                )
                time.sleep(2)

            except Exception:
                logging.exception("Could not publish item: %s", title)
                # Failed posts are intentionally not marked as seen.

        # Mark AI-reviewed rejects and successful posts as processed.
        state["links"] = list(set(state["links"]) | processed_links)
        state["titles"] = (seen_titles + published_titles)[-MAX_HISTORY:]

    save_state(state)
    save_stories(stories)
    maybe_send_daily_report(state)
    save_state(state)

    logging.info("AI requests today: %s", state["usage"].get("requests", 0))
    logging.info("Run completed")


if __name__ == "__main__":
    main()
