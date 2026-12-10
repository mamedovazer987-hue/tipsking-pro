import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_JSON = os.environ.get("OUTPUT_UPCOMING_JSON", "data/bugun_oyunlar.json")
PROXY_URL = os.environ.get("PROXY_URL", "").strip()


def parse_proxy_config(raw):
    raw = (raw or "").strip()
    if not raw:
        return None
    # Support Webshare "ip:port:user:pass" format as well as "http://user:pass@ip:port"
    if "://" not in raw and raw.count(":") == 3:
        host, port, user, pwd = raw.split(":", 3)
        return {"server": f"http://{host}:{port}", "username": user, "password": pwd}
    if "://" not in raw:
        raw = "http://" + raw
    from urllib.parse import urlparse
    u = urlparse(raw)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        cfg["username"] = u.username
    if u.password:
        cfg["password"] = u.password
    return cfg
MAX_PER_DAY = int(os.environ.get("MAX_UPCOMING_PER_DAY", "350"))
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
MATCH_HREF_RE = re.compile(r"^/(?:football|soccer)/([^/]+)/([^/]+)/([^/]+)/([A-Za-z0-9]{6,12})/?$")
ODD_RE = re.compile(r"^\d{1,2}\.\d{2}$")


def extract_b365_opening_from_odds_json(data):
    html = data.get("odds", "") if isinstance(data, dict) else ""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tr in soup.select("tr"):
        tr_raw = str(tr).lower()
        is_b365 = (
            "bet365" in tr_raw
            or "l16" in tr_raw
            or 'data-bid="16"' in tr_raw
        )
        if not is_b365:
            continue

        opening = []
        current = []
        cells = tr.select("td[data-opening-odd], td[data-odd], td.table-main__detail-odds")
        if not cells:
            cells = tr.select("[data-opening-odd], [data-odd]")
        for td in cells[:3]:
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
        print(f"Attempt {attempt + 1} returned small HTML ({len(html)} bytes), waiting 5s...")
        page.wait_for_timeout(5000)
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


def extract_time_from_row(link):
    tr = link.find_parent("tr")
    nodes = [tr] if tr else []
    node = link
    for _ in range(4):
        if not node or not node.parent:
            break
        node = node.parent
        if node not in nodes:
            nodes.append(node)

    for container in nodes:
        if not container:
            continue
        for sel in (".table-main__time", "[class*='time']", "time"):
            el = container.select_one(sel)
            if el:
                m_t = re.search(r"\b([01]?\d|2[0-3]):[0-5]\d\b", el.get_text(" ", strip=True))
                if m_t:
                    return m_t.group(0)
        m_t = re.search(r"\b([01]?\d|2[0-3]):[0-5]\d\b", container.get_text(" ", strip=True))
        if m_t:
            return m_t.group(0)
    return ""


def extract_odds_from_row(link):
    # Walk up up to 4 parent levels to find the match row container holding 3 odds
    node = link
    for _ in range(4):
        if not node or not node.parent:
            break
        node = node.parent
        # Check data-odd attributes first
        attr_odds = []
        for el in node.select("[data-odd]"):
            try:
                v = round(float(el.get("data-odd")), 2)
                if 1.01 <= v <= 99.99:
                    attr_odds.append(v)
            except (TypeError, ValueError):
                pass
        if len(attr_odds) >= 3:
            return attr_odds[:3]

        # Check visible decimal odd strings like 1.85, 3.40, 4.20
        text_odds = []
        for el in node.find_all(["a", "span", "div", "td", "button"]):
            if el.find(["a", "span", "div", "td", "button"]):
                continue
            t = el.get_text(" ", strip=True)
            if ODD_RE.match(t):
                v = round(float(t), 2)
                if 1.01 <= v <= 99.99:
                    text_odds.append(v)
        if len(text_odds) >= 3:
            return text_odds[:3]
    return None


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
        kickoff = extract_time_from_row(link)

        page_odds = extract_odds_from_row(link)
        candidates.append((kickoff, league, home, away, match_id, page_odds))

    print(f"Found {len(candidates)} candidate matches for {day_label}.")
    day_matches = []
    date_str = target_dt.strftime("%d.%m.%Y")
    api_blocked = False
    consec_429 = 0
    b365_count = 0
    logged_sample = False

    for kickoff, league, home, away, match_id, page_odds in candidates:
        if len(day_matches) >= MAX_PER_DAY:
            break

        opening = None
        current = None
        is_b365 = False

        if not api_blocked:
            try:
                r = fetch_odds_via_browser(page, match_id)
                if r.get("status") == 200:
                    consec_429 = 0
                    data = json.loads(r.get("text", "{}"))
                    res = extract_b365_opening_from_odds_json(data)
                    if res:
                        opening, current = res
                        is_b365 = True
                        b365_count += 1
                    if not logged_sample:
                        logged_sample = True
                        print(f"Sample /match-odds/ ({home}-{away}, time={kickoff!r}): status=200, b365={is_b365}, open={opening}, cur={current}")
                        if not is_b365:
                            print("Sample odds HTML snippet:", str(data.get("odds", ""))[:300])
                elif r.get("status") == 429:
                    consec_429 += 1
                    if consec_429 >= 3:
                        print("BetExplorer /match-odds/ returned 429 x3; using page 1X2 odds for remaining matches.")
                        api_blocked = True
                    else:
                        time.sleep(1.5)
                else:
                    if not logged_sample:
                        logged_sample = True
                        print(f"Sample /match-odds/ ({home}-{away}): status={r.get('status')}")
            except Exception as exc:
                if not logged_sample:
                    logged_sample = True
                    print(f"Sample /match-odds/ error: {exc}")
            time.sleep(0.35)

        if not opening and page_odds:
            opening = page_odds
            current = page_odds

        if not opening:
            continue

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
            "b365": is_b365,
        })

    print(f"Bet365 opening odds extracted for {b365_count}/{len(day_matches)} matches ({day_label}).")

    print(f"Collected {len(day_matches)} matches for {day_label}.")
    return day_matches


def scrape_upcoming():
    now_baku = datetime.now(BAKU_TZ)
    today_dt = now_baku
    tomorrow_dt = now_baku + timedelta(days=1)

    matches = []
    seen_ids = set()

    proxy_cfg = parse_proxy_config(PROXY_URL)
    if proxy_cfg:
        print(f"Using proxy server: {proxy_cfg['server']}")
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

        matches.extend(scrape_day(page, today_dt, "today", "Bu gün", seen_ids))
        matches.extend(scrape_day(page, tomorrow_dt, "tomorrow", "Sabah", seen_ids))

        browser.close()

    # Preserve earliest opening odds if OUTPUT_JSON already has matches from earlier today
    prev_open = {}
    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as pf:
                old_data = json.load(pf)
            for om in old_data.get("matches", []):
                k = (om.get("date", ""), str(om.get("home", "")).lower(), str(om.get("away", "")).lower())
                if om.get("b365") and om.get("open1") and om.get("openX") and om.get("open2"):
                    prev_open[k] = (om["open1"], om["openX"], om["open2"])
        except Exception:
            pass

    for m in matches:
        k = (m.get("date", ""), str(m.get("home", "")).lower(), str(m.get("away", "")).lower())
        if not m.get("b365") and k in prev_open:
            m["open1"], m["openX"], m["open2"] = prev_open[k]
            m["b365"] = True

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
    print(f"Saved {len(matches)} total 2-day matches to {OUTPUT_JSON}")


if __name__ == "__main__":
    scrape_upcoming()
