import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps

import openpyxl
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, static_folder="static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

ACCOUNTS_FILE = os.path.join(DATA_DIR, "accounts.json")
DB_FILES = {
    "vip": os.path.join(DATA_DIR, "db_vip.json"),
    "simple": os.path.join(DATA_DIR, "db_simple.json"),
}

ALL_PERMS = ["comeback", "ht_gg", "h2_gg", "both_gg", "over25", "btts"]
SESSIONS = {}  # legacy in-memory fallback
SECRET_KEY = os.environ.get("SECRET_KEY", "tipsking-pro-secret-key-2026").encode("utf-8")

_TIER_CACHE = {}  # tier -> {"rows": ..., "columns": ..., "mapping": ...}
_TIER_LOCK = threading.Lock()


def _essential_columns(cols):
    if len(cols) <= 18:
        return list(cols)
    mapping = auto_detect_mapping(cols)
    keep = set(v for v in mapping.values() if v)
    for c in cols:
        low = str(c).strip().lower()
        if any(k in low for k in ("date", "tarix", "div", "leag", "liqa", "home", "away", "ev", "qonaq", "fthg", "ftag", "hthg", "htag", "b365", "odd", "emsal", "əmsal")):
            keep.add(c)
    ordered = [c for c in cols if c in keep]
    return ordered if len(ordered) >= 6 else list(cols[:18])


def baku_now():
    return datetime.now(timezone(timedelta(hours=4)))


def baku_today_str():
    return baku_now().strftime("%Y-%m-%d")


def make_token(username):
    payload = json.dumps({"u": username, "ts": int(time.time())}, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(SECRET_KEY, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    tok = f"{b64}.{sig}"
    SESSIONS[tok] = username
    return tok


def verify_token(token):
    if not token:
        return None
    if token in SESSIONS:
        return SESSIONS[token]
    if "." not in token:
        return None
    try:
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(SECRET_KEY, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        return data.get("u")
    except Exception:
        return None


GITHUB_REPO = os.environ.get("GITHUB_REPO", "mamedovazer987-hue/tipsking-pro").strip()
GITHUB_ACCOUNTS_BRANCH = os.environ.get("GITHUB_ACCOUNTS_BRANCH", "accounts-backup").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
_ACCOUNTS_BOOTSTRAPPED = False


def _gh_api(path, method="GET", body=None):
    url = f"https://api.github.com/repos/{GITHUB_REPO}/{path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "TipsKingPro/1.0",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _pull_accounts_from_github():
    if not GITHUB_TOKEN:
        return None
    try:
        res = _gh_api(f"contents/data/accounts.json?ref={GITHUB_ACCOUNTS_BRANCH}")
        raw_b64 = res.get("content", "")
        if raw_b64:
            parsed = json.loads(base64.b64decode(raw_b64).decode("utf-8"))
            if isinstance(parsed, list) and parsed:
                return parsed
    except Exception:
        pass
    return None


def _push_accounts_to_github(accounts):
    if not GITHUB_TOKEN:
        return
    try:
        # Ensure backup branch exists (created from main without triggering main deploy)
        sha = None
        try:
            existing = _gh_api(f"contents/data/accounts.json?ref={GITHUB_ACCOUNTS_BRANCH}")
            sha = existing.get("sha")
        except Exception:
            try:
                _gh_api(f"git/ref/heads/{GITHUB_ACCOUNTS_BRANCH}")
            except Exception:
                main_ref = _gh_api("git/ref/heads/main")
                _gh_api("git/refs", method="POST", body={
                    "ref": f"refs/heads/{GITHUB_ACCOUNTS_BRANCH}",
                    "sha": main_ref["object"]["sha"],
                })
        content_b64 = base64.b64encode(
            json.dumps(accounts, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii")
        payload = {
            "message": "Auto-sync accounts backup",
            "content": content_b64,
            "branch": GITHUB_ACCOUNTS_BRANCH,
        }
        if sha:
            payload["sha"] = sha
        _gh_api("contents/data/accounts.json", method="PUT", body=payload)
    except Exception:
        pass


def load_accounts():
    global _ACCOUNTS_BOOTSTRAPPED
    if not _ACCOUNTS_BOOTSTRAPPED:
        _ACCOUNTS_BOOTSTRAPPED = True
        remote = _pull_accounts_from_github()
        if remote:
            with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
                json.dump(remote, f, ensure_ascii=False, indent=2)
            return remote

    local_acc = None
    if os.path.exists(ACCOUNTS_FILE):
        try:
            with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                local_acc = json.load(f)
        except Exception:
            local_acc = None

    env_acc = os.environ.get("ACCOUNTS_JSON", "").strip()
    if env_acc and (not local_acc or len(local_acc) <= 1):
        try:
            parsed = json.loads(env_acc)
            if isinstance(parsed, list) and parsed:
                with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
                    json.dump(parsed, f, ensure_ascii=False, indent=2)
                return parsed
        except Exception:
            pass

    if local_acc:
        return local_acc

    default = [
        {
            "username": "mamedov",
            "password": "azer1907",
            "role": "admin",
            "perms": list(ALL_PERMS),
            "boundIp": "",
            "expiresAt": "",
        }
    ]
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(default, f, ensure_ascii=False, indent=2)
    return default


def save_accounts(accounts):
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)
    if GITHUB_TOKEN:
        threading.Thread(target=_push_accounts_to_github, args=(list(accounts),), daemon=True).start()


GITHUB_RAW_BASE = os.environ.get(
    "GITHUB_RAW_BASE",
    "https://raw.githubusercontent.com/mamedovazer987-hue/tipsking-pro/main/data",
)
GITHUB_XLSX_URL = os.environ.get("GITHUB_XLSX_URL", f"{GITHUB_RAW_BASE}/yeni_oyunlar.xlsx")
_LAST_GITHUB_SYNC = 0
_LAST_TEST_SYNC = 0


def parse_csv_bytes(raw):
    text = None
    for enc in ("utf-8-sig", "latin-1", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if not text:
        return [], []
    reader = csv.DictReader(io.StringIO(text))
    raw_cols = list(reader.fieldnames or [])
    cols = _essential_columns(raw_cols)
    keep_set = set(cols)
    rows = []
    for r in reader:
        if any(str(r.get(c, "")).strip() for c in cols):
            rows.append({c: r.get(c, "") for c in cols if c in keep_set})
    return rows, cols


def parse_xlsx_bytes(raw):
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(it, [])]
    valid_headers = [h for h in headers if h]
    cols = _essential_columns(valid_headers)
    keep_idx = [(idx, h) for idx, h in enumerate(headers) if h in cols]
    rows = []
    for row in it:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        obj = {}
        for idx, h in keep_idx:
            val = row[idx] if idx < len(row) else ""
            obj[h] = "" if val is None else (val.strftime("%d/%m/%Y") if hasattr(val, "strftime") else val)
        rows.append(obj)
    wb.close()
    return rows, cols


def fetch_bytes_local_or_github(filename, prefer_github=False):
    local_path = os.path.join(DATA_DIR, filename)
    url = f"{GITHUB_RAW_BASE}/{filename}"
    if not prefer_github and os.path.exists(local_path):
        with open(local_path, "rb") as f:
            return f.read()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TipsKingPro/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status == 200:
                return resp.read()
    except Exception:
        pass
    if os.path.exists(local_path):
        with open(local_path, "rb") as f:
            return f.read()
    return None


def load_tier_db(tier):
    if tier in _TIER_CACHE:
        return _TIER_CACHE[tier]
    path = DB_FILES.get(tier)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            _TIER_CACHE[tier] = data
            return data
    return {"rows": [], "columns": [], "mapping": None}


def save_tier_db(tier, payload):
    if tier == "test":
        _TIER_CACHE.pop("vip", None)
        _TIER_CACHE.pop("simple", None)
    _TIER_CACHE[tier] = payload
    path = DB_FILES.get(tier)
    if path:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)


def merge_rows_into_tier(tier, new_rows, new_cols, skip_sync=False):
    if tier == "vip" and not skip_sync:
        sync_github_to_vip(force=False)
    db = load_tier_db(tier)
    existing = db.get("rows", [])
    cols = db.get("columns") or new_cols
    mapping = db.get("mapping") or auto_detect_mapping(cols)

    d_col = mapping.get("date") or "Date"
    h_col = mapping.get("home") or "HomeTeam"
    a_col = mapping.get("away") or "AwayTeam"

    seen = set()
    for r in existing:
        seen.add((
            str(r.get(d_col, "")).strip(),
            str(r.get(h_col, "")).strip().lower(),
            str(r.get(a_col, "")).strip().lower(),
        ))

    added = 0
    for r in new_rows:
        key = (
            str(r.get(d_col, r.get("Date", ""))).strip(),
            str(r.get(h_col, r.get("HomeTeam", ""))).strip().lower(),
            str(r.get(a_col, r.get("AwayTeam", ""))).strip().lower(),
        )
        if key in seen:
            continue
        existing.append(r)
        seen.add(key)
        added += 1

    if added > 0 or not db.get("rows"):
        save_tier_db(tier, {"rows": existing, "columns": cols, "mapping": mapping})
    return len(existing), added


def _merge_raw_file_into_tier(tier, filename, prefer_github=False):
    raw = fetch_bytes_local_or_github(filename, prefer_github=prefer_github)
    if not raw:
        return 0, 0
    if raw[:2] == b"PK":
        rows, cols = parse_xlsx_bytes(raw)
    elif filename.lower().endswith(".csv"):
        rows, cols = parse_csv_bytes(raw)
    else:
        rows, cols = parse_xlsx_bytes(raw)
    if not rows:
        return 0, 0
    return merge_rows_into_tier(tier, rows, cols, skip_sync=True)


def sync_github_to_vip(force=False):
    global _LAST_GITHUB_SYNC
    now = time.time()
    if not force and (now - _LAST_GITHUB_SYNC) < 600:
        return len(load_tier_db("vip").get("rows", [])), 0
    _LAST_GITHUB_SYNC = now

    total_added = 0
    current_vip = load_tier_db("vip").get("rows", [])
    if force or len(current_vip) < 500:
        for base_name in ("baza.xlsx", "baza.csv", "baza.xlsx.csv", "baza.xlsx.xlsx"):
            _, added = _merge_raw_file_into_tier("vip", base_name, prefer_github=False)
            total_added += added
            if added > 0:
                break

    _, added_new = _merge_raw_file_into_tier("vip", "yeni_oyunlar.xlsx", prefer_github=True)
    total_added += added_new
    total = len(load_tier_db("vip").get("rows", []))
    return total, total_added


def sync_github_to_test(force=False):
    global _LAST_TEST_SYNC
    now = time.time()
    cached = _TIER_CACHE.get("test")
    if not force and cached and cached.get("rows") and (now - _LAST_TEST_SYNC) < 300:
        return len(cached["rows"]), 0
    _LAST_TEST_SYNC = now
    all_rows = []
    cols = []
    for fname in ["betexplorer_2020_2026.csv"] + [f"be_{y}.csv" for y in range(2020, 2027)]:
        raw = fetch_bytes_local_or_github(fname, prefer_github=True)
        if not raw:
            continue
        r, c = parse_csv_bytes(raw)
        if r:
            all_rows.extend(r)
            if not cols:
                cols = c
    if not all_rows:
        return len((cached or {}).get("rows", [])), 0
    _TIER_CACHE.pop("vip", None)
    _TIER_CACHE.pop("simple", None)
    _TIER_CACHE["test"] = {
        "rows": all_rows,
        "columns": cols,
        "mapping": auto_detect_mapping(cols),
    }
    return len(all_rows), len(all_rows)


def ensure_tier_loaded(tier):
    with _TIER_LOCK:
        if tier == "test":
            sync_github_to_test(force=False)
            return
        _TIER_CACHE.pop("test", None)
        if tier == "vip":
            if len(load_tier_db("vip").get("rows", [])) < 500:
                sync_github_to_vip(force=True)
            else:
                sync_github_to_vip(force=False)
        elif tier == "simple":
            if len(load_tier_db("simple").get("rows", [])) == 0:
                for s_name in ("sade_baza.xlsx", "sade_baza.csv", "sade_baza.xlsx.xlsx", "sade_baza.xlsx.csv"):
                    _, s_added = _merge_raw_file_into_tier("simple", s_name, prefer_github=False)
                    if s_added > 0:
                        break


def get_client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or "unknown"


def is_account_expired(user):
    exp = str(user.get("expiresAt", "") or "").strip()
    if not exp or user.get("role") == "admin":
        return False
    return baku_today_str() > exp


def auth_required(admin_only=False):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            auth = request.headers.get("Authorization", "")
            token = auth.replace("Bearer ", "").strip()
            username = verify_token(token)
            if not username:
                return jsonify({"error": "Giriş tələb olunur"}), 401
            accounts = load_accounts()
            user = next((a for a in accounts if a["username"] == username), None)
            if not user:
                return jsonify({"error": "Hesab tapılmadı"}), 401
            if is_account_expired(user):
                return jsonify({"error": f"Hesabınızın müddəti bitib ({user.get('expiresAt')}). Adminlə əlaqə saxlayın."}), 403
            if admin_only and user["role"] != "admin":
                return jsonify({"error": "Yalnız Admin üçündür"}), 403
            return fn(user, accounts, *args, **kwargs)
        return wrapper
    return decorator


def auto_detect_mapping(cols):
    lower = [(c, c.strip().lower()) for c in cols]

    def pick(exact, sub):
        for ex in exact:
            for orig, low in lower:
                if low == ex:
                    return orig
        for sb in sub:
            for orig, low in lower:
                if sb in low:
                    return orig
        return ""

    home = pick(["hometeam", "home", "ev"], ["hometeam", "home", "ev", "klub", "oyun", "match"])
    away = pick(["awayteam", "away", "qonaq"], ["awayteam", "away", "qonaq", "səfər"])
    if away == home:
        away = ""
    return {
        "date": pick(["date", "tarix"], ["date", "tarix"]),
        "home": home,
        "away": away,
        "hthg": pick(["hthg", "ht"], ["hthg", "ilk", "iy", "1h", "ht"]),
        "htag": pick(["htag"], ["htag"]),
        "fthg": pick(["fthg", "ft"], ["fthg", "yekun", "final", "ft", "hesab", "score"]),
        "ftag": pick(["ftag"], ["ftag"]),
        "odd1": pick(["b365h", "b365_1", "odd1", "1"], ["b365h", "bet365", "əmsal 1"]),
        "odd2": pick(["b365d", "b365_x", "odd2", "x"], ["b365d", "əmsal x"]),
        "odd3": pick(["b365a", "b365_2", "odd3", "2"], ["b365a", "əmsal 2"]),
    }


def parse_uploaded_file(file_storage):
    name = (file_storage.filename or "").lower()
    raw = file_storage.read()
    if name.endswith(".csv"):
        return parse_csv_bytes(raw)
    return parse_xlsx_bytes(raw)


def _norm_odd(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    try:
        n = float(str(v).strip().replace(",", "."))
        return n if n > 0 else None
    except Exception:
        return None


def _parse_int(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    if s.isdigit():
        return int(s)
    try:
        return int(float(s))
    except Exception:
        return None


def _parse_score_pair(v):
    if v is None:
        return None
    s = str(v).strip()
    for sep in ("-", ":"):
        if sep in s:
            parts = s.split(sep, 1)
            h = _parse_int(parts[0])
            a = _parse_int(parts[1])
            if h is not None and a is not None:
                return (h, a)
    return None


def _get_goals(row, hg_col, ag_col):
    if not hg_col:
        return None
    if ag_col:
        h = _parse_int(row.get(hg_col))
        a = _parse_int(row.get(ag_col))
        return (h, a) if (h is not None and a is not None) else None
    return _parse_score_pair(row.get(hg_col))


def _parse_date_ts(v):
    if not v:
        return None
    s = str(v).strip()
    for fmt in ("%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y", "%d.%m.%y"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except Exception:
            continue
    return None


def _filter_rows_by_days(rows, date_col, date_days):
    if not date_days or not date_col:
        return rows
    parsed_dates = []
    max_ts = 0
    for r in rows:
        ts = _parse_date_ts(r.get(date_col))
        parsed_dates.append(ts)
        if ts and ts > max_ts:
            max_ts = ts
    if not max_ts:
        return rows
    cutoff = max_ts - int(date_days) * 86400
    return [r for r, ts in zip(rows, parsed_dates) if ts is not None and ts >= cutoff]


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok", "ts": int(time.time())})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    u = str(data.get("username", "")).strip()
    p = str(data.get("password", ""))
    accounts = load_accounts()
    acc = next((a for a in accounts if a["username"] == u and a["password"] == p), None)
    if not acc:
        return jsonify({"error": "İstifadəçi adı və ya şifrə səhvdir."}), 401

    if is_account_expired(acc):
        return jsonify({"error": f"Hesabınızın müddəti bitib ({acc.get('expiresAt')}). Adminlə əlaqə saxlayın."}), 403

    if acc["role"] != "admin":
        ip = get_client_ip()
        if not acc.get("boundIp"):
            acc["boundIp"] = ip
            save_accounts(accounts)
        elif acc["boundIp"] != ip:
            return jsonify({
                "error": f"Bu hesab başqa IP ({acc['boundIp']}) üzərindən aktivdir. Yalnız 1 istifadəçi girə bilər."
            }), 403

    token = make_token(acc["username"])
    return jsonify({
        "token": token,
        "user": {
            "username": acc["username"],
            "role": acc["role"],
            "perms": acc.get("perms", []),
            "expiresAt": acc.get("expiresAt", ""),
        },
    })


def _resolve_tier(user, requested_tier):
    if user["role"] != "admin":
        return "vip" if user["role"] == "vip" else "simple"
    return requested_tier if requested_tier in ("vip", "simple", "test") else "vip"


@app.route("/api/meta", methods=["GET"])
@auth_required(admin_only=False)
def api_get_meta(user, accounts):
    tier = _resolve_tier(user, request.args.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    vip_cnt = len(load_tier_db("vip").get("rows", [])) if tier != "test" else 0
    sim_cnt = len(load_tier_db("simple").get("rows", [])) if tier != "test" else 0
    test_cnt = len(_TIER_CACHE.get("test", {}).get("rows", []))
    cols = db.get("columns", [])
    mapping = db.get("mapping") or (auto_detect_mapping(cols) if cols else None)
    return jsonify({
        "tier": tier,
        "count": len(db.get("rows", [])),
        "columns": cols,
        "mapping": mapping,
        "counts": {"vip": vip_cnt, "simple": sim_cnt, "test": test_cnt},
    })


@app.route("/api/data", methods=["GET"])
@auth_required(admin_only=False)
def api_get_data(user, accounts):
    tier = _resolve_tier(user, request.args.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    vip_cnt = len(load_tier_db("vip").get("rows", [])) if tier != "test" else 0
    sim_cnt = len(load_tier_db("simple").get("rows", [])) if tier != "test" else 0
    test_cnt = len(_TIER_CACHE.get("test", {}).get("rows", []))
    return jsonify({
        "tier": tier,
        "rows": db.get("rows", []),
        "columns": db.get("columns", []),
        "mapping": db.get("mapping"),
        "counts": {"vip": vip_cnt, "simple": sim_cnt, "test": test_cnt},
    })


@app.route("/api/analyze", methods=["POST"])
@auth_required(admin_only=False)
def api_analyze(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = _resolve_tier(user, data.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    rows = db.get("rows", [])
    cols = db.get("columns", [])
    mapping = db.get("mapping") or (auto_detect_mapping(cols) if cols else {})

    q1 = _norm_odd(data.get("odd1"))
    q2 = _norm_odd(data.get("odd2"))
    q3 = _norm_odd(data.get("odd3"))
    tol = float(data.get("tolerance", 0) or 0)
    date_days = int(data.get("dateDays", 0) or 0)
    club_query = str(data.get("clubQuery", "") or "").strip().lower()
    limit = min(int(data.get("limit", 100) or 100), 500)

    if q1 is None and q2 is None and q3 is None:
        return jsonify({"error": "Ən azı bir əmsal yazın."}), 400

    pool = _filter_rows_by_days(rows, mapping.get("date"), date_days)
    c1, c2, c3 = mapping.get("odd1"), mapping.get("odd2"), mapping.get("odd3")

    matched = []
    for r in pool:
        if q1 is not None and c1:
            v = _norm_odd(r.get(c1))
            if v is None or abs(v - q1) > tol + 1e-6:
                continue
        if q2 is not None and c2:
            v = _norm_odd(r.get(c2))
            if v is None or abs(v - q2) > tol + 1e-6:
                continue
        if q3 is not None and c3:
            v = _norm_odd(r.get(c3))
            if v is None or abs(v - q3) > tol + 1e-6:
                continue
        matched.append(r)

    fthg, ftag = mapping.get("fthg"), mapping.get("ftag")
    hthg, htag = mapping.get("hthg"), mapping.get("htag")
    ft_counts = {}
    ht_counts = {}
    ht_ft_keys = ["1/1", "1/X", "1/2", "X/1", "X/X", "X/2", "2/1", "2/X", "2/2"]
    ht_ft_counts = {k: 0 for k in ht_ft_keys}
    ht_ft_parsed = 0
    w1 = draw = w2 = over15 = over25 = over35 = btts = parsed = total_goals = 0
    ht_parsed_live = ht_00 = ht_00_h2_o05 = ht_00_h2_o15 = h2_o05 = h2_o15 = ht_dr = ht_dr_ft1 = ht_dr_ft2 = 0

    def oc(h, a):
        return "1" if h > a else ("X" if h == a else "2")

    for r in matched:
        sc = _get_goals(r, fthg, ftag)
        ft_str = f"{sc[0]}-{sc[1]}" if sc else "-"
        ft_counts[ft_str] = ft_counts.get(ft_str, 0) + 1

        ht_sc = _get_goals(r, hthg, htag)
        if ht_sc:
            ht_str = f"{ht_sc[0]}-{ht_sc[1]}"
            ht_counts[ht_str] = ht_counts.get(ht_str, 0) + 1

        if sc:
            parsed += 1
            h, a = sc
            if h > a:
                w1 += 1
            elif h == a:
                draw += 1
            else:
                w2 += 1
            g_sum = h + a
            total_goals += g_sum
            if g_sum > 1:
                over15 += 1
            if g_sum > 2:
                over25 += 1
            if g_sum > 3:
                over35 += 1
            if h > 0 and a > 0:
                btts += 1
            if ht_sc:
                k = f"{oc(ht_sc[0], ht_sc[1])}/{oc(h, a)}"
                if k in ht_ft_counts:
                    ht_ft_counts[k] += 1
                    ht_ft_parsed += 1
                ht_parsed_live += 1
                h2_g = (h - ht_sc[0]) + (a - ht_sc[1])
                if h2_g >= 1:
                    h2_o05 += 1
                if h2_g >= 2:
                    h2_o15 += 1
                if ht_sc[0] == 0 and ht_sc[1] == 0:
                    ht_00 += 1
                    if h2_g >= 1:
                        ht_00_h2_o05 += 1
                    if h2_g >= 2:
                        ht_00_h2_o15 += 1
                if ht_sc[0] == ht_sc[1]:
                    ht_dr += 1
                    if h > a:
                        ht_dr_ft1 += 1
                    elif a > h:
                        ht_dr_ft2 += 1

    sorted_ft = sorted(ft_counts.items(), key=lambda x: x[1], reverse=True)[:25]
    sorted_ht = sorted(ht_counts.items(), key=lambda x: x[1], reverse=True)[:12]

    h_col, a_col, d_col = mapping.get("home"), mapping.get("away"), mapping.get("date")
    display_pool = matched
    if club_query:
        display_pool = [
            r for r in matched
            if club_query in f"{r.get(h_col, '') if h_col else ''} {r.get(a_col, '') if a_col else ''}".lower()
        ]

    sample_matches = []
    for r in display_pool[:limit]:
        sc = _get_goals(r, fthg, ftag)
        ht_sc = _get_goals(r, hthg, htag)
        sample_matches.append({
            "date": str(r.get(d_col, "") or "") if d_col else "",
            "home": str(r.get(h_col, "") or "") if h_col else "",
            "away": str(r.get(a_col, "") or "") if a_col else "",
            "ht": f"{ht_sc[0]}-{ht_sc[1]}" if ht_sc else "-",
            "ft": f"{sc[0]}-{sc[1]}" if sc else "-",
            "o1": r.get(c1, "") if c1 else "",
            "o2": r.get(c2, "") if c2 else "",
            "o3": r.get(c3, "") if c3 else "",
        })

    live_scenario = ""
    if ht_parsed_live >= 3:
        ht00_pct = (ht_00 / ht_parsed_live) * 100.0
        h2_o05_pct = (h2_o05 / ht_parsed_live) * 100.0
        h2_o15_pct = (h2_o15 / ht_parsed_live) * 100.0
        if ht_00 >= 2 and (ht_00_h2_o15 / ht_00) * 100.0 >= 50.0:
            p_o15 = (ht_00_h2_o15 / ht_00) * 100.0
            live_scenario = (
                f"⚡ Canlı Ssenari: Oyunların {ht00_pct:.0f}%-də İY 0:0 bitir, "
                f"amma bunların {p_o15:.0f}%-də 2-ci hissədə 2+ qol olur — İY 0:0 bitərsə, canlıda Üst 1.5 sına!"
            )
        elif ht_00 >= 2 and (ht_00_h2_o05 / ht_00) * 100.0 >= 65.0:
            p_o05 = (ht_00_h2_o05 / ht_00) * 100.0
            live_scenario = (
                f"⚡ Canlı Ssenari: İY 0:0 bitən oyunların {p_o05:.0f}%-də 2-ci hissədə qol vurulur — "
                f"fərq açılmasa canlıda Üst 0.5 / növbəti qol əlverişlidir."
            )
        elif ht_dr >= 3 and (ht_dr_ft1 / ht_dr) * 100.0 >= 50.0:
            p_ft1 = (ht_dr_ft1 / ht_dr) * 100.0
            live_scenario = (
                f"⚡ Canlı Ssenari: İY heç-heçə bitəndə oyunların {p_ft1:.0f}%-də Ev sahibi 2-ci hissədə qalib gəlir — "
                f"İY X olarsa canlıda Ev (1) qələbəsinə baxa bilərsən."
            )
        elif h2_o05_pct >= 72.0:
            live_scenario = (
                f"⚡ Canlı Ssenari: Oyunların {h2_o05_pct:.0f}%-də 2-ci hissədə qol olur "
                f"({h2_o15_pct:.0f}%-də 2+ qol) — 2-ci hissə canlıda qol gözləmək sərfəlidir."
            )
        else:
            live_scenario = (
                f"⚡ Canlı Ssenari: 2-ci hissədə 1+ qol ehtimalı {h2_o05_pct:.0f}%, "
                f"2+ qol ehtimalı {h2_o15_pct:.0f}%-dir."
            )

    return jsonify({
        "total": len(matched),
        "liveScenario": live_scenario,
        "parsed": parsed,
        "w1": w1,
        "draw": draw,
        "w2": w2,
        "over15": over15,
        "over25": over25,
        "over35": over35,
        "avgGoals": round(total_goals / parsed, 2) if parsed > 0 else 0,
        "btts": btts,
        "sortedFt": sorted_ft,
        "sortedHt": sorted_ht,
        "htFtCounts": ht_ft_counts,
        "htFtParsed": ht_ft_parsed,
        "matches": sample_matches,
        "filteredClubTotal": len(display_pool),
    })


@app.route("/api/surprise", methods=["POST"])
@auth_required(admin_only=False)
def api_surprise(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = _resolve_tier(user, data.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    rows = db.get("rows", [])
    cols = db.get("columns", [])
    mapping = db.get("mapping") or (auto_detect_mapping(cols) if cols else {})

    metric = data.get("metric", "comeback")
    date_days = int(data.get("dateDays", 0) or 0)

    c1, c2, c3 = mapping.get("odd1"), mapping.get("odd2"), mapping.get("odd3")
    fthg, ftag = mapping.get("fthg"), mapping.get("ftag")
    hthg, htag = mapping.get("hthg"), mapping.get("htag")
    if not rows or not (c1 and c2 and c3):
        return jsonify({"items": []})

    pool = _filter_rows_by_days(rows, mapping.get("date"), date_days)
    groups = {}

    for r in pool:
        o1 = _norm_odd(r.get(c1))
        o2 = _norm_odd(r.get(c2))
        o3 = _norm_odd(r.get(c3))
        sc = _get_goals(r, fthg, ftag)
        if o1 is None or o2 is None or o3 is None or not sc:
            continue
        key = f"{o1:.2f}|{o2:.2f}|{o3:.2f}"
        if key not in groups:
            groups[key] = [0, 0]  # [total, hits]
        groups[key][0] += 1
        h, a = sc
        ht_sc = _get_goals(r, hthg, htag)

        hit = False
        if metric == "over25":
            hit = (h + a > 2)
        elif metric == "btts":
            hit = (h > 0 and a > 0)
        elif metric == "ht_gg":
            hit = bool(ht_sc and ht_sc[0] > 0 and ht_sc[1] > 0)
        elif metric == "h2_gg":
            hit = bool(ht_sc and (h - ht_sc[0]) > 0 and (a - ht_sc[1]) > 0)
        elif metric == "both_gg":
            hit = bool(ht_sc and ht_sc[0] > 0 and ht_sc[1] > 0 and (h - ht_sc[0]) > 0 and (a - ht_sc[1]) > 0)
        elif metric == "comeback" and ht_sc:
            ht_res = "1" if ht_sc[0] > ht_sc[1] else ("2" if ht_sc[0] < ht_sc[1] else "X")
            ft_res = "1" if h > a else ("2" if h < a else "X")
            hit = (ht_res == "1" and ft_res == "2") or (ht_res == "2" and ft_res == "1")
        if hit:
            groups[key][1] += 1

    ranked = []
    for min_s in (5, 3):
        ranked = [
            {
                "odd1": k.split("|")[0],
                "oddX": k.split("|")[1],
                "odd2": k.split("|")[2],
                "combo": k.replace("|", " | "),
                "total": v[0],
                "hits": v[1],
                "pct": (v[1] / v[0]) * 100.0,
            }
            for k, v in groups.items()
            if v[0] >= min_s and v[1] >= 2
        ]
        if ranked:
            break
    ranked.sort(key=lambda x: (x["pct"], x["hits"]), reverse=True)
    return jsonify({"items": ranked[:15]})


@app.route("/api/scan-bulletin", methods=["POST"])
@auth_required(admin_only=False)
def api_scan_bulletin(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = _resolve_tier(user, data.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    rows = db.get("rows", [])
    cols = db.get("columns", [])
    mapping = db.get("mapping") or (auto_detect_mapping(cols) if cols else {})

    tol = float(data.get("tolerance", 0.05) or 0.05)
    date_days = int(data.get("dateDays", 0) or 0)
    min_samples = int(data.get("minSamples", 5) or 5)
    min_pct = float(data.get("minPct", 70.0) or 70.0)

    b_payload = _fetch_upcoming_payload(force=False)
    b_matches = b_payload.get("matches", [])
    if not b_matches or not rows:
        return jsonify({"signals": [], "bankoCoupon": [], "surpriseCoupon": [], "scanned": len(b_matches)})

    pool = _filter_rows_by_days(rows, mapping.get("date"), date_days)
    c1, c2, c3 = mapping.get("odd1"), mapping.get("odd2"), mapping.get("odd3")
    fthg, ftag = mapping.get("fthg"), mapping.get("ftag")
    hthg, htag = mapping.get("hthg"), mapping.get("htag")

    indexed = []
    for r in pool:
        o1 = _norm_odd(r.get(c1)) if c1 else None
        o2 = _norm_odd(r.get(c2)) if c2 else None
        o3 = _norm_odd(r.get(c3)) if c3 else None
        sc = _get_goals(r, fthg, ftag)
        if o1 is None or o2 is None or o3 is None or sc is None:
            continue
        ht_sc = _get_goals(r, hthg, htag)
        is_cb = False
        if ht_sc:
            ht_r = "1" if ht_sc[0] > ht_sc[1] else ("2" if ht_sc[0] < ht_sc[1] else "X")
            ft_r = "1" if sc[0] > sc[1] else ("2" if sc[0] < sc[1] else "X")
            is_cb = (ht_r == "1" and ft_r == "2") or (ht_r == "2" and ft_r == "1")
        indexed.append((o1, o2, o3, sc[0], sc[1], is_cb))

    signals = []
    surprise_picks = []
    for m in b_matches:
        q1 = _norm_odd(m.get("open1"))
        q2 = _norm_odd(m.get("openX"))
        q3 = _norm_odd(m.get("open2"))
        if q1 is None or q2 is None or q3 is None:
            continue

        def _count_for_tol(t_val):
            _tot = _w1 = _dr = _w2 = _o25 = _u25 = _by = _bn = _cb = 0
            for o1, o2, o3, h, a, is_cb in indexed:
                if abs(o1 - q1) <= t_val + 1e-6 and abs(o2 - q2) <= t_val + 1e-6 and abs(o3 - q3) <= t_val + 1e-6:
                    _tot += 1
                    if h > a:
                        _w1 += 1
                    elif h == a:
                        _dr += 1
                    else:
                        _w2 += 1
                    if h + a > 2:
                        _o25 += 1
                    else:
                        _u25 += 1
                    if h > 0 and a > 0:
                        _by += 1
                    else:
                        _bn += 1
                    if is_cb:
                        _cb += 1
            return _tot, _w1, _dr, _w2, _o25, _u25, _by, _bn, _cb

        tot, w1, draw, w2, over25, under25, btts_y, btts_n, cb_hits = _count_for_tol(tol)
        if tot < min_samples and tol < 0.08:
            tot, w1, draw, w2, over25, under25, btts_y, btts_n, cb_hits = _count_for_tol(0.08)

        if tot < min_samples:
            continue

        candidates = [
            ("Ev Qalib (1)", w1),
            ("Səfər Qalib (2)", w2),
            ("Üst 2.5", over25),
            ("Alt 2.5", under25),
            ("KG Var (Qol/Qol)", btts_y),
            ("KG Yox", btts_n),
            ("1X (Ev/Heç-heçə)", w1 + draw),
            ("X2 (Heç-heçə/Səfər)", draw + w2),
        ]
        best_label, best_hits = max(candidates, key=lambda x: x[1])
        pct = (best_hits / tot) * 100.0
        base_obj = {
            "home": m.get("home", ""),
            "away": m.get("away", ""),
            "league": m.get("league", ""),
            "day": m.get("day", "today"),
            "dayLabel": m.get("dayLabel", ""),
            "time": m.get("time", ""),
            "open1": q1,
            "openX": q2,
            "open2": q3,
        }
        if pct >= min_pct:
            signals.append({
                **base_obj,
                "signal": best_label,
                "hits": best_hits,
                "total": tot,
                "pct": round(pct, 1),
            })

        cb_pct = (cb_hits / tot) * 100.0
        if cb_hits >= 2 and cb_pct >= 10.0:
            surprise_picks.append({
                **base_obj,
                "signal": "1/2 və ya 2/1 (Sürpriz)",
                "hits": cb_hits,
                "total": tot,
                "pct": round(cb_pct, 1),
            })
        elif (w2 / tot) * 100.0 >= 50.0 and q3 >= 2.20:
            surprise_picks.append({
                **base_obj,
                "signal": f"Səfər Sürprizi (2 @ {q3:.2f})",
                "hits": w2,
                "total": tot,
                "pct": round((w2 / tot) * 100.0, 1),
            })

    signals.sort(key=lambda x: (x["pct"], x["total"]), reverse=True)
    surprise_picks.sort(key=lambda x: (x["pct"], x["hits"]), reverse=True)

    banko_coupon = [s for s in signals if s["pct"] >= 78.0][:3]
    if not banko_coupon:
        banko_coupon = signals[:3]
    surprise_coupon = surprise_picks[:3]

    return jsonify({
        "signals": signals[:25],
        "bankoCoupon": banko_coupon,
        "surpriseCoupon": surprise_coupon,
        "scanned": len(b_matches),
    })


@app.route("/api/winrate", methods=["GET"])
@auth_required(admin_only=False)
def api_winrate(user, accounts):
    tier = _resolve_tier(user, request.args.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    rows = db.get("rows", [])
    cols = db.get("columns", [])
    mapping = db.get("mapping") or (auto_detect_mapping(cols) if cols else {})

    d_col = mapping.get("date")
    h_col, a_col = mapping.get("home"), mapping.get("away")
    c1, c2, c3 = mapping.get("odd1"), mapping.get("odd2"), mapping.get("odd3")
    fthg, ftag = mapping.get("fthg"), mapping.get("ftag")

    if not rows or not c1 or not c2 or not c3 or not fthg:
        return jsonify({"totalSignals": 0, "wonSignals": 0, "winRatePct": 0, "latestDate": "", "items": []})

    dated_rows = []
    for r in rows:
        ts = _parse_date_ts(r.get(d_col)) if d_col else 0
        o1 = _norm_odd(r.get(c1))
        o2 = _norm_odd(r.get(c2))
        o3 = _norm_odd(r.get(c3))
        sc = _get_goals(r, fthg, ftag)
        if o1 is None or o2 is None or o3 is None or sc is None:
            continue
        dated_rows.append((ts or 0, str(r.get(d_col, "") or ""), str(r.get(h_col, "") or ""), str(r.get(a_col, "") or ""), o1, o2, o3, sc[0], sc[1]))

    if len(dated_rows) < 50:
        return jsonify({"totalSignals": 0, "wonSignals": 0, "winRatePct": 0, "latestDate": "", "items": []})

    dated_rows.sort(key=lambda x: x[0])
    recent_slice = dated_rows[-40:]
    history_slice = dated_rows[:-40]
    latest_date = recent_slice[-1][1]

    tol = 0.03
    total_sig = 0
    won_sig = 0
    items = []

    for _, dt, home, away, q1, q2, q3, rh, ra in reversed(recent_slice):
        tot = w1 = draw = w2 = over25 = under25 = btts_y = btts_n = 0
        for _, _, _, _, o1, o2, o3, h, a in history_slice:
            if abs(o1 - q1) <= tol + 1e-6 and abs(o2 - q2) <= tol + 1e-6 and abs(o3 - q3) <= tol + 1e-6:
                tot += 1
                if h > a:
                    w1 += 1
                elif h == a:
                    draw += 1
                else:
                    w2 += 1
                if h + a > 2:
                    over25 += 1
                else:
                    under25 += 1
                if h > 0 and a > 0:
                    btts_y += 1
                else:
                    btts_n += 1
        if tot < 5:
            continue
        cands = [
            ("Ev (1)", w1, rh > ra),
            ("Səfər (2)", w2, ra > rh),
            ("Üst 2.5", over25, (rh + ra) > 2),
            ("Alt 2.5", under25, (rh + ra) <= 2),
            ("KG Var", btts_y, (rh > 0 and ra > 0)),
            ("KG Yox", btts_n, not (rh > 0 and ra > 0)),
            ("1X", w1 + draw, rh >= ra),
            ("X2", draw + w2, ra >= rh),
        ]
        lbl, hits, won = max(cands, key=lambda x: x[1])
        pct = (hits / tot) * 100.0
        if pct >= 75.0:
            total_sig += 1
            if won:
                won_sig += 1
            if len(items) < 12:
                items.append({
                    "date": dt,
                    "home": home,
                    "away": away,
                    "score": f"{rh}-{ra}",
                    "signal": lbl,
                    "pct": round(pct, 1),
                    "won": won,
                })

    wr = round((won_sig / total_sig) * 100.0, 1) if total_sig > 0 else 0.0
    return jsonify({
        "totalSignals": total_sig,
        "wonSignals": won_sig,
        "winRatePct": wr,
        "latestDate": latest_date,
        "items": items,
    })


@app.route("/api/export-xlsx", methods=["GET"])
@auth_required(admin_only=True)
def api_export_xlsx(user, accounts):
    tier = _resolve_tier(user, request.args.get("tier"))
    ensure_tier_loaded(tier)
    db = load_tier_db(tier)
    rows = db.get("rows", [])
    cols = db.get("columns", [])
    if not rows:
        return jsonify({"error": "Baza boşdur"}), 400

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Oyunlar")
    headers = cols or list(rows[0].keys())
    ws.append(headers)
    for r in rows:
        ws.append([r.get(h, "") for h in headers])
    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    return Response(
        bio.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=tipsking_{tier}.xlsx"},
    )


@app.route("/api/upload-db", methods=["POST"])
@auth_required(admin_only=True)
def api_upload_db(user, accounts):
    tier = request.form.get("tier", "vip")
    if tier not in ("vip", "simple", "test"):
        return jsonify({"error": "Yanlış baza növü"}), 400
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "Fayl seçilməyib"}), 400

    combined = []
    cols = []
    for f in files:
        rows, f_cols = parse_uploaded_file(f)
        if rows:
            combined.extend(rows)
            if not cols:
                cols = f_cols

    if not combined:
        return jsonify({"error": "Fayllarda oyun tapılmadı"}), 400

    mode = request.form.get("mode", "replace")
    if mode == "append":
        total, added = merge_rows_into_tier(tier, combined, cols)
        return jsonify({"count": total, "added": added, "tier": tier})

    mapping = auto_detect_mapping(cols)
    save_tier_db(tier, {"rows": combined, "columns": cols, "mapping": mapping})
    return jsonify({"count": len(combined), "added": len(combined), "tier": tier})


GITHUB_UPCOMING_URL = os.environ.get(
    "GITHUB_UPCOMING_URL",
    "https://raw.githubusercontent.com/mamedovazer987-hue/tipsking-pro/main/data/bugun_oyunlar.json",
)
_UPCOMING_CACHE = {"ts": 0, "payload": None}


def _fetch_upcoming_payload(force=False):
    now = time.time()
    if not force and _UPCOMING_CACHE["payload"] and (now - _UPCOMING_CACHE["ts"]) < 300:
        return _UPCOMING_CACHE["payload"]

    payload = None
    try:
        fetch_url = f"{GITHUB_UPCOMING_URL}?t={int(now)}" if force else GITHUB_UPCOMING_URL
        req = urllib.request.Request(fetch_url, headers={"User-Agent": "TipsKingPro/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass

    local_json = os.path.join(DATA_DIR, "bugun_oyunlar.json")
    if payload is None and os.path.exists(local_json):
        with open(local_json, "r", encoding="utf-8") as f:
            payload = json.load(f)

    if payload is None:
        payload = {"date": "", "updatedAt": "", "count": 0, "matches": []}

    _UPCOMING_CACHE["ts"] = now
    _UPCOMING_CACHE["payload"] = payload
    return payload


@app.route("/api/upcoming", methods=["GET"])
@auth_required(admin_only=False)
def api_upcoming(user, accounts):
    force = request.args.get("refresh") == "1"
    return jsonify(_fetch_upcoming_payload(force=force))


@app.route("/api/sync-github", methods=["POST"])
@auth_required(admin_only=True)
def api_sync_github(user, accounts):
    data = request.get_json(silent=True) or {}
    req_tier = data.get("tier", "vip")
    if req_tier == "test":
        total, added = sync_github_to_test(force=True)
        return jsonify({"count": total, "added": added, "tier": "test"})
    total, added = sync_github_to_vip(force=True)
    return jsonify({"count": total, "added": added, "tier": "vip"})


@app.route("/api/mapping", methods=["POST"])
@auth_required(admin_only=True)
def api_save_mapping(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = data.get("tier", "vip")
    mapping = data.get("mapping")
    if tier in ("vip", "simple", "test") and mapping:
        db = load_tier_db(tier)
        db["mapping"] = mapping
        save_tier_db(tier, db)
    return jsonify({"ok": True})


@app.route("/api/reset-db", methods=["POST"])
@auth_required(admin_only=True)
def api_reset_db(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = data.get("tier", "vip")
    if tier in ("vip", "simple"):
        save_tier_db(tier, {"rows": [], "columns": [], "mapping": None})
    return jsonify({"ok": True})


@app.route("/api/accounts", methods=["GET"])
@auth_required(admin_only=True)
def api_list_accounts(user, accounts):
    return jsonify({"accounts": accounts, "today": baku_today_str()})


@app.route("/api/accounts", methods=["POST"])
@auth_required(admin_only=True)
def api_create_account(user, accounts):
    data = request.get_json(silent=True) or {}
    u = str(data.get("username", "")).strip()
    p = str(data.get("password", "")).strip()
    role = data.get("role", "simple")
    perms = data.get("perms", [])
    expires_at = str(data.get("expiresAt", "") or "").strip()
    if not u or not p or role not in ("simple", "vip"):
        return jsonify({"error": "Məlumatlar natamamdır"}), 400
    if any(a["username"] == u for a in accounts):
        return jsonify({"error": "Bu istifadəçi adı artıq var"}), 400
    accounts.append({
        "username": u,
        "password": p,
        "role": role,
        "perms": perms,
        "boundIp": "",
        "expiresAt": expires_at,
    })
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>/perms", methods=["POST"])
@auth_required(admin_only=True)
def api_update_perms(user, accounts, username):
    data = request.get_json(silent=True) or {}
    acc = next((a for a in accounts if a["username"] == username), None)
    if not acc:
        return jsonify({"error": "Tapılmadı"}), 404
    acc["perms"] = data.get("perms", [])
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>/role", methods=["POST"])
@auth_required(admin_only=True)
def api_update_role(user, accounts, username):
    data = request.get_json(silent=True) or {}
    new_role = data.get("role", "")
    if new_role not in ("simple", "vip"):
        return jsonify({"error": "Yanlış rol"}), 400
    acc = next((a for a in accounts if a["username"] == username), None)
    if not acc or acc.get("role") == "admin":
        return jsonify({"error": "Tapılmadı"}), 404
    acc["role"] = new_role
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>/password", methods=["POST"])
@auth_required(admin_only=True)
def api_update_password(user, accounts, username):
    data = request.get_json(silent=True) or {}
    new_pass = str(data.get("password", "")).strip()
    if not new_pass:
        return jsonify({"error": "Şifrə boş ola bilməz"}), 400
    acc = next((a for a in accounts if a["username"] == username), None)
    if not acc:
        return jsonify({"error": "Tapılmadı"}), 404
    acc["password"] = new_pass
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>/expiry", methods=["POST"])
@auth_required(admin_only=True)
def api_update_expiry(user, accounts, username):
    data = request.get_json(silent=True) or {}
    acc = next((a for a in accounts if a["username"] == username), None)
    if not acc:
        return jsonify({"error": "Tapılmadı"}), 404
    acc["expiresAt"] = str(data.get("expiresAt", "") or "").strip()
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>/reset-ip", methods=["POST"])
@auth_required(admin_only=True)
def api_reset_ip(user, accounts, username):
    acc = next((a for a in accounts if a["username"] == username), None)
    if not acc:
        return jsonify({"error": "Tapılmadı"}), 404
    acc["boundIp"] = ""
    save_accounts(accounts)
    return jsonify({"ok": True})


@app.route("/api/accounts/<username>", methods=["DELETE"])
@auth_required(admin_only=True)
def api_delete_account(user, accounts, username):
    new_list = [a for a in accounts if not (a["username"] == username and a["role"] != "admin")]
    save_accounts(new_list)
    return jsonify({"ok": True})


@app.route("/api/accounts/export", methods=["GET"])
@auth_required(admin_only=True)
def api_export_accounts(user, accounts):
    payload = json.dumps(accounts, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=tipsking_accounts_backup.json"},
    )


@app.route("/api/accounts/import", methods=["POST"])
@auth_required(admin_only=True)
def api_import_accounts(user, accounts):
    incoming = None
    if "file" in request.files:
        raw = request.files["file"].read()
        incoming = json.loads(raw.decode("utf-8"))
    else:
        data = request.get_json(silent=True) or {}
        incoming = data.get("accounts")
    if not isinstance(incoming, list):
        return jsonify({"error": "Yanlış JSON formatı"}), 400

    by_user = {a["username"]: a for a in accounts if a.get("role") == "admin"}
    restored = 0
    for item in incoming:
        if not isinstance(item, dict) or not item.get("username") or not item.get("password"):
            continue
        if item.get("role") == "admin" and item["username"] in by_user:
            continue
        by_user[item["username"]] = {
            "username": str(item["username"]).strip(),
            "password": str(item["password"]),
            "role": item.get("role", "simple") if item.get("role") in ("simple", "vip", "admin") else "simple",
            "perms": item.get("perms", []),
            "boundIp": item.get("boundIp", ""),
            "expiresAt": item.get("expiresAt", ""),
        }
        restored += 1

    final_list = list(by_user.values())
    save_accounts(final_list)
    return jsonify({"ok": True, "count": len(final_list), "restored": restored})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
