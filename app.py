
import os
import re
import json
import html
import calendar
import requests
import feedparser
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher

# ---------------- CONFIG ----------------

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]

CF_TOKEN = os.environ["CLOUDFLARE_API_TOKEN"]
CF_ACCOUNT = os.environ["CLOUDFLARE_ACCOUNT_ID"]

RSS_URL = "https://news.google.com/rss?hl=fa&gl=IR&ceid=IR:fa"

MODEL = "@cf/qwen/qwen3.8-27b"

AI_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/"
    f"{CF_ACCOUNT}/ai/v1/chat/completions"
)

STATE_FILE = "seen.json"

DAILY_NEURON_LIMIT = 8000
MAX_NEWS_PER_RUN = 8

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

# ---------------- TEXT ----------------

def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def normalize(text):
    text = clean(text).lower()
    text = text.replace("ي", "ی").replace("ك", "ک")
    text = re.sub(r"[^\w\s]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def is_duplicate(title, old_titles):
    current = normalize(title)

    if not current:
        return False

    for old in old_titles:
        previous = normalize(old)

        if not previous:
            continue

        similarity = SequenceMatcher(
            None, current, previous
        ).ratio()

        if similarity >= 0.84:
            return True

    return False


# ---------------- HISTORY ----------------

def load_state():
    today = datetime.now(timezone.utc).date().isoformat()

    if not os.path.exists(STATE_FILE):
        return {
            "links": [],
            "titles": [],
            "usage": {
                "date": today,
                "neurons": 0,
                "blocked": False
            }
        }

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        # سازگاری با تاریخچه نسخه قدیمی
        if isinstance(data, list):
            data = {
                "links": data,
                "titles": [],
                "usage": {}
            }

        data.setdefault("links", [])
        data.setdefault("titles", [])
        data.setdefault("usage", {})

        if data["usage"].get("date") != today:
            data["usage"] = {
                "date": today,
                "neurons": 0,
                "blocked": False
            }

        return data

    except Exception as error:
        print("History loading error:", error)

        return {
            "links": [],
            "titles": [],
            "usage": {
                "date": today,
                "neurons": 0,
                "blocked": False
            }
        }


def save_state(state):
    state["links"] = state["links"][-2000:]
    state["titles"] = state["titles"][-1000:]

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------------- TELEGRAM ----------------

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

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram send failed")


# ---------------- AI ----------------

def summarize_with_ai(items, state):

    usage = state["usage"]

    if usage.get("blocked"):
        print("AI paused because usage data is unavailable.")
        return None

    if usage["neurons"] >= DAILY_NEURON_LIMIT:
        print("Daily AI limit reached.")
        return None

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
تو دبیر حرفه‌ای یک رسانه خبری فارسی هستی.

خبرهای زیر را بررسی کن.

قوانین:
- فقط خبرهای مهم و قابل انتشار را انتخاب کن.
- تبلیغات، شایعات و خبرهای کم‌اهمیت را حذف کن.
- خبرهای تکراری را فقط یک بار نگه دار.
- از اطلاعات داده‌شده فراتر نرو و چیزی اختراع نکن.
- عنوان را کوتاه و طبیعی به فارسی بنویس.
- خلاصه فقط یک جمله کوتاه و روان باشد.
- از ترجمه کلمه‌به‌کلمه خودداری کن.
- اگر خبر مهم جهانی نیست، حذفش کن.
- اهمیت را از ۱ تا ۵ تعیین کن.
- فقط خبرهای اهمیت ۳ یا بیشتر را نگه دار.

دسته‌بندی فقط یکی از این موارد باشد:
سیاست، اقتصاد، فناوری، علم، ورزش،
حوادث، محیط زیست، سلامت، سایر

فقط JSON معتبر برگردان و متن اضافه ننویس.

ساختار:
{{
  "items": [
    {{
      "id": 0,
      "keep": true,
      "category": "فناوری",
      "importance": 4,
      "title": "عنوان کوتاه فارسی",
      "summary": "خلاصه یک جمله‌ای فارسی"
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
                    "content": "تو دبیر حرفه‌ای اخبار جهان هستی."
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            "temperature": 0.2,
            "max_tokens": 2200
        },
        timeout=90
    )

    if not response.ok:
        print("Cloudflare API error:", response.status_code)
        print(response.text[:1000])
        response.raise_for_status()

    result = response.json()

    token_usage = result.get("usage")

    if not token_usage:
        # بدون آمار مصرف، درخواست‌های بعدی متوقف می‌شوند
        usage["blocked"] = True
        save_state(state)
        print("AI usage information was not returned.")
        return None

    input_tokens = token_usage.get("prompt_tokens")
    output_tokens = token_usage.get("completion_tokens")

    if input_tokens is None or output_tokens is None:
        usage["blocked"] = True
        save_state(state)
        print("AI token usage data is incomplete.")
        return None

    # تخمین Neurons بر اساس تعرفه مدل
    neurons = (
        int(input_tokens) * 40909 / 1_000_000
        + int(output_tokens) * 290909 / 1_000_000
    )

    usage["neurons"] += neurons
    save_state(state)

    print(
        f"Estimated daily usage: "
        f"{usage['neurons']:.1f} / {DAILY_NEURON_LIMIT} Neurons"
    )

    content = result["choices"][0]["message"]["content"].strip()

    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)

    
    try:
        parsed = json.loads(content)

    except json.JSONDecodeError:
        # تلاش برای پیدا کردن JSON داخل پاسخ
        start = content.find("{")
        end = content.rfind("}")

        if start >= 0 and end > start:
            try:
                parsed = json.loads(content[start:end + 1])
            except json.JSONDecodeError:
                print("AI returned invalid JSON:")
                print(content[:1500])
                return None
        else:
            print("AI did not return JSON:")
            print(content[:1500])
            return None

    if not isinstance(parsed, dict):
        print("AI response is not a JSON object.")
        return None

    if not isinstance(parsed.get("items"), list):
        print("AI response has no valid items list.")
        return None

    return parsed


# ---------------- MAIN ----------------

def main():

    state = load_state()

    seen_links = set(state["links"])
    seen_titles = state["titles"]

    feed = feedparser.parse(RSS_URL)

    if feed.bozo and not feed.entries:
        print("RSS feed could not be loaded.")
        return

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

    candidates = candidates[:MAX_NEWS_PER_RUN]

    if not candidates:
        print("No new news.")
        return

    print(f"Found {len(candidates)} new news items.")

    ai_result = summarize_with_ai(candidates, state)

    if ai_result is None:
        print("AI did not process this batch.")
        return

    results = ai_result.get("items", [])

    # لینک تمام خبرهای بررسی‌شده ثبت می‌شود
    for item in candidates:
        link = item.get("link", "")

        if link:
            seen_links.add(link)

    published_count = 0

    batch_titles = []

    for result in results:

        try:
            index = int(result.get("id", -1))

            if index < 0 or index >= len(candidates):
                continue

            item = candidates[index]

            if not result.get("keep", False):
                continue

            title = clean(result.get("title", ""))
            summary = clean(result.get("summary", ""))
            category = clean(result.get("category", "سایر"))

            importance = int(result.get("importance", 0))

            if not title or not summary or importance < 3:
                continue

            if category not in CATEGORIES:
                category = "سایر"

            if is_duplicate(title, seen_titles + batch_titles):
                continue

            source_data = item.get("source", {})

            source = (
                source_data.get("title", "Google News")
                if hasattr(source_data, "get")
                else "Google News"
            )

            emoji = CATEGORIES[category]

            breaking = (
                "🚨 <b>خبر فوری</b>\n\n"
                if importance == 5 else ""
            )

            message = (
                f"{breaking}"
                f"🌍 <b>اخبار جهان</b>\n\n"
                f"{emoji} <b>{html.escape(category)}</b>\n\n"
                f"📰 <b>{html.escape(title)}</b>\n\n"
                f"📝 {html.escape(summary)}\n\n"
                f"📌 منبع: {html.escape(clean(source))}"
            )

            send_message(message)

            batch_titles.append(title)
            published_count += 1

        except Exception as error:
            print("News processing error:", error)

    state["links"] = list(seen_links)
    state["titles"] = seen_titles + batch_titles

    save_state(state)

    print(f"Published {published_count} news items.")
    print(
        f"Estimated daily usage: "
        f"{state['usage']['neurons']:.1f} Neurons"
    )


if __name__ == "__main__":
    main()
