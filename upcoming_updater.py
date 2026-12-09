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
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def extract_b365_opening_from_odds_json(data):
    html = data.get("odds", "") if isinstance(data, dict) else ""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("tr"):
        bookie_el = tr.select_one(".in-bookmaker-logo-link") or tr.select_one("a")
        if not bookie_el:
            continue
        classes = " ".join(bookie_el.get("class") or []).lower()
        title_attr = (bookie_el.get("title") or "").lower()
        text_val = bookie_el.get_text(" ", strip=True).lower()
        row_text = tr.get_text(" ", strip=True).lower()
        is_b365 = (
            "bet365" in text_val
            or "bet365" in title_attr
            or "bet365" in row_text
            or "l16" in classes.split()
        )
        if not is_b365:
            continue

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
    for txt in ["Confirm", "Accept", "I Accept", "Agree", "Accept All"]:
        try:
            btn = page.locator(f"button:has-text('{txt}')").first
            if btn.is_visible(timeout=800):
                btn.click()
                page.wait_for_timeout(400)
        except Exception:
            pass


def parse_teams_and_time(tr, link):
    tt_cell = tr.select_one("td.table-matches__tt")
    kickoff = ""
    home = ""
    away = ""

    if tt_cell:
        spans = [s.get_text(" ", strip=True) for s in tt_cell.select("span") if s.get_text(" ", strip=True)]
        for sp in list(spans):
            if re.fullmatch(r"\d{1,2}:\d{2}", sp):
                kickoff = sp
                spans.remove(sp)
                break
        if len(spans) >= 2:
            home, away = spans[0], spans[1]

    if not home or not away:
        teams_text = link.get_text(" ", strip=True)
        if " - " in teams_text:
            home, away = [t.strip() for t in teams_text.split(" - ", 1)]
        else:
            sub_spans = [s.get_text(" ", strip=True) for s in link.select("span, strong") if s.get_text(" ", strip=True)]
            if len(sub_spans) >= 2:
                home, away = sub_spans[0], sub_spans[1]

    if not kickoff:
        time_el = tr.select_one("span.table-main__time, td.table-main__time, span.table-matches__time")
        if time_el:
            kickoff = time_el.get_text(" ", strip=True)
    if not kickoff:
        m_time = re.search(r"\b(\d{1,2}:\d{2})\b", tr.get_text(" ", strip=True))
        kickoff = m_time.group(1) if m_time else ""

    return kickoff, home, away


def scrape_day(page, context, target_dt, day_key, day_label, seen_ids):
    url = (
        f"https://www.betexplorer.com/next/football/"
        f"?year={target_dt.year}&month={target_dt.month:02d}&day={target_dt.day:02d}"
    )
    print(f"Fetching {day_label} ({target_dt.strftime('%d.%m.%Y')}): {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    dismiss_popups(page)
    for _ in range(4):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(600)

    html = page.content()
    print(f"Page title: {page.title()!r}, HTML bytes: {len(html)}")
    soup = BeautifulSoup(html, "html.parser")
    current_league = "Futbol"
    candidates = []

    rows = soup.select("table.table-matches tr, table.table-main tr")
    if not rows:
        rows = soup.select("table tr")
        table_classes = [t.get("class") for t in soup.select("table")[:5]]
        print(f"Fallback table tr used ({len(rows)} rows). Table classes: {table_classes}")

    for tr in rows:
        tr_classes = tr.get("class") or []
        if "js-tournament" in tr_classes:
            txt = tr.get_text(" ", strip=True)
            if txt:
                current_league = txt
            continue

        th = tr.select_one("th")
        if th and not tr.select_one("a[href*='/football/'], a[href*='/soccer/']"):
            txt = th.get_text(" ", strip=True)
            if txt:
                current_league = txt
            continue

        link = (
            tr.select_one("a.in-match")
            or tr.select_one("td.table-matches__tt a")
            or tr.select_one("td.h-text-left a")
            or tr.select_one("a[href*='/football/']")
            or tr.select_one("a[href*='/soccer/']")
        )
        if not link:
            continue

        href = link.get("href", "")
        parts = [pt for pt in href.strip("/").split("/") if pt]
        if len(parts) < 4:
            continue
        match_id = parts[-1]
        if not match_id or match_id in seen_ids or match_id in ("results", "fixtures", "standings"):
            continue

        kickoff, home, away = parse_teams_and_time(tr, link)
        if not home or not away:
            continue

        candidates.append((kickoff, current_league, home, away, href, match_id))

    print(f"Found {len(candidates)} candidate matches for {day_label}. Checking Bet365 opening odds...")
    day_matches = []
    date_str = target_dt.strftime("%d.%m.%Y")
    debug_logged = False

    for kickoff, league, home, away, href, match_id in candidates:
        if len(day_matches) >= MAX_PER_DAY:
            break
        match_url = f"https://www.betexplorer.com{href}" if href.startswith("/") else href
        try:
            odds_api = f"https://www.betexplorer.com/match-odds/{match_id}/1/1x2/"
            resp = context.request.get(
                odds_api,
                headers={
                    "User-Agent": UA,
                    "Referer": match_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=15000,
            )
            if not resp.ok:
                if not debug_logged:
                    print(f"Sample odds API non-OK: {resp.status} for {odds_api}")
                    debug_logged = True
                continue
            data = resp.json()
            res = extract_b365_opening_from_odds_json(data)
            if not res:
                if not debug_logged:
                    print(f"Sample odds API had no Bet365 row for {match_id}; html len={len(data.get('odds', ''))}")
                    debug_logged = True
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
        except Exception as exc:
            if not debug_logged:
                print(f"Sample odds API error for {match_id}: {exc}")
                debug_logged = True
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
        context = browser.new_context(user_agent=UA)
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
