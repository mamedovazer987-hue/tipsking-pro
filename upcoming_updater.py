import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

OUTPUT_JSON = os.environ.get("OUTPUT_UPCOMING_JSON", "data/bugun_oyunlar.json")
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
MAX_PER_DAY = int(os.environ.get("MAX_UPCOMING_PER_DAY", "750"))
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
MATCH_HREF_RE = re.compile(r"^/(?:football|soccer)/([^/]+)/([^/]+)/([^/]+)/([A-Za-z0-9]{6,12})/?$")
ODD_RE = re.compile(r"^\d{1,2}\.\d{2}$")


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


_LOGGED_B365_TR = False


_LOGGED_B365_TR = False


def extract_b365_from_html(html):
    global _LOGGED_B365_TR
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

        cells = tr.select("td.table-main__detail-odds, td[data-opening-odd], td[data-odd]")
        if not cells:
            cells = tr.select("[data-opening-odd], [data-odd]")
        opening = []
        current = []
        oids = []
        for td in cells[:3]:
            raw_open = None
            for attr_name in ("data-opening-odd", "data-open-odd", "data-opening", "opening-odd"):
                if td.get(attr_name):
                    raw_open = td.get(attr_name)
                    break
                child = td.select_one(f"[{attr_name}]")
                if child and child.get(attr_name):
                    raw_open = child.get(attr_name)
                    break
            cur_el = td if td.get("data-odd") else td.select_one("[data-odd]")
            raw_cur = (cur_el.get("data-odd") if cur_el else None) or td.get_text(" ", strip=True)
            if not raw_open:
                raw_open = raw_cur
            try:
                opening.append(round(float(raw_open), 2))
            except (TypeError, ValueError):
                pass
            try:
                current.append(round(float(raw_cur), 2))
            except (TypeError, ValueError):
                pass
            oid = td.get("data-oid") or (cur_el.get("data-oid") if cur_el else None)
            has_arch = "js-has-aodds" in (td.get("class") or [])
            oids.append((oid, td.get("data-bid") or "16", has_arch))

        if len(opening) == 3:
            return opening, (current if len(current) == 3 else opening), oids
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
    # Try JSON first
    if text.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(text)
            # Look for list of movements or opening odd field
            if isinstance(obj, dict):
                for k in ("openingOdd", "opening", "open", "firstOdd"):
                    if k in obj:
                        return round(float(obj[k]), 2)
                for k in ("odds", "history", "movements", "data", "items"):
                    if isinstance(obj.get(k), list) and obj[k]:
                        last_or_first = obj[k][-1]
                        if isinstance(last_or_first, dict):
                            for ok in ("odd", "value", "o"):
                                if ok in last_or_first:
                                    return round(float(last_or_first[ok]), 2)
        except Exception:
            pass
    # HTML / text fallback: find all decimal odds; in BetExplorer archive table, bottom/last odd is opening odd
    found = re.findall(r"\b(\d{1,2}\.\d{2})\b", BeautifulSoup(text, "html.parser").get_text(" ", strip=True))
    if found:
        try:
            return round(float(found[-1]), 2)
        except Exception:
            pass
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

    parent = link.parent
    if parent:
        p_texts = [
            s.get_text(" ", strip=True)
            for s in parent.select("span, div, p")
            if s.get_text(" ", strip=True)
            and not s.find(["span", "div", "p"])
            and not s.get_text(" ", strip=True).isdigit()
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
    node = link
    for _ in range(4):
        if not node or not node.parent:
            break
        node = node.parent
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


def discover_odds_endpoint(page, match_href, match_id):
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
    dom_tooltip = ""
    try:
        page.goto(full_url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(2500)
        try:
            cell = page.locator("tr[data-bid='16'] td.js-has-aodds").first
            if cell.count() > 0:
                hover_oid = cell.get_attribute("data-oid")
                hover_bid = cell.get_attribute("data-bid") or "16"
                cell.scroll_into_view_if_needed()
                cell.hover()
                page.wait_for_timeout(1500)
                if hover_oid:
                    tip = page.locator(f"#{hover_oid}-{hover_bid}, .archiveOdds__tooltip, [class*='tooltip']").first
                    if tip.count() > 0:
                        dom_tooltip = tip.inner_text()
        except Exception as exc:
            print("Hover check note:", exc)
    except Exception:
        pass
    page.remove_listener("response", on_response)

    template = None
    first_res = None
    for u, txt in captured:
        res = extract_b365_from_payload(txt)
        if res:
            first_res = res
            if match_id in u:
                template = u.replace(match_id, "{MID}")
            break

    if not first_res:
        first_res = extract_b365_from_html(page.content())

    arch_template = None
    if archive_captured:
        print("Archive XHRs captured:", [(u, txt[:220]) for u, txt in archive_captured[:3]])
        for u, _ in archive_captured:
            if hover_oid and hover_oid in u:
                arch_template = u.replace(hover_oid, "{OID}")
                if hover_bid and f"/{hover_bid}/" in arch_template:
                    arch_template = arch_template.replace(f"/{hover_bid}/", "/{BID}/")
                break
    else:
        print(f"No Archive XHR on hover (hover_oid={hover_oid}, dom_tooltip={dom_tooltip[:180]!r})")

    print(f"Discovered odds endpoint: {template or 'DOM-only'}, archive_tmpl={arch_template}, first_b365={first_res is not None}")
    return template, arch_template, first_res


def fetch_url_via_browser(page, url):
    return page.evaluate(
        """async (targetUrl) => {
            try {
                const res = await fetch(targetUrl, {
                    headers: { "X-Requested-With": "XMLHttpRequest" },
                    credentials: "same-origin"
                });
                const text = await res.text();
                return { status: res.status, text };
            } catch (e) {
                return { status: 0, text: String(e) };
            }
        }""",
        url,
    )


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


def scrape_results_for_day(page, target_dt):
    url = (
        f"https://www.betexplorer.com/results/football/"
        f"?year={target_dt.year}&month={target_dt.month:02d}&day={target_dt.day:02d}"
    )
    print(f"Fetching results ({target_dt.strftime('%d.%m.%Y')}): {url}")
    html = fetch_page_html(page, url)
    soup = BeautifulSoup(html, "html.parser")
    results_by_id = {}
    results_by_name = {}
    for link in soup.find_all("a", href=True):
        href = link["href"].split("#")[0].split("?")[0]
        m = MATCH_HREF_RE.match(href)
        if not m:
            continue
        match_id = m.group(4)
        tr = link.find_parent("tr")
        if not tr:
            continue
        row_txt = tr.get_text(" ", strip=True)
        if any(flag in row_txt.upper() for flag in ("POSTP", "CANC", "ABAN", "AWA")):
            continue
        m_ft = re.search(r"\b(\d{1,2})\s*:\s*(\d{1,2})\b", row_txt)
        if not m_ft:
            continue
        fthg, ftag = int(m_ft.group(1)), int(m_ft.group(2))
        hthg, htag = "", ""
        m_ht = re.search(r"\(\s*(\d{1,2})\s*:\s*(\d{1,2})", row_txt[m_ft.end():])
        if m_ht:
            hthg, htag = int(m_ht.group(1)), int(m_ht.group(2))
        home, away = extract_teams_from_link(link, m.group(3))
        rec = {
            "fthg": fthg,
            "ftag": ftag,
            "hthg": hthg,
            "htag": htag,
            "date": target_dt.strftime("%d.%m.%Y"),
        }
        results_by_id[match_id] = rec
        if home and away:
            results_by_name[(target_dt.strftime("%d.%m.%Y"), home.lower(), away.lower())] = rec
    print(f"Parsed {len(results_by_id)} finished scores for {target_dt.strftime('%d.%m.%Y')}.")
    return results_by_id, results_by_name


def append_finished_to_xlsx(finished_items, results_by_id, results_by_name):
    if not finished_items or not results_by_id:
        return 0
    try:
        import openpyxl
    except ImportError:
        print("openpyxl not installed; skipping yeni_oyunlar.xlsx append.")
        return 0

    xlsx_path = os.environ.get("OUTPUT_YENI_XLSX", "data/yeni_oyunlar.xlsx")
    os.makedirs(os.path.dirname(xlsx_path) or ".", exist_ok=True)
    default_cols = ["Date", "League", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "HTHG", "HTAG", "B365H", "B365D", "B365A"]

    if os.path.exists(xlsx_path):
        wb = openpyxl.load_workbook(xlsx_path)
        ws = wb.active
        headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws.iter_rows(min_row=1, max_row=1), [])]
        if not any(headers):
            headers = default_cols
            ws.append(headers)
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        headers = default_cols
        ws.append(headers)

    col_idx = {h.lower(): i for i, h in enumerate(headers) if h}
    d_i = col_idx.get("date", col_idx.get("tarix", 0))
    h_i = col_idx.get("hometeam", col_idx.get("home", 2))
    a_i = col_idx.get("awayteam", col_idx.get("away", 3))

    fthg_i = col_idx.get("fthg")
    ftag_i = col_idx.get("ftag")
    hthg_i = col_idx.get("hthg")
    htag_i = col_idx.get("htag")
    o1_i = col_idx.get("b365h", col_idx.get("odd1"))
    ox_i = col_idx.get("b365d", col_idx.get("odd2"))
    o2_i = col_idx.get("b365a", col_idx.get("odd3"))

    existing_rows = list(ws.iter_rows(min_row=2, values_only=True))
    cleaned_rows = []
    seen = set()
    cleaned_count = 0

    for row in existing_rows:
        if not row:
            continue
        row_l = list(row)
        dv = str(row_l[d_i] or "").strip() if d_i < len(row_l) else ""
        if hasattr(row_l[d_i], "strftime") if d_i < len(row_l) else False:
            dv = row_l[d_i].strftime("%d/%m/%Y")
        dv = dv.replace(".", "/")
        if d_i < len(row_l):
            row_l[d_i] = dv
        hv = str(row_l[h_i] or "").strip().lower() if h_i < len(row_l) else ""
        av = str(row_l[a_i] or "").strip().lower() if a_i < len(row_l) else ""
        if not hv or not av:
            cleaned_count += 1
            continue
        key = (dv, hv, av)
        if key in seen:
            cleaned_count += 1
            continue
        # Validate odds and scores
        bad_row = False
        for oi in (o1_i, ox_i, o2_i):
            if oi is not None and oi < len(row_l):
                try:
                    ov = float(row_l[oi])
                    if not (1.01 <= ov <= 99.99):
                        bad_row = True
                        break
                except (TypeError, ValueError):
                    bad_row = True
                    break
        if bad_row:
            cleaned_count += 1
            continue
        if (
            fthg_i is not None and ftag_i is not None
            and fthg_i < len(row_l) and ftag_i < len(row_l)
            and hthg_i is not None and htag_i is not None
            and hthg_i < len(row_l) and htag_i < len(row_l)
        ):
            try:
                fh = int(row_l[fthg_i]); fa = int(row_l[ftag_i])
                if row_l[hthg_i] not in ("", None) and row_l[htag_i] not in ("", None):
                    hh = int(row_l[hthg_i]); ha = int(row_l[htag_i])
                    if hh < 0 or ha < 0 or hh > fh or ha > fa:
                        row_l[hthg_i] = ""
                        row_l[htag_i] = ""
                        cleaned_count += 1
            except (TypeError, ValueError):
                pass
        seen.add(key)
        cleaned_rows.append(row_l)

    if cleaned_count > 0:
        ws.delete_rows(2, ws.max_row)
        for cr in cleaned_rows:
            ws.append(cr)
        print(f"Self-heal: cleaned {cleaned_count} duplicate/invalid rows in {xlsx_path}")

    added = 0
    for item in finished_items:
        mid = item.get("id", "")
        dt_dot = item.get("date", "")
        dt_slash = dt_dot.replace(".", "/")
        home = str(item.get("home", "")).strip()
        away = str(item.get("away", "")).strip()
        if not home or not away:
            continue
        key = (dt_slash, home.lower(), away.lower())
        if key in seen:
            continue

        sc = results_by_id.get(mid) or results_by_name.get((dt_dot, home.lower(), away.lower()))
        if not sc:
            continue
        if sc["hthg"] != "" and sc["htag"] != "":
            if int(sc["hthg"]) > int(sc["fthg"]) or int(sc["htag"]) > int(sc["ftag"]):
                sc["hthg"], sc["htag"] = "", ""

        o1, ox, o2 = item.get("open1"), item.get("openX"), item.get("open2")
        try:
            if not (1.01 <= float(o1) <= 99.99 and 1.01 <= float(ox) <= 99.99 and 1.01 <= float(o2) <= 99.99):
                continue
        except (TypeError, ValueError):
            continue

        row_map = {
            "date": dt_slash,
            "tarix": dt_slash,
            "league": item.get("league", ""),
            "liqa": item.get("league", ""),
            "div": item.get("league", ""),
            "hometeam": home,
            "home": home,
            "awayteam": away,
            "away": away,
            "fthg": sc["fthg"],
            "ftag": sc["ftag"],
            "hthg": sc["hthg"],
            "htag": sc["htag"],
            "b365h": o1,
            "b365d": ox,
            "b365a": o2,
            "odd1": o1,
            "odd2": ox,
            "odd3": o2,
        }
        new_row = [row_map.get(h.lower(), "") for h in headers]
        ws.append(new_row)
        seen.add(key)
        added += 1

    if added > 0 or cleaned_count > 0 or not os.path.exists(xlsx_path):
        wb.save(xlsx_path)
    wb.close()
    print(f"Auto-added {added} finished matches with scores to {xlsx_path}")
    return added


def scrape_dropping_odds(page):
    drops = {}
    url = "https://www.betexplorer.com/football/dropping-odds/"
    print(f"Fetching dropping odds: {url}")
    html = fetch_page_html(page, url)
    soup = BeautifulSoup(html, "html.parser")
    for link in soup.find_all("a", href=True):
        href = link["href"].split("#")[0].split("?")[0]
        m = MATCH_HREF_RE.match(href)
        if not m:
            continue
        match_id = m.group(4)
        tr = link.find_parent("tr")
        if not tr:
            continue
        row_txt = tr.get_text(" ", strip=True)
        m_pct = re.search(r"(\d{1,2})\s*%", row_txt)
        if not m_pct:
            continue
        drop_pct = float(m_pct.group(1))
        drop_side = "1"
        tds = tr.select("td")
        for idx, td in enumerate(tds):
            td_txt = td.get_text(" ", strip=True)
            if "Drop" in td_txt or "%" in td_txt:
                # In BetExplorer dropping-odds table: 0=match, 1=Drop%, 2=1, 3=X, 4=2
                if idx == 2:
                    drop_side = "1"
                elif idx == 3:
                    drop_side = "X"
                elif idx == 4:
                    drop_side = "2"
        drops[match_id] = {"dropSide": drop_side, "dropPct": drop_pct}
    print(f"Found {len(drops)} matches on BetExplorer dropping-odds page.")
    return drops


def scrape_day(page, target_dt, day_key, day_label, seen_ids, odds_template_box, drops_map):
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
        candidates.append((kickoff, league, home, away, match_id, href, page_odds))

    print(f"Found {len(candidates)} candidate matches for {day_label}.")

    if candidates and odds_template_box["template"] is None and not odds_template_box["probed"]:
        odds_template_box["probed"] = True
        for _, _, _, _, probe_id, probe_href, _ in candidates[:5]:
            tmpl, arch_tmpl, first_res = discover_odds_endpoint(page, probe_href, probe_id)
            if tmpl and not odds_template_box["template"]:
                odds_template_box["template"] = tmpl
            if arch_tmpl and not odds_template_box["arch_template"]:
                odds_template_box["arch_template"] = arch_tmpl
            if first_res and not odds_template_box["first_res"]:
                odds_template_box["first_id"] = probe_id
                odds_template_box["first_res"] = first_res
            if odds_template_box["template"] and odds_template_box["arch_template"]:
                break
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(1000)
        except Exception:
            pass

    day_matches = []
    date_str = target_dt.strftime("%d.%m.%Y")
    api_blocked = False
    consec_429 = 0
    b365_count = 0
    logged_sample = False

    capped = candidates[:MAX_PER_DAY]
    batch_results = {}
    if not api_blocked:
        to_fetch = [
            c for c in capped
            if not (c[4] == odds_template_box.get("first_id") and odds_template_box.get("first_res"))
        ]
        tmpl = odds_template_box.get("template")
        for b_start in range(0, len(to_fetch), 3):
            if api_blocked:
                break
            chunk = to_fetch[b_start:b_start + 3]
            urls = [
                (tmpl.replace("{MID}", c[4]) if tmpl else f"/gres/ajax/matchodds.php?p=1&e={c[4]}&b=1x2")
                for c in chunk
            ]
            try:
                resps = batch_fetch_urls_via_browser(page, urls)
            except Exception:
                resps = [{"status": 0, "text": ""} for _ in chunk]
            for c, r in zip(chunk, resps):
                batch_results[c[4]] = r
                if r.get("status") == 429:
                    consec_429 += 1
                    if consec_429 >= 5:
                        print("BetExplorer odds endpoint returned 429; using page 1X2 odds for remaining.")
                        api_blocked = True
                elif r.get("status") == 200:
                    consec_429 = 0
            time.sleep(0.35)

        failed_retry = [c for c in to_fetch if batch_results.get(c[4], {}).get("status") != 200]
        if failed_retry and not api_blocked:
            print(f"Self-heal: retrying {len(failed_retry)} failed odds requests...")
            time.sleep(2.5)
            for b_start in range(0, len(failed_retry), 3):
                chunk = failed_retry[b_start:b_start + 3]
                urls = [
                    (tmpl.replace("{MID}", c[4]) if tmpl else f"/gres/ajax/matchodds.php?p=1&e={c[4]}&b=1x2")
                    for c in chunk
                ]
                try:
                    resps = batch_fetch_urls_via_browser(page, urls)
                    for c, r in zip(chunk, resps):
                        if r.get("status") == 200:
                            batch_results[c[4]] = r
                except Exception:
                    pass
                time.sleep(0.4)

    for kickoff, league, home, away, match_id, href, page_odds in capped:
        opening = None
        current = None
        is_b365 = False
        oids = []
        if match_id == odds_template_box.get("first_id") and odds_template_box.get("first_res"):
            opening, current, oids = odds_template_box["first_res"]
            is_b365 = True
            b365_count += 1
        elif match_id in batch_results:
            r = batch_results[match_id]
            if r.get("status") == 200:
                res = extract_b365_from_payload(r.get("text", ""))
                if res:
                    opening, current, oids = res
                    is_b365 = True
                    b365_count += 1
                elif not logged_sample:
                    logged_sample = True
                    print(f"Sample odds endpoint ({home}-{away}, time={kickoff!r}): status=200, b365=False")
            elif not logged_sample:
                logged_sample = True
                print(f"Sample odds endpoint ({home}-{away}, time={kickoff!r}): status={r.get('status')}")

        if is_b365 and oids and odds_template_box.get("arch_template"):
            arch_tmpl = odds_template_box["arch_template"]
            for idx_o, (oid_val, bid_val, has_arch) in enumerate(oids[:3]):
                if has_arch and oid_val:
                    a_url = arch_tmpl.replace("{OID}", oid_val).replace("{BID}", bid_val)
                    try:
                        ar = fetch_url_via_browser(page, a_url)
                        if ar.get("status") == 200:
                            op_val = extract_opening_from_archive_text(ar.get("text", ""))
                            if op_val and 1.01 <= op_val <= 99.99:
                                opening[idx_o] = op_val
                    except Exception:
                        pass

        if not opening and page_odds:
            opening = page_odds
            current = page_odds

        if not opening:
            continue

        seen_ids.add(match_id)
        item = {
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
        }
        if match_id in drops_map:
            item["dropSide"] = drops_map[match_id]["dropSide"]
            item["dropPct"] = drops_map[match_id]["dropPct"]
        day_matches.append(item)

    print(f"Bet365 opening odds extracted for {b365_count}/{len(day_matches)} matches ({day_label}).")
    print(f"Collected {len(day_matches)} matches for {day_label}.")
    return day_matches


def parse_kickoff_ts(date_str, time_str):
    try:
        if not date_str or not time_str:
            return None
        dt = datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
        return int(dt.replace(tzinfo=BAKU_TZ).timestamp())
    except Exception:
        return None


def scrape_upcoming():
    now_baku = datetime.now(BAKU_TZ)
    today_dt = now_baku
    tomorrow_dt = now_baku + timedelta(days=1)

    matches = []
    seen_ids = set()
    odds_template_box = {"probed": False, "template": None, "arch_template": None, "first_id": None, "first_res": None}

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

        drops_map = scrape_dropping_odds(page)
        matches.extend(scrape_day(page, today_dt, "today", "Bu gün", seen_ids, odds_template_box, drops_map))
        matches.extend(scrape_day(page, tomorrow_dt, "tomorrow", "Sabah", seen_ids, odds_template_box, drops_map))

        res_by_id = {}
        res_by_name = {}
        for r_dt in (now_baku - timedelta(days=1), now_baku):
            try:
                r_id, r_nm = scrape_results_for_day(page, r_dt)
                res_by_id.update(r_id)
                res_by_name.update(r_nm)
            except Exception as exc:
                print(f"Results scrape error: {exc}")

        browser.close()

    now_ts = int(now_baku.timestamp())
    prev_open = {}
    old_matches = []
    old_finished = []
    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as pf:
                old_data = json.load(pf)
            old_matches = old_data.get("matches", [])
            old_finished = old_data.get("finished", [])
            for om in old_matches + old_finished:
                k = (om.get("date", ""), str(om.get("home", "")).lower(), str(om.get("away", "")).lower())
                if om.get("b365") and om.get("open1") and om.get("openX") and om.get("open2"):
                    prev_open[k] = (om["open1"], om["openX"], om["open2"])
        except Exception:
            pass

    active_matches = []
    finished_map = {}

    for fm in old_finished:
        k = (fm.get("date", ""), str(fm.get("home", "")).lower(), str(fm.get("away", "")).lower())
        fts = fm.get("finishedTs") or fm.get("kickoffTs") or parse_kickoff_ts(fm.get("date", ""), fm.get("time", "")) or now_ts
        if now_ts - fts <= 86400:
            fm["finishedTs"] = fts
            finished_map[k] = fm

    new_keys = set()
    for m in matches:
        k = (m.get("date", ""), str(m.get("home", "")).lower(), str(m.get("away", "")).lower())
        new_keys.add(k)
        if not m.get("b365") and k in prev_open:
            m["open1"], m["openX"], m["open2"] = prev_open[k]
            m["b365"] = True
        kts = parse_kickoff_ts(m.get("date", ""), m.get("time", ""))
        if kts:
            m["kickoffTs"] = kts
        if kts and (now_ts - kts >= 7200):
            if now_ts - kts <= 86400:
                m["finishedTs"] = kts
                finished_map[k] = m
        else:
            active_matches.append(m)

    for om in old_matches:
        k = (om.get("date", ""), str(om.get("home", "")).lower(), str(om.get("away", "")).lower())
        if k not in new_keys and k not in finished_map:
            fts = om.get("kickoffTs") or parse_kickoff_ts(om.get("date", ""), om.get("time", "")) or now_ts
            if now_ts - fts <= 86400:
                om["finishedTs"] = fts
                finished_map[k] = om

    active_matches.sort(key=lambda x: (
        0 if x.get("day") == "today" else 1,
        x.get("kickoffTs") or 9999999999,
        x.get("time") or "99:99",
    ))
    finished_list = sorted(finished_map.values(), key=lambda x: x.get("finishedTs") or 0, reverse=True)

    os.makedirs(os.path.dirname(OUTPUT_JSON) or ".", exist_ok=True)
    payload = {
        "date": f"{today_dt.strftime('%d.%m.%Y')} - {tomorrow_dt.strftime('%d.%m.%Y')}",
        "days": [today_dt.strftime("%d.%m.%Y"), tomorrow_dt.strftime("%d.%m.%Y")],
        "updatedAt": now_baku.strftime("%d.%m.%Y %H:%M"),
        "count": len(active_matches),
        "matches": active_matches,
        "finished": finished_list,
    }
    if len(active_matches) == 0 and len(finished_list) == 0 and (old_matches or old_finished):
        print("Self-heal guard: empty scrape detected; keeping previous JSON intact.")
    else:
        with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    print(f"Saved {len(active_matches)} active + {len(finished_list)} finished matches to {OUTPUT_JSON}")
    append_finished_to_xlsx(finished_list + active_matches, res_by_id, res_by_name)


if __name__ == "__main__":
    scrape_upcoming()
