import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_JSON = os.environ.get("OUTPUT_UPCOMING_JSON", "data/bugun_oyunlar.json")
MAX_PER_DAY = int(os.environ.get("MAX_UPCOMING_PER_DAY", "350"))
BAKU_TZ = timezone(timedelta(hours=4))


def extract_b365_opening_from_odds_json(data):
    html = data.get("odds", "") if isinstance(data, dict) else ""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("tr"):
        bookie_el = tr.select_one(".in-bookmaker-logo-link")
        if not bookie_el:
            continue
        if "bet365" in bookie_el.get_text(" ", strip=True).lower():
            opening = []
            current = []
            for td in tr.select("td.table-main__detail-odds")[:3]:
                raw_open = td.get("data-opening-odd") or td.get("data-odd") or td.get_text(" ", strip=True)
                raw_cur = td.get("data-odd") or td.get_text(" ", strip=True)
                try:
                    opening.append(round(float(raw_open), 2))
                except (TypeError, ValueError):
                    pass
                try:
                    current.append(round(float(raw_cur), 2))
                except (TypeError, ValueError):
                    pass
            if len(opening) == 3:
                return opening, (current if len(current) == 3 else opening)
    return None


def dismiss_popups(page):
    for txt in ["Confirm", "Accept", "I Accept", "Agree"]:
        try:
            btn = page.locator(f"button:has-text('{txt}')").first
            if btn.is_visible(timeout=800):
                btn.click()
                page.wait_for_timeout(400)
        except Exception:
            pass


def scrape_day(page, context, target_dt, day_key, day_label, seen_ids):
    url = (
        f"https://www.betexplorer.com/next/football/"
        f"?year={target_dt.year}&month={target_dt.month:02d}&day={target_dt.day:02d}"
    )
    print(f"Fetching {day_label} ({target_dt.strftime('%d.%m.%Y')}): {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)
    dismiss_popups(page)
    for _ in range(4):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(600)

    soup = BeautifulSoup(page.content(), "html.parser")
    current_league = "Futbol"
    candidates = []

    for tr in soup.select("table.table-main tr"):
        th = tr.select_one("th")
        if th and not tr.select_one("a.in-match"):
            txt = th.get_text(" ", strip=True)
            if txt:
                current_league = txt
            continue

        link = tr.select_one("a.in-match") or tr.select_one("td.h-text-left a")
        if not link:
            continue
        teams_text = link.get_text(" ", strip=True)
        if " - " not in teams_text:
            continue
        home, away = [t.strip() for t in teams_text.split(" - ", 1)]
        href = link.get("href", "")
        parts = [pt for pt in href.strip("/").split("/") if pt]
        match_id = parts[-1] if parts else ""
        if not match_id or match_id in seen_ids:
            continue

        time_el = tr.select_one("span.table-main__time") or tr.select_one("td.table-main__time")
        kickoff = time_el.get_text(" ", strip=True) if time_el else ""
        if not kickoff:
            m_time = re.search(r"\b(\d{1,2}:\d{2})\b", tr.get_text(" ", strip=True))
            kickoff = m_time.group(1) if m_time else ""

        candidates.append((kickoff, current_league, home, away, href, match_id))

    print(f"Found {len(candidates)} rows for {day_label}. Checking Bet365 opening odds...")
    day_matches = []
    date_str = target_dt.strftime("%d.%m.%Y")

    for kickoff, league, home, away, href, match_id in candidates:
        if len(day_matches) >= MAX_PER_DAY:
            break
        match_url = f"https://www.betexplorer.com{href}" if href.startswith("/") else href
        try:
            odds_api = f"https://www.betexplorer.com/match-odds/{match_id}/1/1x2/"
            resp = context.request.get(
                odds_api,
                headers={"Referer": match_url, "X-Requested-With": "XMLHttpRequest"},
                timeout=15000,
            )
            if not resp.ok:
                continue
            res = extract_b365_opening_from_odds_json(resp.json())
            if not res:
                continue
            opening, current = res
            seen_ids.add(match_id)
            day_matches.append({
                "day": day_key,
                "dayLabel": day_label,
                "date": date_str,
                "time": kickoff,
                "league": league,
                "home": home,
                "away": away,
                "open1": opening[0],
                "openX": opening[1],
                "open2": opening[2],
                "cur1": current[0],
                "curX": current[1],
                "cur2": current[2],
            })
            time.sleep(0.08)
        except Exception:
            continue

    print(f"Collected {len(day_matches)} Bet365 matches for {day_label}.")
    return day_matches


def scrape_upcoming():
    now_baku = datetime.now(BAKU_TZ)
    today_dt = now_baku
    tomorrow_dt = now_baku + timedelta(days=1)

    matches = []
    seen_ids = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        matches.extend(scrape_day(page, context, today_dt, "today", "Bu gün", seen_ids))
        matches.extend(scrape_day(page, context, tomorrow_dt, "tomorrow", "Sabah", seen_ids))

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
