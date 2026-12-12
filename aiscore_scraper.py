import csv
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

OUTPUT_CSV = os.environ.get("AISCORE_OUTPUT_CSV", "data/aiscore_baza.csv")
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
START_DATE = os.environ.get("START_DATE", "").strip()
END_DATE = os.environ.get("END_DATE", "").strip()
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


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


def probe_aiscore_day(page, dt):
    ymd = dt.strftime("%Y%m%d")
    url = f"https://www.aiscore.com/football/{ymd}"
    print(f"Opening AiScore day page: {url}")
    json_hits = []

    def on_response(resp):
        u = resp.url
        ct = (resp.headers.get("content-type") or "").lower()
        if resp.status == 200 and ("json" in ct or "api" in u.lower()):
            if any(x in u.lower() for x in ("google", "analytics", "sentry", "gtag", "facebook")):
                return
            try:
                txt = resp.text()
                if len(txt) > 100:
                    json_hits.append((u, txt))
            except Exception:
                pass

    page.on("response", on_response)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(5000)
    except Exception as exc:
        print("Page goto note:", exc)
    page.remove_listener("response", on_response)

    print(f"Page title: {page.title()!r}, captured JSON endpoints: {len(json_hits)}")
    for u, txt in json_hits[:8]:
        print(f"  JSON URL: {u} (len={len(txt)}) sample={txt[:200]!r}")

    # Also check first match link on the page to inspect match odds API
    match_href = None
    try:
        links = page.locator("a[href*='/match-']").all()
        for lk in links[:5]:
            hf = lk.get_attribute("href")
            if hf:
                match_href = hf
                break
    except Exception:
        pass

    if match_href:
        m_url = match_href if match_href.startswith("http") else f"https://www.aiscore.com{match_href}"
        odds_url = m_url.rstrip("/") + "/odds"
        print(f"Probing sample match odds page: {odds_url}")
        m_hits = []

        def on_m_resp(resp):
            u = resp.url
            ct = (resp.headers.get("content-type") or "").lower()
            if resp.status == 200 and ("json" in ct or "api" in u.lower()):
                if any(x in u.lower() for x in ("google", "analytics", "sentry", "gtag", "facebook")):
                    return
                try:
                    txt = resp.text()
                    if len(txt) > 50:
                        m_hits.append((u, txt))
                except Exception:
                    pass

        page.on("response", on_m_resp)
        try:
            page.goto(odds_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(4500)
        except Exception as exc:
            print("Match odds goto note:", exc)
        page.remove_listener("response", on_m_resp)

        print(f"Sample match JSON endpoints: {len(m_hits)}")
        for u, txt in m_hits[:8]:
            if any(k in txt.lower() for k in ("bet365", "odd", "1x2", "eu", "asia", "bs", "init")):
                print(f"  MATCH JSON: {u} (len={len(txt)}) sample={txt[:260]!r}")
    else:
        print("No /match- link found on day page; HTML len=", len(page.content()))


def main():
    now_baku = datetime.now(BAKU_TZ)
    target_dt = now_baku - timedelta(days=1)
    if END_DATE:
        try:
            target_dt = datetime.strptime(END_DATE, "%Y-%m-%d").replace(tzinfo=BAKU_TZ)
        except Exception:
            pass

    proxy_cfg = parse_proxy_config(PROXY_URL)
    if proxy_cfg:
        print(f"Using proxy: {proxy_cfg['server']}")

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
        page.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_())

        probe_aiscore_day(page, target_dt)
        browser.close()


if __name__ == "__main__":
    main()
