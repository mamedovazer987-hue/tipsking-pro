import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from curl_cffi import requests as cf_requests
from playwright.sync_api import sync_playwright

PROXY_URL = os.environ.get("PROXY_URL", "").strip()
END_DATE = os.environ.get("END_DATE", "").strip()
BAKU_TZ = timezone(timedelta(hours=4))
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)


def parse_proxy_url(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if "://" not in raw and raw.count(":") == 3:
        host, port, user, pwd = raw.split(":", 3)
        return f"http://{user}:{pwd}@{host}:{port}", {"server": f"http://{host}:{port}", "username": user, "password": pwd}
    if "://" not in raw:
        raw = "http://" + raw
    u = urlparse(raw)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        cfg["username"] = u.username
    if u.password:
        cfg["password"] = u.password
    return raw, cfg


def main():
    now_baku = datetime.now(BAKU_TZ)
    dt = now_baku - timedelta(days=1)
    if END_DATE:
        try:
            dt = datetime.strptime(END_DATE, "%Y-%m-%d").replace(tzinfo=BAKU_TZ)
        except Exception:
            pass
    ymd = dt.strftime("%Y%m%d")

    proxy_str, proxy_cfg = parse_proxy_url(PROXY_URL)
    proxies = {"http": proxy_str, "https": proxy_str} if proxy_str else None

    print("=== TEST 1: curl_cffi (Chrome TLS) ===")
    for test_url in [
        f"https://m.aiscore.com/football/{ymd}",
        f"https://www.aiscore.com/football/{ymd}",
    ]:
        try:
            r = cf_requests.get(test_url, impersonate="chrome124", proxies=proxies, timeout=25)
            blocked = "just a moment" in r.text.lower() or "turnstile" in r.text.lower()
            print(f"curl_cffi {test_url} -> status={r.status_code}, len={len(r.text)}, cf_blocked={blocked}")
        except Exception as e:
            print(f"curl_cffi {test_url} -> error: {e}")

    print("=== TEST 2: Playwright m.aiscore.com ===")
    with sync_playwright() as p:
        launch_kwargs = {"headless": True, "args": ["--disable-blink-features=AutomationControlled"]}
        if proxy_cfg:
            launch_kwargs["proxy"] = proxy_cfg
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(user_agent=UA, viewport={"width": 390, "height": 844}, timezone_id="Asia/Baku")
        page = context.new_page()
        page.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_())

        hits = []
        def on_resp(resp):
            u = resp.url
            ct = (resp.headers.get("content-type") or "").lower()
            if resp.status == 200 and ("json" in ct or "api" in u.lower()):
                if any(x in u.lower() for x in ("google", "analytics", "sentry", "gtag", "facebook", "cloudflare")):
                    return
                try:
                    txt = resp.text()
                    if len(txt) > 80:
                        hits.append((u, txt))
                except Exception:
                    pass

        page.on("response", on_resp)
        try:
            page.goto(f"https://m.aiscore.com/football/{ymd}", wait_until="domcontentloaded", timeout=40000)
            page.wait_for_timeout(5000)
        except Exception as e:
            print("Playwright goto note:", e)
        page.remove_listener("response", on_resp)

        print(f"m.aiscore.com title={page.title()!r}, html_len={len(page.content())}, json_hits={len(hits)}")
        for u, txt in hits[:6]:
            print(f"  JSON: {u} (len={len(txt)}) sample={txt[:200]!r}")
        browser.close()


if __name__ == "__main__":
    main()
