import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_JSON = os.environ.get("OUTPUT_UPCOMING_JSON", "data/bugun_oyunlar.json")
MAX_PER_DAY = int(os.environ.get("MAX_UPCOMING_PER_DAY", "120"))
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
MATCH_HREF_RE = re.compile(r"^/(?:football|soccer)/([^/]+)/([^/]+)/([^/]+)/([A-Za-z0-9]{6,12})/?$")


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
        for td in tr.select("td.table-main__detail-odds, td[data-opening-odd], td[data-odd]")[:3]:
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


def fetch_page_html(page, url):
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        page.wait_for_timeout(3500)
        dismiss_popups(page)
        for _ in range(3):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
        html = page.content()
        if len(html) > 5000:
            return html
        print(f"Attempt {attempt + 1} returned small HTML ({len(html)} bytes), waiting before retry...")
        page.wait_for_timeout(4000)
    return page.content()


def extract_teams_from_link(link, slug):
    txt = link.get_text(" ", strip=True)
    if " - " in txt:
        parts = [p.strip() for p in txt.split(" - ", 1)]
        if parts[0] and parts[1]:
            return parts[0], parts[1]

    child_texts = []
    for el in link.find_all(["span", "div", "p", "strong"], recursive=True):
        t = el.get_text(" ", strip=True)
        if t and t != "-" and not re.fullmatch(r"\d{1,2}:\d{2}", t) and t not in child_texts:
            if not el.find(["span", "div", "p"]):
                child_texts.append(t)
    if len(child_texts) >= 2:
        return child_texts[0], child_texts[1]

    parent = link.parent
    if parent:
        p_texts = [
            s.get_text(" ", strip=True)
            for s in parent.select("span, div, p")
            if s.get_text(" ", strip=True)
            and not s.find(["span", "div", "p"])
            and not re.fullmatch(r"\d{1,2}:\d{2}", s.get_text(" ", strip=True))
            and s.get_text(" ", strip=True) != "-"
        ]
        if len(p_texts) >= 2:
            return p_texts[0], p_texts[1]

    if "-" in slug:
        words = slug.split("-")
        mid = len(words) // 2
        return " ".join(words[:mid]).title(), " ".join(words[mid:]).title()
    return "", ""


def fetch_odds_via_browser(page, match_id):
    return page.evaluate(
        """async (mid) => {
            try {
                const res = await fetch(`/match-odds/${mid}/1/1x2/`, {
                    headers: { "X-Requested-With": "XMLHttpRequest" },
                    credentials: "same-origin"
                });
                const text = await res.text();
                return { status: res.status, text };
            } catch (e) {
                return { status: 0, text: String(e) };
            }
        }""",
        match_id,
    )


def scrape_day(page, target_dt, day_key, day_label, seen_ids):
    url = (
        f"https://www.betexplorer.com/next/football/"
        f"?year={target_dt.year}&month={target_dt.month:02d}&day={target_dt.day:02d}"
    )
    print(f"Fetching {day_label} ({target_dt.strftime('%d.%m.%Y')}): {url}")
    html = fetch_page_html(page, url)
    print(f"Page title: {page.title()!r}, HTML bytes: {len(html)}")

    soup = BeautifulSoup(html, "html.parser")
    candidates = []
    local_seen = set()

    for link in soup.find_all("a", href=True):
        href = link["href"].split("#")[0].split("?")[0]
        m = MATCH_HREF_RE.match(href)
        if not m:
            continue
        country, league_slug, match_slug, match_id = m.groups()
        if match_id in seen_ids or match_id in local_seen:
            continue
        if match_id in ("results", "fixtures", "standings", "next"):
            continue
        local_seen.add(match_id)

        home, away = extract_teams_from_link(link, match_slug)
        if not home or not away:
            continue

        league = f"{country.replace('-', ' ').title()}: {league_slug.replace('-', ' ').title()}"
        kickoff = ""
        container = link.find_parent(["tr", "li", "div"])
        if container:
            m_time = re.search(r"\b(\d{1,2}:\d{2})\b", container.get_text(" ", strip=True))
            if m_time:
                kickoff = m_time.group(1)

        candidates.append((kickoff, league, home, away, href, match_id))

    print(f"Found {len(candidates)} candidate matches for {day_label}. Checking Bet365 opening odds...")
    day_matches = []
    date_str = target_dt.strftime("%d.%m.%Y")
    debug_logged = False
    consecutive_429 = 0

    for kickoff, league, home, away, href, match_id in candidates:
        if len(day_matches) >= MAX_PER_DAY:
            break
        try:
            r = fetch_odds_via_browser(page, match_id)
            status = r.get("status", 0)
            if status == 429:
                consecutive_429 += 1
                if not debug_logged:
                    print(f"Hit 429 on {match_id}, waiting 8s before retry...")
                    debug_logged = True
                time.sleep(8)
                r = fetch_odds_via_browser(page, match_id)
                status = r.get("status", 0)
                if status == 429:
                    if consecutive_429 >= 3:
                        print("3 consecutive 429s — stopping day early to preserve collected matches.")
                        break
                    continue

            if status != 200:
                if not debug_logged:
                    print(f"Sample odds API non-200: {status} for {match_id}")
                    debug_logged = True
                continue

            consecutive_429 = 0
            data = json.loads(r.get("text", "{}"))
            res = extract_b365_opening_from_odds_json(data)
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
            time.sleep(0.55)
        except Exception as exc:
            if not debug_logged:
                print(f"Sample odds error for {match_id}: {exc}")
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
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})
        page = context.new_page()

        # Warm up session on homepage first
        try:
            page.goto("https://www.betexplorer.com/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            dismiss_popups(page)
        except Exception:
            pass

        matches.extend(scrape_day(page, today_dt, "today", "Bu gün", seen_ids))
        matches.extend(scrape_day(page, tomorrow_dt, "tomorrow", "Sabah", seen_ids))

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
