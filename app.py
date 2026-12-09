import csv
import io
import json
import os
import secrets
import time
import urllib.request
from functools import wraps

import openpyxl
from flask import Flask, jsonify, request, send_from_directory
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
SESSIONS = {}  # token -> username


def load_accounts():
    if os.path.exists(ACCOUNTS_FILE):
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    default = [
        {
            "username": "mamedov",
            "password": "azer1907",
            "role": "admin",
            "perms": list(ALL_PERMS),
            "boundIp": "",
        }
    ]
    save_accounts(default)
    return default


def save_accounts(accounts):
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(accounts, f, ensure_ascii=False, indent=2)



GITHUB_RAW_BASE = os.environ.get(
    "GITHUB_RAW_BASE",
    "https://raw.githubusercontent.com/mamedovazer987-hue/tipsking-pro/main/data",
)
GITHUB_XLSX_URL = os.environ.get("GITHUB_XLSX_URL", f"{GITHUB_RAW_BASE}/yeni_oyunlar.xlsx")
_LAST_GITHUB_SYNC = 0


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
    rows = [dict(r) for r in reader if any(str(v).strip() for v in r.values())]
    cols = list(reader.fieldnames or [])
    return rows, cols


def parse_xlsx_bytes(raw):
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(it, [])]
    rows = []
    for row in it:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        obj = {}
        for idx, h in enumerate(headers):
            if not h:
                continue
            val = row[idx] if idx < len(row) else ""
            obj[h] = "" if val is None else (val.strftime("%d/%m/%Y") if hasattr(val, "strftime") else val)
        rows.append(obj)
    return rows, [h for h in headers if h]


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
    if filename.lower().endswith(".csv"):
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
    if force or len(current_vip) == 0:
        for base_name in ("baza.xlsx", "baza.csv"):
            _, added = _merge_raw_file_into_tier("vip", base_name, prefer_github=False)
            total_added += added
            if added > 0:
                break

    _, added_new = _merge_raw_file_into_tier("vip", "yeni_oyunlar.xlsx", prefer_github=True)
    total_added += added_new
    total = len(load_tier_db("vip").get("rows", []))
    return total, total_added


def load_tier_db(tier):
    path = DB_FILES.get(tier)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"rows": [], "columns": [], "mapping": None}


def save_tier_db(tier, payload):
    path = DB_FILES[tier]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def get_client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or "unknown"


def auth_required(admin_only=False):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            auth = request.headers.get("Authorization", "")
            token = auth.replace("Bearer ", "").strip()
            username = SESSIONS.get(token)
            if not username:
                return jsonify({"error": "Giriş tələb olunur"}), 401
            accounts = load_accounts()
            user = next((a for a in accounts if a["username"] == username), None)
            if not user:
                return jsonify({"error": "Hesab tapılmadı"}), 401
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
        rows = [dict(r) for r in reader if any(str(v).strip() for v in r.values())]
        cols = list(reader.fieldnames or [])
        return rows, cols

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(it, [])]
    rows = []
    for row in it:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        obj = {}
        for idx, h in enumerate(headers):
            if not h:
                continue
            val = row[idx] if idx < len(row) else ""
            obj[h] = "" if val is None else (val.strftime("%d/%m/%Y") if hasattr(val, "strftime") else val)
        rows.append(obj)
    return rows, [h for h in headers if h]


@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    u = str(data.get("username", "")).strip()
    p = str(data.get("password", ""))
    accounts = load_accounts()
    acc = next((a for a in accounts if a["username"] == u and a["password"] == p), None)
    if not acc:
        return jsonify({"error": "İstifadəçi adı və ya şifrə səhvdir."}), 401

    if acc["role"] != "admin":
        ip = get_client_ip()
        if not acc.get("boundIp"):
            acc["boundIp"] = ip
            save_accounts(accounts)
        elif acc["boundIp"] != ip:
            return jsonify({
                "error": f"Bu hesab başqa IP ({acc['boundIp']}) üzərindən aktivdir. Yalnız 1 istifadəçi girə bilər."
            }), 403

    token = secrets.token_urlsafe(24)
    SESSIONS[token] = acc["username"]
    return jsonify({
        "token": token,
        "user": {"username": acc["username"], "role": acc["role"], "perms": acc.get("perms", [])},
    })


@app.route("/api/data", methods=["GET"])
@auth_required(admin_only=False)
def api_get_data(user, accounts):
    tier = request.args.get("tier")
    if user["role"] != "admin":
        tier = "vip" if user["role"] == "vip" else "simple"
    elif tier not in ("vip", "simple"):
        tier = "vip"

    if len(load_tier_db("vip").get("rows", [])) == 0:
        sync_github_to_vip(force=True)
    elif tier == "vip":
        sync_github_to_vip(force=False)
    if tier == "simple" and len(load_tier_db("simple").get("rows", [])) == 0:
        for s_name in ("sade_baza.xlsx", "sade_baza.csv"):
            _, s_added = _merge_raw_file_into_tier("simple", s_name, prefer_github=False)
            if s_added > 0:
                break

    db = load_tier_db(tier)
    vip_cnt = len(load_tier_db("vip").get("rows", []))
    sim_cnt = len(load_tier_db("simple").get("rows", []))
    return jsonify({
        "tier": tier,
        "rows": db.get("rows", []),
        "columns": db.get("columns", []),
        "mapping": db.get("mapping"),
        "counts": {"vip": vip_cnt, "simple": sim_cnt},
    })


@app.route("/api/upload-db", methods=["POST"])
@auth_required(admin_only=True)
def api_upload_db(user, accounts):
    tier = request.form.get("tier", "vip")
    if tier not in ("vip", "simple"):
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


@app.route("/api/upcoming", methods=["GET"])
@auth_required(admin_only=False)
def api_upcoming(user, accounts):
    now = time.time()
    force = request.args.get("refresh") == "1"
    if not force and _UPCOMING_CACHE["payload"] and (now - _UPCOMING_CACHE["ts"]) < 300:
        return jsonify(_UPCOMING_CACHE["payload"])

    payload = None
    try:
        req = urllib.request.Request(GITHUB_UPCOMING_URL, headers={"User-Agent": "TipsKingPro/1.0"})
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
    return jsonify(payload)


@app.route("/api/sync-github", methods=["POST"])
@auth_required(admin_only=True)
def api_sync_github(user, accounts):
    total, added = sync_github_to_vip(force=True)
    return jsonify({"count": total, "added": added, "tier": "vip"})


@app.route("/api/mapping", methods=["POST"])
@auth_required(admin_only=True)
def api_save_mapping(user, accounts):
    data = request.get_json(silent=True) or {}
    tier = data.get("tier", "vip")
    mapping = data.get("mapping")
    if tier in ("vip", "simple") and mapping:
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
    return jsonify({"accounts": accounts})


@app.route("/api/accounts", methods=["POST"])
@auth_required(admin_only=True)
def api_create_account(user, accounts):
    data = request.get_json(silent=True) or {}
    u = str(data.get("username", "")).strip()
    p = str(data.get("password", "")).strip()
    role = data.get("role", "simple")
    perms = data.get("perms", [])
    if not u or not p or role not in ("simple", "vip"):
        return jsonify({"error": "Məlumatlar natamamdır"}), 400
    if any(a["username"] == u for a in accounts):
        return jsonify({"error": "Bu istifadəçi adı artıq var"}), 400
    accounts.append({"username": u, "password": p, "role": role, "perms": perms, "boundIp": ""})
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


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
