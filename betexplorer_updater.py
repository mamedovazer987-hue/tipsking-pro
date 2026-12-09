import os
import re
import time
from datetime import datetime, timedelta

import openpyxl
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_PATH = os.environ.get("OUTPUT_XLSX", "data/yeni_oyunlar.xlsx")
DAYS_BACK = int(os.environ.get("DAYS_BACK", "2"))
MAX_MATCHES = int(os.environ.get("MAX_MATCHES", "400"))

COLUMNS = [
    "Date", "HomeTeam", "AwayTeam",
    "FTHG", "FTAG", "FTR",
    "HTHG", "HTAG", "HTR",
    "B365H", "B365D", "B365A",
]

FALLBACK_LEAGUE_URLS = [
    "https://www.betexplorer.com/football/europe/champions-league/results/",
    "https://www.betexplorer.com/football/europe/europa-league/results/",
    "https://www.betexplorer.com/football/europe/conference-league/results/",
    "https://www.betexplorer.com/football/england/premier-league/results/",
    "https://www.betexplorer.com/football/spain/laliga/results/",
    "https://www.betexplorer.com/football/italy/serie-a/results/",
    "https://www.betexplorer.com/football/germany/bundesliga/results/",
    "https://www.betexplorer.com/football/france/ligue-1/results/",
    "https://www.betexplorer.com/football/turkey/super-lig/results/",
]


def calc_result(hg, ag):
    if hg > ag:
        return "H"
    if hg < ag:
        return "A"
    return "D"


def parse_score_pair(text):
    m = re.search(r"(\d+)\s*[:\-]\s*(\d+)", text or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def parse_date_text(raw, default_date):
    raw = (raw or "").strip().lower()
    today = datetime.utcnow().date()
    if "today" in raw:
        return today.strftime("%d/%m/%Y")
    if "yesterday" in raw:
        return (today - timedelta(days=1)).strftime("%d/%m/%Y")
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})?", raw)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        return f"{d:02d}/{mo:02d}/{y}"
    return default_date


def extract_ht_from_match_html(html):
    soup = BeautifulSoup(html, "html.parser")
    for sel in ["#js-partial", ".list-details__item__partial", ".list-details__item__score"]:
        el = soup.select_one(sel)
        if el:
            txt = el.get_text(" ", strip=True)
            m = re.search(r"\((\d+\s*:\s*\d+)", txt)
            pair = parse_score_pair(m.group(1) if m else txt)
            if pair:
                return pair
    return None


def extract_b365_from_odds_json(data):
    html = data.get("odds", "") if isinstance(data, dict) else ""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("tr"):
        bookie_el = tr.select_one(".in-bookmaker-logo-link")
        if not bookie_el:
            continue
        if "bet365" in bookie_el.get_text(" ", strip=True).lower():
            vals = []
            for td in tr.select("td.table-main__detail-odds")[:3]:
                raw = td.get("data-odd") or td.get_text(" ", strip=True)
                try:
                    vals.append(float(raw))
                except (TypeError, ValueError):
                    pass
            if len(vals) == 3:
                return vals[0], vals[1], vals[2]
    return None


def load_existing_keys(path):
    existing_rows, seen = [], set()
    if not os.path.exists(path):
        return existing_rows, seen
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    headers = list(next(it, []))
    for row in it:
        if not row or not any(row):
            continue
        obj = dict(zip(headers, row))
        existing_rows.append([obj.get(c, "") for c in COLUMNS])
        seen.add((
            str(obj.get("Date", "")).strip(),
            str(obj.get("HomeTeam", "")).strip().lower(),
            str(obj.get("AwayTeam", "")).strip().lower(),
        ))
    return existing_rows, seen


def save_workbook(path, rows):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sayfa1"
    ws.append(COLUMNS)
    for r in rows:
        ws.append(r)
    wb.save(path)


def dismiss_popups(page):
    for txt in ["Confirm", "Accept", "I Accept", "Agree"]:
        try:
            btn = page.locator(f"button:has-text('{txt}')").first
            if btn.is_visible(timeout=800):
                btn.click()
                page.wait_for_timeout(400)
        except Exception:
            pass


def collect_from_page(page, url, default_date, limit=250):
    items = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        dismiss_popups(page)
        for _ in range(3):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(700)
        soup = BeautifulSoup(page.content(), "html.parser")
        trs = soup.select("table.table-main tr")
        print(f"URL: {url} | Title: {page.title()} | rows: {len(trs)}")
        for tr in trs:
            if len(items) >= limit:
                break
            link = tr.select_one("a.in-match") or tr.select_one("td.h-text-left a")
            score_td = tr.select_one("td.h-text-center")
            if not link or not score_td:
                continue
            pair = parse_score_pair(score_td.get_text(" ", strip=True))
            if not pair:
                continue
            teams_text = link.get_text(" ", strip=True)
            if " - " not in teams_text:
                continue
            home, away = [t.strip() for t in teams_text.split(" - ", 1)]
            date_td = tr.select_one("td.h-text-right")
            d_str = parse_date_text(date_td.get_text(" ", strip=True) if date_td else "", default_date)
            href = link.get("href", "")
            if not href:
                continue
            items.append((d_str, home, away, pair[0], pair[1], href))
    except Exception as exc:
        print(f"Warning on {url}: {exc}")
    return items


def scrape_betexplorer():
    existing_rows, seen = load_existing_keys(OUTPUT_PATH)
    new_rows = []
    today = datetime.utcnow().date()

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

        candidates = []
        # 1) Try all-leagues daily results pages first
        for offset in range(1, DAYS_BACK + 1):
            td = today - timedelta(days=offset)
            d_str = td.strftime("%d/%m/%Y")
            daily_url = f"https://www.betexplorer.com/results/football/?year={td.year}&month={td.month:02d}&day={td.day:02d}"
            candidates.extend(collect_from_page(page, daily_url, d_str, limit=250))

        # 2) Fallback to major league pages if daily results page returned too few
        if len(candidates) < 10:
            default_d = today.strftime("%d/%m/%Y")
            for l_url in FALLBACK_LEAGUE_URLS:
                candidates.extend(collect_from_page(page, l_url, default_d, limit=25))

        print(f"Total candidates: {len(candidates)}. Filtering for Bet365 odds + HT scores...")
        for d_str, home, away, fthg, ftag, href in candidates:
            if len(new_rows) >= MAX_MATCHES:
                break
            key = (d_str, home.lower(), away.lower())
            if key in seen:
                continue
            match_url = f"https://www.betexplorer.com{href}" if href.startswith("/") else href
            parts = [pt for pt in href.strip("/").split("/") if pt]
            match_id = parts[-1] if parts else ""
            if not match_id:
                continue

            # Strictly require Bet365 1X2 odds
            b365 = None
            try:
                odds_api = f"https://www.betexplorer.com/match-odds/{match_id}/1/1x2/"
                resp = context.request.get(
                    odds_api,
                    headers={"Referer": match_url, "X-Requested-With": "XMLHttpRequest"},
                    timeout=15000,
                )
                if resp.ok:
                    b365 = extract_b365_from_odds_json(resp.json())
            except Exception:
                pass
            if not b365:
                continue

            hthg, htag = None, None
            try:
                page.goto(match_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(650)
                ht_pair = extract_ht_from_match_html(page.content())
                if ht_pair:
                    hthg, htag = ht_pair
            except Exception:
                pass
            if hthg is None or htag is None:
                continue

            new_rows.append([
                d_str, home, away,
                fthg, ftag, calc_result(fthg, ftag),
                hthg, htag, calc_result(hthg, htag),
                round(b365[0], 2), round(b365[1], 2), round(b365[2], 2),
            ])
            seen.add(key)
            time.sleep(0.2)

        browser.close()

    all_rows = existing_rows + new_rows
    save_workbook(OUTPUT_PATH, all_rows)
    print(f"Added {len(new_rows)} new Bet365 matches. Total in {OUTPUT_PATH}: {len(all_rows)}")


if __name__ == "__main__":
    scrape_betexplorer()
