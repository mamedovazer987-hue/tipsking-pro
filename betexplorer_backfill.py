import csv
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

BAKU_TZ = timezone(timedelta(hours=4))
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
OUTPUT_CSV = os.environ.get("OUTPUT_CSV", "data/betexplorer_2020_2026.csv")
STATE_FILE = os.environ.get("STATE_FILE", "data/backfill_state.json")
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "45"))
MAX_DAYS = int(os.environ.get("MAX_DAYS", "0") or "0")
FORCE_RESTART = os.environ.get("FORCE_RESTART", "").strip().lower() in ("1", "true", "yes")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
MATCH_HREF_RE = re.compile(r"^/(?:football|soccer)/([^/]+)/([^/]+)/([^/]+)/([A-Za-z0-9]{6,12})/?$")
CSV_HEADERS = ["Date", "League", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "HTHG", "HTAG", "B365H", "B365D", "B365A"]


def parse_proxy_config(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    if "://" not in raw and raw.count(":") == 3:
        host, port, user, pwd = raw.split(":", 3)
        return {"server": f"http://{host}:{port}", "username": user, "password": pwd}
    if "://" not in raw:
        raw = "http://" + raw
    u = urlparse(raw)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        cfg["username"] = u.username
    if u.password:
        cfg["password"] = u.password
    return cfg


def dismiss_popups(page):
    for txt in ("Confirm", "Accept", "I Accept", "Agree", "Accept All"):
        try:
            btn = page.locator(f"button:has-text('{txt}')").first
            if btn.is_visible(timeout=600):
                btn.click()
                page.wait_for_timeout(300)
        except Exception:
            pass


def fetch_page_html(page, url):
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass
        page.wait_for_timeout(2500)
        dismiss_popups(page)
        for _ in range(2):
            try:
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(350)
            except Exception:
                pass
        html = page.content()
        if len(html) > 5000:
            return html
        print(f"Attempt {attempt + 1} small HTML ({len(html)} bytes), waiting 5s...")
        page.wait_for_timeout(5000)
    return page.content()


def extract_teams_from_link(link, slug):
    txt = link.get_text(" ", strip=True)
    if " - " in txt:
        parts = [p.strip() for p in txt.split(" - ", 1)]
        if parts[0] and parts[1] and not parts[0].isdigit() and not parts[1].isdigit():
            return parts[0], parts[1]

    child_texts = []
    for el in link.find_all(["span", "div", "p", "strong"], recursive=True):
        t = el.get_text(" ", strip=True)
        if t and t != "-" and not t.isdigit() and not re.fullmatch(r"\d{1,2}:\d{2}", t) and t not in child_texts:
            if not el.find(["span", "div", "p"]):
                child_texts.append(t)
    if len(child_texts) >= 2:
        return child_texts[0], child_texts[1]

    if "-" in slug:
        words = slug.split("-")
        mid = len(words) // 2
        return " ".join(words[:mid]).title(), " ".join(words[mid:]).title()
    return "", ""


def extract_b365_from_html(html):
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("tr"):
        tr_raw = str(tr).lower()
        if not ("bet365" in tr_raw or "l16" in tr_raw or 'data-bid="16"' in tr_raw):
            continue

        cells = tr.select("td.table-main__detail-odds, td[data-opening-odd], td[data-odd]")
        if not cells:
            cells = tr.select("[data-opening-odd], [data-odd]")

        opening = []
        has_explicit_open = False
        oids = []
        for td in cells[:3]:
            raw_open = None
            for attr_name in ("data-opening-odd", "data-open-odd", "data-opening", "opening-odd"):
                if td.get(attr_name):
                    raw_open = td.get(attr_name)
                    has_explicit_open = True
                    break
                child = td.select_one(f"[{attr_name}]")
                if child and child.get(attr_name):
                    raw_open = child.get(attr_name)
                    has_explicit_open = True
                    break

            cur_el = td if td.get("data-odd") else td.select_one("[data-odd]")
            raw_cur = (cur_el.get("data-odd") if cur_el else None) or td.get_text(" ", strip=True)
            if not raw_open:
                raw_open = raw_cur
            try:
                opening.append(round(float(raw_open), 2))
            except (TypeError, ValueError):
                pass
            oid = td.get("data-oid") or (cur_el.get("data-oid") if cur_el else None)
            has_arch = "js-has-aodds" in (td.get("class") or [])
            oids.append((oid, td.get("data-bid") or "16", has_arch))

        if len(opening) == 3:
            return opening, oids, has_explicit_open
    return None


def extract_b365_from_payload(text):
    if not text:
        return None
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
            html = data.get("odds", "") if isinstance(data, dict) else ""
            if html:
                return extract_b365_from_html(html)
        except Exception:
            pass
    return extract_b365_from_html(text)


def extract_opening_from_archive_text(text):
    if not text:
        return None
    if text.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k in ("openingOdd", "opening", "open", "firstOdd"):
                    if k in obj:
                        return round(float(obj[k]), 2)
                for k in ("odds", "history", "movements", "data", "items"):
                    if isinstance(obj.get(k), list) and obj[k]:
                        last_item = obj[k][-1]
                        if isinstance(last_item, dict):
                            for ok in ("odd", "value", "o"):
                                if ok in last_item:
                                    return round(float(last_item[ok]), 2)
        except Exception:
            pass
    found = re.findall(r"\b(\d{1,2}\.\d{2})\b", BeautifulSoup(text, "html.parser").get_text(" ", strip=True))
    if found:
        try:
            return round(float(found[-1]), 2)
        except Exception:
            pass
    return None


def discover_odds_endpoints(page, candidates):
    template = None
    arch_template = None
    first_results = {}

    for cand in candidates[:6]:
        match_href = cand["href"]
        match_id = cand["id"]
        captured = []
        archive_captured = []

        def on_response(resp):
            u = resp.url
            if resp.status != 200 or u.endswith((".js", ".css", ".png", ".svg", ".woff2", ".jpg")):
                return
            ul = u.lower()
            if any(x in ul for x in ("google", "analytics", "doubleclick", "facebook", "cookie")):
                return
            try:
                txt = resp.text()
            except Exception:
                return
            if "bet365" in txt.lower() or "data-odd" in txt.lower() or '"odds"' in txt:
                captured.append((u, txt))
            elif any(k in ul for k in ("archive", "aodds", "history", "movement", "odd")) and match_id not in u:
                archive_captured.append((u, txt))
            elif "xv" in ul and len(txt) < 20000:
                archive_captured.append((u, txt))

        page.on("response", on_response)
        full_url = f"https://www.betexplorer.com{match_href}"
        hover_oid = None
        hover_bid = "16"
        try:
            page.goto(full_url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(2000)
            cell = page.locator("tr[data-bid='16'] td.js-has-aodds").first
            if cell.count() > 0:
                hover_oid = cell.get_attribute("data-oid")
                hover_bid = cell.get_attribute("data-bid") or "16"
                cell.scroll_into_view_if_needed()
                cell.hover()
                page.wait_for_timeout(1200)
        except Exception:
            pass
        page.remove_listener("response", on_response)

        for u, txt in captured:
            res = extract_b365_from_payload(txt)
            if res:
                first_results[match_id] = res
                if not template and match_id in u:
                    template = u.replace(match_id, "{MID}")
                break

        if match_id not in first_results:
            res = extract_b365_from_html(page.content())
            if res:
                first_results[match_id] = res

        if archive_captured and not arch_template:
            for u, _ in archive_captured:
                if hover_oid and hover_oid in u:
                    arch_template = u.replace(hover_oid, "{OID}")
                    if hover_bid and f"/{hover_bid}/" in arch_template:
                        arch_template = arch_template.replace(f"/{hover_bid}/", "/{BID}/")
                    break

        if template and arch_template:
            break

    print(f"Discovered endpoints: odds_tmpl={template or 'fallback'}, arch_tmpl={arch_template or 'none'}")
    return template, arch_template, first_results


def batch_fetch_urls_via_browser(page, urls):
    return page.evaluate(
        """async (urlList) => {
            return await Promise.all(urlList.map(async (u) => {
                try {
                    const res = await fetch(u, {
                        headers: { "X-Requested-With": "XMLHttpRequest" },
                        credentials: "same-origin"
                    });
                    const text = await res.text();
                    return { status: res.status, text };
                } catch (e) {
                    return { status: 0, text: String(e) };
                }
            }));
        }""",
        urls,
    )


def parse_results_day(page, target_dt):
    url = (
        f"https://www.betexplorer.com/results/football/"
        f"?year={target_dt.year}&month={target_dt.month:02d}&day={target_dt.day:02d}"
    )
    html = fetch_page_html(page, url)
    soup = BeautifulSoup(html, "html.parser")
    matches = []
    seen = set()

    for link in soup.find_all("a", href=True):
        href = link["href"].split("#")[0].split("?")[0]
        m = MATCH_HREF_RE.match(href)
        if not m:
            continue
        country, league_slug, match_slug, match_id = m.groups()
        if match_id in seen or match_id in ("results", "fixtures", "standings", "next"):
            continue
        tr = link.find_parent("tr")
        if not tr:
            continue
        row_txt = tr.get_text(" ", strip=True)
        if any(flag in row_txt.upper() for flag in ("POSTP", "CANC", "ABAN", "AWA", "WO")):
            continue
        m_ft = re.search(r"\b(\d{1,2})\s*:\s*(\d{1,2})\b", row_txt)
        if not m_ft:
            continue
        fthg, ftag = int(m_ft.group(1)), int(m_ft.group(2))
        hthg, htag = "", ""
        m_ht = re.search(r"\(\s*(\d{1,2})\s*:\s*(\d{1,2})", row_txt[m_ft.end():])
        if m_ht:
            hthg, htag = int(m_ht.group(1)), int(m_ht.group(2))

        home, away = extract_teams_from_link(link, match_slug)
        if not home or not away:
            continue

        seen.add(match_id)
        league = f"{country.replace('-', ' ').title()}: {league_slug.replace('-', ' ').title()}"
        matches.append({
            "id": match_id,
            "href": href,
            "date": target_dt.strftime("%d/%m/%Y"),
            "league": league,
            "home": home,
            "away": away,
            "fthg": fthg,
            "ftag": ftag,
            "hthg": hthg,
            "htag": htag,
        })
    return url, matches


def fetch_batch_with_retry(page, urls):
    for attempt in range(3):
        try:
            resps = batch_fetch_urls_via_browser(page, urls)
        except Exception:
            resps = [{"status": 0, "text": ""} for _ in urls]
        statuses = [r.get("status") for r in resps]
        if 429 in statuses:
            wait_s = 5 * (attempt + 1)
            print(f"Rate limit 429 hit; sleeping {wait_s}s...")
            time.sleep(wait_s)
            continue
        return resps
    return resps


def load_existing_keys(csv_path):
    keys = set()
    if not os.path.exists(csv_path):
        return keys
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            d = (row.get("Date") or "").strip()
            h = (row.get("HomeTeam") or "").strip().lower()
            a = (row.get("AwayTeam") or "").strip().lower()
            if d and h and a:
                keys.add((d, h, a))
    return keys


def append_rows_to_csv(csv_path, rows):
    if not rows:
        return 0
    os.makedirs(os.path.dirname(csv_path) or ".", exist_ok=True)
    file_exists = os.path.exists(csv_path) and os.path.getsize(csv_path) > 0
    with open(csv_path, "a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(CSV_HEADERS)
        for r in rows:
            writer.writerow([
                r["date"],
                r["league"],
                r["home"],
                r["away"],
                r["fthg"],
                r["ftag"],
                r["hthg"],
                r["htag"],
                r["b365h"],
                r["b365d"],
                r["b365a"],
            ])
    return len(rows)


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def main():
    t_start = time.time()
    yesterday_str = (datetime.now(BAKU_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    raw_start = os.environ.get("START_DATE", "").strip() or "2020-01-01"
    raw_end = os.environ.get("END_DATE", "").strip() or yesterday_str

    start_dt = datetime.strptime(raw_start, "%Y-%m-%d")
    end_dt = datetime.strptime(raw_end, "%Y-%m-%d")

    state = load_state()
    if not FORCE_RESTART and state.get("last_completed_date"):
        try:
            last_dt = datetime.strptime(state["last_completed_date"], "%Y-%m-%d")
            if last_dt >= start_dt:
                start_dt = last_dt + timedelta(days=1)
        except Exception:
            pass

    if start_dt > end_dt:
        print(f"All dates up to {end_dt.strftime('%Y-%m-%d')} are already completed!")
        return

    print(
        f"Starting BetExplorer backfill: {start_dt.strftime('%Y-%m-%d')} -> {end_dt.strftime('%Y-%m-%d')} "
        f"(MAX_MINUTES={MAX_MINUTES}, MAX_DAYS={MAX_DAYS or 'unlimited'})"
    )

    seen_keys = load_existing_keys(OUTPUT_CSV)
    print(f"Loaded {len(seen_keys)} existing match rows from {OUTPUT_CSV}.")

    proxy_cfg = parse_proxy_config(PROXY_URL)
    if proxy_cfg:
        print(f"Using proxy: {proxy_cfg['server']}")

    odds_tmpl = None
    arch_tmpl = None
    days_done = 0
    total_added = 0

    with sync_playwright() as p:
        launch_kwargs = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if proxy_cfg:
            launch_kwargs["proxy"] = proxy_cfg
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}, timezone_id="Asia/Baku")
        page = context.new_page()
        page.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font", "stylesheet") else route.continue_())

        cur_dt = start_dt
        while cur_dt <= end_dt:
            elapsed_min = (time.time() - t_start) / 60.0
            if elapsed_min >= MAX_MINUTES:
                print(f"Reached time budget ({elapsed_min:.1f}m >= {MAX_MINUTES}m). Stopping cleanly.")
                break
            if MAX_DAYS > 0 and days_done >= MAX_DAYS:
                print(f"Reached MAX_DAYS={MAX_DAYS}. Stopping cleanly.")
                break

            day_iso = cur_dt.strftime("%Y-%m-%d")
            day_url, day_matches = parse_results_day(page, cur_dt)
            print(f"[{day_iso}] Found {len(day_matches)} finished matches.")

            if day_matches and (odds_tmpl is None):
                odds_tmpl, arch_tmpl, probed_res = discover_odds_endpoints(page, day_matches)
                try:
                    page.goto(day_url, wait_until="domcontentloaded", timeout=35000)
                    page.wait_for_timeout(800)
                except Exception:
                    pass
            else:
                probed_res = {}

            # Filter out matches already saved in CSV
            pending = [
                m for m in day_matches
                if (m["date"], m["home"].lower(), m["away"].lower()) not in seen_keys
            ]

            parsed_odds = dict(probed_res)
            to_fetch = [m for m in pending if m["id"] not in parsed_odds]
            effective_tmpl = odds_tmpl or "/match-odds/{MID}/1/1x2/bestOdds/?lang=en"

            for i in range(0, len(to_fetch), 5):
                chunk = to_fetch[i:i + 5]
                urls = [effective_tmpl.replace("{MID}", m["id"]) for m in chunk]
                resps = fetch_batch_with_retry(page, urls)
                for m, r in zip(chunk, resps):
                    if r.get("status") == 200:
                        res = extract_b365_from_payload(r.get("text", ""))
                        if res:
                            parsed_odds[m["id"]] = res
                time.sleep(0.2)

            # Fetch archive opening odds in batches when arch_tmpl is available
            archive_open_hits = 0
            if arch_tmpl:
                arch_jobs = []
                for m in pending:
                    res = parsed_odds.get(m["id"])
                    if not res:
                        continue
                    opening, oids, has_explicit = res
                    if has_explicit:
                        archive_open_hits += 1
                        continue
                    for idx_o, (oid_val, bid_val, has_arch) in enumerate(oids[:3]):
                        if has_arch and oid_val:
                            arch_jobs.append((m["id"], idx_o, arch_tmpl.replace("{OID}", oid_val).replace("{BID}", bid_val)))

                for i in range(0, len(arch_jobs), 9):
                    chunk = arch_jobs[i:i + 9]
                    resps = fetch_batch_with_retry(page, [u for _, _, u in chunk])
                    updated_mids = set()
                    for (mid, idx_o, _), r in zip(chunk, resps):
                        if r.get("status") == 200:
                            op_val = extract_opening_from_archive_text(r.get("text", ""))
                            if op_val and 1.01 <= op_val <= 99.99:
                                parsed_odds[mid][0][idx_o] = op_val
                                updated_mids.add(mid)
                    archive_open_hits += len(updated_mids)
                    time.sleep(0.2)

            new_rows = []
            for m in pending:
                res = parsed_odds.get(m["id"])
                if not res:
                    continue
                opening = res[0]
                if len(opening) != 3:
                    continue
                k = (m["date"], m["home"].lower(), m["away"].lower())
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                new_rows.append({
                    "date": m["date"],
                    "league": m["league"],
                    "home": m["home"],
                    "away": m["away"],
                    "fthg": m["fthg"],
                    "ftag": m["ftag"],
                    "hthg": m["hthg"],
                    "htag": m["htag"],
                    "b365h": opening[0],
                    "b365d": opening[1],
                    "b365a": opening[2],
                })

            added = append_rows_to_csv(OUTPUT_CSV, new_rows)
            total_added += added
            days_done += 1

            state["last_completed_date"] = day_iso
            state["total_rows"] = len(seen_keys)
            state["updated_at"] = datetime.now(BAKU_TZ).strftime("%Y-%m-%d %H:%M:%S")
            save_state(state)

            print(
                f"[{day_iso}] Saved {added} matches (Bet365 archive-open: {archive_open_hits}/{added}). "
                f"Total DB rows: {len(seen_keys)}"
            )
            cur_dt += timedelta(days=1)

        browser.close()

    print(f"Run finished: processed {days_done} days, added {total_added} matches. Total DB rows: {len(seen_keys)}")


if __name__ == "__main__":
    main()
