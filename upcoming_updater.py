import json
import os
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

OUTPUT_JSON = os.environ.get("OUTPUT_UPCOMING_JSON", "data/bugun_oyunlar.json")
MAX_PER_DAY = int(os.environ.get("MAX_UPCOMING_PER_DAY", "400"))
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def frac_to_decimal(val):
    if not val or not isinstance(val, str):
        return None
    val = val.strip()
    if "/" in val:
        parts = val.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            if den > 0:
                return round(1.0 + (num / den), 2)
        except (TypeError, ValueError):
            return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None


def fetch_json_via_browser(page, url):
    res = page.evaluate(
        """async (targetUrl) => {
            try {
                const r = await fetch(targetUrl, {
                    headers: { "Accept": "application/json" }
                });
                const text = await r.text();
                return { status: r.status, text };
            } catch (e) {
                return { status: 0, text: String(e) };
            }
        }""",
        url,
    )
    status = res.get("status", 0)
    if status != 200:
        print(f"Fetch {url} -> HTTP {status}")
        return None
    try:
        return json.loads(res.get("text", "{}"))
    except Exception as exc:
        print(f"JSON parse error for {url}: {exc}")
        return None


def scrape_day_sofascore(page, target_dt, day_key, day_label, seen_ids):
    iso_date = target_dt.strftime("%Y-%m-%d")
    display_date = target_dt.strftime("%d.%m.%Y")

    events_url = f"https://api.sofascore.com/api/v1/sport/football/scheduled-events/{iso_date}"
    inverse_url = f"https://api.sofascore.com/api/v1/sport/football/scheduled-events/{iso_date}/inverse"
    odds_url = f"https://api.sofascore.com/api/v1/sport/football/odds/1/{iso_date}"

    ev_data = fetch_json_via_browser(page, events_url) or {}
    events = list(ev_data.get("events") or [])
    inv_data = fetch_json_via_browser(page, inverse_url) or {}
    if inv_data.get("events"):
        events.extend(inv_data["events"])

    odds_data = fetch_json_via_browser(page, odds_url) or {}
    odds_map = odds_data.get("odds") or {}
    print(f"{day_label} ({iso_date}): {len(events)} raw events, {len(odds_map)} events with Bet365 odds")

    day_matches = []
    for ev in events:
        if len(day_matches) >= MAX_PER_DAY:
            break
        ev_id = str(ev.get("id", ""))
        if not ev_id or ev_id in seen_ids:
            continue

        status_type = (ev.get("status") or {}).get("type", "")
        if status_type not in ("notstarted", ""):
            continue

        odds_entry = odds_map.get(ev_id)
        if not odds_entry:
            continue

        choices = {c.get("name"): c for c in (odds_entry.get("choices") or [])}
        c1, cx, c2 = choices.get("1"), choices.get("X"), choices.get("2")
        if not (c1 and cx and c2):
            continue

        open1 = frac_to_decimal(c1.get("initialFractionalValue") or c1.get("fractionalValue"))
        openX = frac_to_decimal(cx.get("initialFractionalValue") or cx.get("fractionalValue"))
        open2 = frac_to_decimal(c2.get("initialFractionalValue") or c2.get("fractionalValue"))
        if not (open1 and openX and open2):
            continue

        cur1 = frac_to_decimal(c1.get("fractionalValue")) or open1
        curX = frac_to_decimal(cx.get("fractionalValue")) or openX
        cur2 = frac_to_decimal(c2.get("fractionalValue")) or open2

        start_ts = ev.get("startTimestamp")
        kickoff = ""
        ev_baku_date = display_date
        if start_ts:
            dt_baku = datetime.fromtimestamp(start_ts, tz=BAKU_TZ)
            # Only include matches that actually fall on this Baku calendar day
            if dt_baku.strftime("%Y-%m-%d") != iso_date:
                continue
            kickoff = dt_baku.strftime("%H:%M")
            ev_baku_date = dt_baku.strftime("%d.%m.%Y")

        tourn = ev.get("tournament") or {}
        cat = (tourn.get("category") or {}).get("name", "")
        t_name = tourn.get("name", "Futbol")
        league = f"{cat}: {t_name}" if cat and cat != t_name else t_name

        home = (ev.get("homeTeam") or {}).get("name", "").strip()
        away = (ev.get("awayTeam") or {}).get("name", "").strip()
        if not home or not away:
            continue

        seen_ids.add(ev_id)
        day_matches.append({
            "day": day_key,
            "dayLabel": day_label,
            "date": ev_baku_date,
            "time": kickoff,
            "league": league,
            "home": home,
            "away": away,
            "open1": open1,
            "openX": openX,
            "open2": open2,
            "cur1": cur1,
            "curX": curX,
            "cur2": cur2,
        })

    day_matches.sort(key=lambda m: (m.get("time") or "99:99", m.get("league") or ""))
    print(f"Collected {len(day_matches)} upcoming Bet365 matches for {day_label}.")
    return day_matches


def scrape_upcoming():
    now_baku = datetime.now(BAKU_TZ)
    today_dt = now_baku
    tomorrow_dt = now_baku + timedelta(days=1)

    matches = []
    seen_ids = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})
        page = context.new_page()

        # Load sofascore.com once so browser cookies/origin are established
        try:
            page.goto("https://www.sofascore.com/", wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(2500)
        except Exception as exc:
            print(f"Warmup warning: {exc}")

        matches.extend(scrape_day_sofascore(page, today_dt, "today", "Bu gün", seen_ids))
        matches.extend(scrape_day_sofascore(page, tomorrow_dt, "tomorrow", "Sabah", seen_ids))

        browser.close()

    os.makedirs(os.path.dirname(OUTPUT_JSON) or ".", exist_ok=True)
    payload = {
        "date": f"{today_dt.strftime('%d.%m.%Y')} - {tomorrow_dt.strftime('%d.%m.%Y')}",
        "days": [today_dt.strftime("%d.%m.%Y"), tomorrow_dt.strftime("%d.%m.%Y")],
        "updatedAt": now_baku.strftime("%d.%m.%Y %H:%M"),
        "count": len(matches),
        "matches": matches,
    }
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"Saved {len(matches)} total 2-day Bet365 matches to {OUTPUT_JSON}")


if __name__ == "__main__":
    scrape_upcoming()
