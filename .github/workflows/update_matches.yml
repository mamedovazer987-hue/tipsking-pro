import os
import re
import sys
import time
from datetime import datetime, timedelta

import openpyxl
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_PATH = os.environ.get("OUTPUT_XLSX", "data/yeni_oyunlar.xlsx")
DAYS_BACK = int(os.environ.get("DAYS_BACK", "2"))
MAX_MATCHES = int(os.environ.get("MAX_MATCHES", "250"))

COLUMNS = [
    "Date", "HomeTeam", "AwayTeam",
    "FTHG", "FTAG", "FTR",
    "HTHG", "HTAG", "HTR",
    "B365H", "B365D", "B365A",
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


def extract_ht_from_match_html(html):
    soup = BeautifulSoup(html, "html.parser")
    # BetExplorer shows half-time scores in brackets like (1:0, 1:1) or in #js-partial
    partial = soup.select_one("#js-partial")
    if partial:
        pair = parse_score_pair(partial.get_text(" ", strip=True))
        if pair:
            return pair

    score_el = soup.select_one(".list-details__item__score")
    if score_el:
        txt = score_el.get_text(" ", strip=True)
        m = re.search(r"\((\d+\s*:\s*\d+)", txt)
        if m:
            pair = parse_score_pair(m.group(1))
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
        bookie_name = bookie_el.get_text(" ", strip=True).lower()
        if "bet365" in bookie_name:
            odd_cells = tr.select("td.table-main__detail-odds")
            vals = []
            for td in odd_cells[:3]:
                raw = td.get("data-odd") or td.get_text(" ", strip=True)
                try:
                    vals.append(float(raw))
                except (TypeError, ValueError):
                    pass
            if len(vals) == 3:
                return vals[0], vals[1], vals[2]
    return None


def load_existing_keys(path):
    existing_rows = []
    seen = set()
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
        key = (
            str(obj.get("Date", "")).strip(),
            str(obj.get("HomeTeam", "")).strip().lower(),
            str(obj.get("AwayTeam", "")).strip().lower(),
        )
        seen.add(key)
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

        for offset in range(1, DAYS_BACK + 1):
            target_date = today - timedelta(days=offset)
            date_str = target_date.strftime("%d/%m/%Y")
            url = (
                f"https://www.betexplorer.com/results/football/"
                f"?year={target_date.year}&month={target_date.month:02d}&day={target_date.day:02d}"
            )
            print(f"Checking {url} ...")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
            except Exception as exc:
                print(f"Page load warning for {date_str}: {exc}")
                continue

            soup = BeautifulSoup(page.content(), "html.parser")
            rows = soup.select("table.table-main tr")
            for tr in rows:
                if len(new_rows) >= MAX_MATCHES:
                    break
                match_link = tr.select_one("a.in-match") or tr.select_one("td.h-text-left a")
                score_td = tr.select_one("td.h-text-center")
                if not match_link or not score_td:
                    continue

                score_pair = parse_score_pair(score_td.get_text(" ", strip=True))
                if not score_pair:
                    continue
                fthg, ftag = score_pair

                teams_text = match_link.get_text(" ", strip=True)
                if " - " not in teams_text:
                    continue
                home, away = [t.strip() for t in teams_text.split(" - ", 1)]
                key = (date_str, home.lower(), away.lower())
                if key in seen:
                    continue

                # Fallback odds from the main table row
                row_odds = []
                for td in tr.select("td.table-main__odds"):
                    raw = td.get("data-odd") or td.get_text(" ", strip=True)
                    try:
                        row_odds.append(float(raw))
                    except (TypeError, ValueError):
                        pass
                if len(row_odds) < 3:
                    continue
                b365h, b365d, b365a = row_odds[0], row_odds[1], row_odds[2]

                href = match_link.get("href", "")
                if not href:
                    continue
                match_url = f"https://www.betexplorer.com{href}" if href.startswith("/") else href
                parts = [pt for pt in href.strip("/").split("/") if pt]
                match_id = parts[-1] if parts else ""

                # Visit match page for HT score
                hthg, htag = None, None
                try:
                    page.goto(match_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(800)
                    ht_pair = extract_ht_from_match_html(page.content())
                    if ht_pair:
                        hthg, htag = ht_pair
                except Exception:
                    pass

                if hthg is None or htag is None:
                    continue

                # Try fetching Bet365-specific odds
                if match_id:
                    try:
                        odds_api = f"https://www.betexplorer.com/match-odds/{match_id}/1/1x2/"
                        resp = context.request.get(
                            odds_api,
                            headers={"Referer": match_url, "X-Requested-With": "XMLHttpRequest"},
                            timeout=15000,
                        )
                        if resp.ok:
                            b365 = extract_b365_from_odds_json(resp.json())
                            if b365:
                                b365h, b365d, b365a = b365
                    except Exception:
                        pass

                ftr = calc_result(fthg, ftag)
                htr = calc_result(hthg, htag)
                new_rows.append([
                    date_str, home, away,
                    fthg, ftag, ftr,
                    hthg, htag, htr,
                    round(b365h, 2), round(b365d, 2), round(b365a, 2),
                ])
                seen.add(key)
                time.sleep(0.25)

        browser.close()

    all_rows = existing_rows + new_rows
    save_workbook(OUTPUT_PATH, all_rows)
    print(f"Added {len(new_rows)} new matches. Total in {OUTPUT_PATH}: {len(all_rows)}")


if __name__ == "__main__":
    scrape_betexplorer()
