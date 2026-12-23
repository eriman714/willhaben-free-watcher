
#!/usr/bin/env python3
"""willhaben-free-watcher: один запуск -> безперервна перевірка кожні 5 хв
та відправка нових безкоштовних оголошень з 01.12.2026 у Telegram."""
import html as htmllib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

STATE_FILE = os.environ.get("STATE_FILE", "state_v2.json")
BASE = "https://www.willhaben.at"
DEFAULT_URL = (
    BASE + "/iad/kaufen-und-verkaufen/marktplatz"
    "?keyword=zu%20verschenken&areaId=900&sort=1&rows=200"
)
VIENNA_TZ = ZoneInfo("Europe/Vienna")


def env(name, default):
    v = os.environ.get(name, "")
    return v.strip() if v.strip() else default


TOKEN = env("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = env("TELEGRAM_CHAT_ID", "")
WATCH_URLS = [u.strip() for u in env("WATCH_URLS", DEFAULT_URL).split(",") if u.strip()]
ERROR_ALERT_AFTER = int(env("ERROR_ALERT_AFTER", "3"))
LOOP_SECONDS = int(env("LOOP_SECONDS", "300"))
NOTIFY_EXISTING = env("NOTIFY_EXISTING_ON_FIRST_RUN", "0") == "1"
MIN_DATE_STR = env("MIN_DATE", "01.12.2026")
MIN_DATE = datetime.strptime(MIN_DATE_STR, "%d.%m.%Y").date()

FREE_KEYWORDS = [k.lower() for k in env(
    "FREE_KEYWORDS", "verschenken|gratis|kostenlos|abzugeben|zum mitnehmen"
).split("|")]
EXCLUDE_KEYWORDS = [k.lower() for k in env(
    "EXCLUDE_KEYWORDS", "suche|gesucht|tausch"
).split("|")]
PAGE_MARKERS = [m.lower() for m in env(
    "PAGE_MARKERS", "willhaben|__next_data__"
).split("|")]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
}


def log(*a):
    print(datetime.now(VIENNA_TZ).strftime("%H:%M:%S"), *a, flush=True)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)


def tg(text):
    if not TOKEN or not CHAT_ID:
        log("[TG не налаштовано]", text.replace("\n", " | "))
        return False

    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "false",
    }

    for _ in range(3):
        try:
            r = requests.post(url, data=payload, timeout=20)
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                retry_after = 5
                try:
                    retry_after = r.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    pass
                log(f"Telegram ліміт частоти (429), чекаю {retry_after} с...")
                time.sleep(retry_after + 1)
                continue
            log("Telegram помилка:", r.status_code, r.text[:200])
            return False
        except Exception as e:
            log("Telegram виняток:", e)
            time.sleep(2)
    return False


def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], list):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _attr(ad, name):
    for a in (ad.get("attributes") or {}).get("attribute", []) or []:
        if a.get("name") == name:
            vals = a.get("values") or []
            return vals[0] if vals else ""
    return ""


def parse_next_data(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    ads = _find_key(data, "advertSummary")
    if ads is None:
        return []
    out = []
    for ad in ads:
        seo = _attr(ad, "SEO_URL")
        ad_id = str(ad.get("id") or "")
        if not ad_id:
            continue
        url = f"{BASE}/iad/{seo}" if seo else f"{BASE}/iad/object?adId={ad_id}"
        out.append({
            "id": ad_id,
            "title": (ad.get("description") or "").strip(),
            "url": url,
            "price": _attr(ad, "PRICE"),
            "price_text": _attr(ad, "PRICE_FOR_DISPLAY"),
            "location": _attr(ad, "LOCATION"),
            "published": _attr(ad, "PUBLISHED_String"),
            "published_ts": _attr(ad, "PUBLISHED"),
        })
    return out


def parse_links(page):
    out, seen = [], set()
    for m in re.finditer(r'/iad/kaufen-und-verkaufen/d/([a-z0-9\-äöüß]+?)-(\d{6,})', page):
        slug, ad_id = m.group(1), m.group(2)
        if ad_id in seen:
            continue
        seen.add(ad_id)
        out.append({
            "id": ad_id,
            "title": slug.replace("-", " "),
            "url": f"{BASE}/iad/kaufen-und-verkaufen/d/{slug}-{ad_id}",
            "price": "",
            "price_text": "",
            "location": "",
            "published": "",
            "published_ts": "",
        })
    return out


def is_free(ad):
    title = ad["title"].lower()
    if any(k and k in title for k in EXCLUDE_KEYWORDS):
        return False
    if any(k and k in title for k in FREE_KEYWORDS):
        return True
    return ad["price"].strip() in ("0", "0.0", "0,00")


def is_on_or_after_min_date(ad):
    today_vienna = datetime.now(VIENNA_TZ).date()

    ts_raw = (ad.get("published_ts") or "").strip()
    if ts_raw.isdigit():
        ts_val = int(ts_raw)
        if ts_val > 10_000_000_000:
            ts_val //= 1000
        try:
            ad_dt = datetime.fromtimestamp(ts_val, tz=VIENNA_TZ).date()
            return ad_dt >= MIN_DATE
        except Exception:
            pass

    raw = (ad.get("published") or "").strip()
    if not raw:
        return True

    low = raw.lower()
    if "heute" in low:
        return today_vienna >= MIN_DATE
    if "gestern" in low:
        return (today_vienna - timedelta(days=1)) >= MIN_DATE

    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", raw)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day) >= MIN_DATE
        except ValueError:
            return False

    if re.fullmatch(r"\d{1,2}:\d{2}", raw):
        return today_vienna >= MIN_DATE

    return True


def fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
    except Exception as e:
        return None, f"запит не вдався: {e}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    page = r.text
    low = page.lower()
    if "just a moment" in low and "cloudflare" in low:
        return None, "Cloudflare-челендж"
    if not any(m in low for m in PAGE_MARKERS):
        return None, "немає маркерів сторінки"
    try:
        ads = parse_next_data(page)
    except Exception as e:
        log("JSON не розібрався:", e)
        ads = None
    if ads is None:
        ads = parse_links(page)
    return ads, None


def format_ad(ad):
    t = htmllib.escape(ad["title"] or "Без назви")
    lines = ["🆓 <b>Безкоштовна річ!</b>", f"📦 {t}"]
    if ad["price_text"]:
        lines.append(f"💶 {htmllib.escape(ad['price_text'])}")
    if ad["location"]:
        lines.append(f"📍 {htmllib.escape(ad['location'])}")
    if ad["published"]:
        lines.append(f"🕒 {htmllib.escape(ad['published'])}")
    lines.append(f'🔗 <a href="{htmllib.escape(ad["url"])}">Відкрити оголошення</a>')
    return "\n".join(lines)


def run_once(is_initial_cycle=False):
    st = load_state()
    first_run = not st or is_initial_cycle
    seen = set(st.get("seen", []))
    fails = st.get("fails", {})
    broken = st.get("broken", {})
    to_notify = []

    for url in WATCH_URLS:
        ads, err = fetch(url)
        if err:
            fails[url] = fails.get(url, 0) + 1
            log("ПОМИЛКА", url, err, f"(поспіль: {fails[url]})")
            if fails[url] >= ERROR_ALERT_AFTER and not broken.get(url):
                broken[url] = True
                tg(
                    f"⚠️ <b>Не можу перевірити сторінку</b>\n{htmllib.escape(url)}\n"
                    f"Причина: {htmllib.escape(err)}"
                )
            continue

        if broken.get(url):
            broken[url] = False
            tg(f"✅ <b>Автомат знову працює</b>\n{htmllib.escape(url)}")
        fails[url] = 0

        free = [a for a in ads if is_free(a) and is_on_or_after_min_date(a)]
        log(f"Всього: {len(ads)} | Від {MIN_DATE_STR}: {len(free)}")

        for a in free:
            if a["id"] not in seen:
                seen.add(a["id"])
                to_notify.append(a)

    if first_run and not NOTIFY_EXISTING:
        log(f"Старт: {len(to_notify)} поточних оголошень зафіксовано, чекаю нові...")
        to_notify = []
    else:
        log(f"Нових до відправки в Telegram: {len(to_notify)}")

    for ad in to_notify:
        tg(format_ad(ad))
        time.sleep(0.45)

    save_state({
        "seen": list(seen)[-3000:],
        "fails": fails,
        "broken": broken,
        "updated": datetime.now(timezone.utc).isoformat(),
    })


def main():
    if LOOP_SECONDS > 0:
        first_cycle = True
        while True:
            try:
                run_once(is_initial_cycle=first_cycle)
            except Exception as e:
                log("Збій прогону:", e)
            first_cycle = False
            log(f"Наступна перевірка через {LOOP_SECONDS} с...")
            time.sleep(LOOP_SECONDS)
    else:
        run_once(is_initial_cycle=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("Збій прогону:", e)
        sys.exit(1)
