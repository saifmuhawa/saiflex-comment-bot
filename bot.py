"""
Saiflex Comment Bot
-------------------
When someone comments one of the KEYWORDS on a recent reel/post of
@saiflex.u, the bot:
  1. replies publicly under the comment (this reply is also the bot's memory:
     a comment that already has our reply is never handled twice), and
  2. sends the commenter one private DM with the link (Meta "Private Replies").

Uses only the official Instagram API.

Rules (keywords => link) are managed from the control panel at /admin
(two boxes: the keywords and the link). A saved rule works straight away and
is stored in Render (env var RULES_JSON), so no code change or deploy is needed.

Run modes:
  - Web service (Render):  gunicorn bot:app      -> call GET /run?key=RUN_KEY
                                                    every few minutes from a
                                                    free cron pinger.
  - One-off from terminal: python bot.py
"""

import os
import re
import hmac
import json
import time
import hashlib
import logging
import secrets
import threading
from datetime import datetime, timezone, timedelta

import requests
from flask import Flask, request, jsonify, session, redirect, render_template_string

# ---------------------------------------------------------------- settings
API_VERSION = os.environ.get("API_VERSION", "v23.0")
# Tried in order until one works with the token (Instagram Login vs. Unified/Facebook Login).
API_HOSTS = [h for h in os.environ.get(
    "API_HOSTS", "https://graph.instagram.com,https://graph.facebook.com").split(",") if h]
API = f"{API_HOSTS[0]}/{API_VERSION}"
IG_USER_ID = os.environ.get("IG_USER_ID", "17841424500830128")  # @saiflex.u
TOKEN = os.environ.get("IG_ACCESS_TOKEN", "").strip()
RUN_KEY = os.environ.get("RUN_KEY", "")                     # protects /run
# One rule per video:  keyword, keyword, ... => link   (rules separated by ";" or new lines).
# These are only the starting rules: once a rule is saved from /admin, the saved list wins.
DEFAULT_RULES = """
سهرة, سهره, sahra => https://sahrafilm.com/index.html
sunrise on the reaping, sunrise, صن رايز, سن رايز, سنرايز => https://cinemana.site/search?q=Sunrise+on+the+Reaping
hunger games, هنقر قيم, هنجر جيمز, هنقر جيمز, هنجر قيم => https://cinemana.site/search?q=the+hunger+games
avengers, افنجر, افينجر, اڤنجر => https://cinemana.site/search?q=Avengers
"""
RULES_TEXT = os.environ.get("RULES", "").strip() or DEFAULT_RULES
DM_TEXT = os.environ.get(
    "DM_TEXT",
    "هلا! هاد الرابط اللي وعدتك فيه 🎬\n{link}\n\n"
    "تابع @saiflex.u عشان ما تفوتك الأفلام الجاية 🍿\n"
    "مشاهدة ممتعة!",
)
PUBLIC_REPLY = os.environ.get("PUBLIC_REPLY", "بعتلك الرابط على الخاص 📩")
MEDIA_DAYS = int(os.environ.get("MEDIA_DAYS", "14"))       # how far back to look at posts
MAX_MEDIA = int(os.environ.get("MAX_MEDIA", "10"))
# Lets the bot save its refreshed token, and the rules saved from /admin, into Render by itself.
RENDER_API_KEY = os.environ.get("RENDER_API_KEY", "")
RENDER_SERVICE_ID = os.environ.get("RENDER_SERVICE_ID", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")       # opens the control panel at /admin

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("comment-bot")
_lock = threading.Lock()
_state = {"token": TOKEN, "me": None, "last_refresh": 0.0, "last_run": None, "sent_total": 0}


# ---------------------------------------------------------------- helpers
_AR_DIACRITICS = re.compile("[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")


def normalize(text: str) -> str:
    """Lower-case, drop Arabic diacritics/tatweel and spaces, unify letter variants."""
    t = _AR_DIACRITICS.sub("", text or "").lower()
    t = re.sub("[\u0623\u0625\u0622]", "\u0627", t).replace("\u0629", "\u0647").replace("\u0649", "\u064A")
    return re.sub(r"\s+", "", t)


def split_keys(text: str):
    """Keywords typed by a person: separated by comma (Latin or Arabic), semicolon or new line."""
    out = []
    for k in re.split("[,\u060C;\n]+", text or ""):
        k = re.sub(r"\s+", " ", k).strip()
        if k and k not in out:
            out.append(k)
    return out


def parse_rules(text: str):
    """Text form -> [{"keys": [as typed], "link": url}]"""
    rules = []
    for line in re.split(r"[;\n]+", text):
        if "=>" not in line:
            continue
        keys, link = line.split("=>", 1)
        keys = [k for k in split_keys(keys) if normalize(k)]
        if keys and link.strip():
            rules.append({"keys": keys, "link": link.strip()})
    return rules


def clean_rules(data):
    """Validate a list loaded from JSON; drop anything malformed."""
    rules = []
    for r in data if isinstance(data, list) else []:
        if not isinstance(r, dict) or not isinstance(r.get("keys"), list):
            continue
        keys = [k for k in (str(x).strip() for x in r["keys"]) if normalize(k)]
        link = str(r.get("link", "")).strip()
        if keys and link:
            rules.append({"keys": keys, "link": link})
    return rules


# RULES_RAW is what the panel shows; RULES is the same list prepared for matching.
RULES_RAW = []
RULES = []
KEYWORDS = []  # shown on the status page


def set_rules(raw):
    global RULES_RAW, RULES, KEYWORDS
    RULES_RAW = raw
    RULES = [([normalize(k) for k in r["keys"]], r["link"]) for r in raw]
    KEYWORDS = [k for keys, _ in RULES for k in keys]


def _render_headers():
    return {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"}


def _render_var_url(key: str) -> str:
    return f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars/{key}"


def can_store_rules() -> bool:
    return bool(RENDER_API_KEY and RENDER_SERVICE_ID)


def load_rules() -> bool:
    """Saved rules live in Render (RULES_JSON). Read them from there so they survive
    restarts without a deploy; fall back to this process's env, then to DEFAULT_RULES.
    Returns False when Render could not be reached (so nothing saved gets overwritten)."""
    raw, remote_ok = None, True
    if can_store_rules():
        try:
            r = requests.get(_render_var_url("RULES_JSON"), headers=_render_headers(), timeout=20)
            if r.status_code == 200:
                raw = clean_rules(json.loads(r.json().get("value") or "[]"))
            elif r.status_code != 404:  # 404 = nothing saved yet
                remote_ok = False
                log.warning("could not read saved rules from Render: %s", r.status_code)
        except Exception as e:
            remote_ok = False
            log.warning("could not read saved rules from Render: %s", e)
    if raw is None and os.environ.get("RULES_JSON", "").strip():
        try:
            raw = clean_rules(json.loads(os.environ["RULES_JSON"]))
        except Exception as e:
            log.warning("bad RULES_JSON in env: %s", e)
    if raw is None:
        raw = parse_rules(RULES_TEXT)
    set_rules(raw)
    _state["rules_synced"] = remote_ok
    return remote_ok


def save_rules(raw) -> bool:
    """Apply now, then store in Render. False = live in this process but not stored."""
    set_rules(raw)
    if not can_store_rules():
        return False
    try:
        r = requests.put(_render_var_url("RULES_JSON"), headers=_render_headers(),
                         json={"value": json.dumps(raw, ensure_ascii=False)}, timeout=30)
        if r.status_code >= 300:
            log.warning("could not save rules to Render: %s %s", r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:
        log.warning("could not save rules to Render: %s", e)
        return False


def link_for(text: str):
    """Return the link of the first rule whose keyword appears in the comment, else None."""
    n = normalize(text)
    for keys, link in RULES:
        if any(k in n for k in keys):
            return link
    return None


def matches(text: str) -> bool:
    return link_for(text) is not None


def api(method: str, path: str, **params):
    params["access_token"] = _state["token"]
    url = path if path.startswith("http") else f"{_state.get('api', API)}/{path}"
    if method == "GET":
        r = requests.get(url, params=params, timeout=30)
    else:
        body = params.pop("json", None)
        r = requests.post(url, params=params, json=body, timeout=30)
    data = r.json() if r.content else {}
    if r.status_code >= 400 or "error" in data:
        raise RuntimeError(f"{method} {path} -> {r.status_code}: {data.get('error', data)}")
    return data


def paged(path: str, limit_pages: int = 10, **params):
    data = api("GET", path, **params)
    for _ in range(limit_pages):
        yield from data.get("data", [])
        nxt = data.get("paging", {}).get("next")
        if not nxt:
            return
        r = requests.get(nxt, timeout=30)
        data = r.json()


# ---------------------------------------------------------------- token
def refresh_token_if_needed():
    """Instagram-Login tokens last 60 days; refresh about once a day.
    System-user tokens (Unified login) never expire, so this simply no-ops for them."""
    if time.time() - _state["last_refresh"] < 24 * 3600:
        return
    _state["last_refresh"] = time.time()
    if "graph.instagram.com" not in _state.get("api", API):
        return
    try:
        r = requests.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": _state["token"]},
            timeout=30,
        ).json()
        if "access_token" in r:
            _state["token"] = r["access_token"]
            log.info("token refreshed, valid ~%s days", int(r.get("expires_in", 0)) // 86400)
            save_token_to_render(r["access_token"])
        else:
            log.warning("token refresh failed: %s", r)
    except Exception as e:  # never stop the bot over this
        log.warning("token refresh error: %s", e)


def save_token_to_render(token: str):
    if not (RENDER_API_KEY and RENDER_SERVICE_ID):
        return
    try:
        r = requests.put(
            f"https://api.render.com/v1/services/{RENDER_SERVICE_ID}/env-vars/IG_ACCESS_TOKEN",
            headers={"Authorization": f"Bearer {RENDER_API_KEY}"},
            json={"value": token},
            timeout=30,
        )
        log.info("saved token to Render: %s", r.status_code)
    except Exception as e:
        log.warning("could not save token to Render: %s", e)


# ---------------------------------------------------------------- core
def get_me():
    """Find which API host accepts the token and who we are."""
    if _state["me"]:
        return _state["me"]
    errors = []
    for host in API_HOSTS:
        _state["api"] = f"{host.rstrip('/')}/{API_VERSION}"
        for path, fields in ((IG_USER_ID, "id,username"), ("me", "user_id,username")):
            if not path:
                continue
            try:
                me = api("GET", path, fields=fields)
                if "username" not in me:
                    continue
                ig_id = str(me.get("user_id") or me.get("id"))
                _state["me"] = {"id": ig_id, "username": me["username"]}
                log.info("running as @%s via %s", me["username"], _state["api"])
                return _state["me"]
            except Exception as e:
                errors.append(f"{host} {path}: {e}")
    raise RuntimeError("token not accepted: " + " | ".join(errors))


def already_handled(comment: dict, me: dict) -> bool:
    for rep in comment.get("replies", {}).get("data", []):
        if (rep.get("username") or "").lower() == me["username"].lower():
            return True
    return False


def handle_comment(comment: dict, me: dict, link: str) -> bool:
    cid = comment["id"]
    # 1) public reply first: it is the "done" marker even if the bot restarts
    api("POST", f"{cid}/replies", message=PUBLIC_REPLY)
    # 2) the private DM with the link
    api(
        "POST",
        f"{me['id']}/messages",
        json={"recipient": {"comment_id": cid}, "message": {"text": DM_TEXT.format(link=link)}},
    )
    log.info("sent link to @%s (comment %s)", comment.get("username"), cid)
    return True


def run_once() -> dict:
    if not _state["token"]:
        return {"ok": False, "error": "IG_ACCESS_TOKEN is not set"}
    with _lock:
        try:
            me = get_me()
        except Exception as e:
            _state["last_result"] = {"ok": False, "error": str(e)[:500]}
            raise
        refresh_token_if_needed()
        since = datetime.now(timezone.utc) - timedelta(days=MEDIA_DAYS)
        reply_window = datetime.now(timezone.utc) - timedelta(days=7)  # Meta: private reply within 7 days
        sent, checked, errors = 0, 0, []

        media_list = api("GET", f"{me['id']}/media", fields="id,timestamp,caption", limit=MAX_MEDIA).get("data", [])
        for media in media_list:
            if datetime.fromisoformat(media["timestamp"].replace("+0000", "+00:00")) < since:
                continue
            for c in paged(
                f"{media['id']}/comments",
                fields="id,text,timestamp,username,from{id,username},replies{username}",
                limit=50,
            ):
                checked += 1
                author_id = str((c.get("from") or {}).get("id", ""))
                if author_id == me["id"] or (c.get("username") or "").lower() == me["username"].lower():
                    continue
                link = link_for(c.get("text", ""))
                if not link:
                    continue
                if datetime.fromisoformat(c["timestamp"].replace("+0000", "+00:00")) < reply_window:
                    continue
                if already_handled(c, me):
                    continue
                try:
                    handle_comment(c, me, link)
                    sent += 1
                    time.sleep(2)  # be gentle with rate limits
                except Exception as e:
                    errors.append(str(e))
                    log.error("comment %s: %s", c["id"], e)

        _state["sent_total"] += sent
        _state["last_run"] = datetime.now(timezone.utc).isoformat()
        result = {"ok": not errors, "media": len(media_list), "comments_checked": checked,
                  "sent": sent, "errors": errors[:5]}
        _state["last_result"] = result
        return result


# ---------------------------------------------------------------- background loop
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "300"))  # check comments every 5 minutes


def _loop():
    time.sleep(10)
    while True:
        try:
            if not _state.get("rules_synced", True):
                load_rules()
            log.info("auto run: %s", run_once())
        except Exception as e:
            log.error("auto run failed: %s", e)
            _state["last_result"] = {"ok": False, "error": str(e)[:500]}
        _self_ping()
        time.sleep(POLL_SECONDS)


def _self_ping():
    """Render's free plan sleeps after 15 idle minutes; a request to our own
    public URL counts as traffic and keeps the bot awake."""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    try:
        requests.get(url, timeout=30)
    except Exception as e:
        log.warning("self ping failed: %s", e)


_loop_started = False


def start_loop():
    """Start the polling thread once, inside the process that serves requests."""
    global _loop_started
    if _loop_started or POLL_SECONDS <= 0 or os.environ.get("DISABLE_LOOP") == "1":
        return
    _loop_started = True
    threading.Thread(target=_loop, daemon=True).start()
    log.info("polling loop started (every %ss)", POLL_SECONDS)


load_rules()


# ---------------------------------------------------------------- web
app = Flask(__name__)


@app.before_request
def _ensure_loop():
    start_loop()


@app.get("/")
def health():
    """Public status page; a free uptime pinger hitting this keeps the service awake."""
    return jsonify(status="alive", keywords=KEYWORDS, last_run=_state["last_run"],
                   last_result=_state.get("last_result"), sent_total=_state["sent_total"],
                   account=(_state["me"] or {}).get("username"))


@app.get("/run")
def run_endpoint():
    if RUN_KEY and request.args.get("key") != RUN_KEY:
        return jsonify(ok=False, error="bad key"), 403
    try:
        return jsonify(run_once())
    except Exception as e:
        log.exception("run failed")
        return jsonify(ok=False, error=str(e)), 500


# ---------------------------------------------------------------- control panel (/admin)
# Two boxes (keywords + link). Saving applies the rule at once and stores it in Render.
# The session key comes from secrets that only live in Render, so it survives restarts.
app.secret_key = hashlib.sha256(
    "|".join(["saiflex-panel", ADMIN_PASSWORD, RUN_KEY, RENDER_API_KEY, TOKEN]).encode()
).digest() if ADMIN_PASSWORD else secrets.token_bytes(32)
app.config.update(
    SESSION_COOKIE_NAME="saiflex_panel",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
MIN_PASSWORD = 8
MAX_RULES, MAX_KEYS, MAX_KEY_LEN = 60, 20, 60
_login_fails = {"all": []}          # ip -> [timestamps]; "all" = everybody together
FAIL_WINDOW, FAIL_PER_IP, FAIL_TOTAL = 15 * 60, 5, 30


def _client_ip() -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "?")


def _login_blocked() -> bool:
    now = time.time()
    for k in list(_login_fails):
        _login_fails[k] = [t for t in _login_fails[k] if now - t < FAIL_WINDOW]
        if not _login_fails[k] and k != "all":
            del _login_fails[k]
    return (len(_login_fails.get(_client_ip(), [])) >= FAIL_PER_IP
            or len(_login_fails["all"]) >= FAIL_TOTAL)


def _panel_ready() -> bool:
    return len(ADMIN_PASSWORD) >= MIN_PASSWORD


def _logged_in() -> bool:
    return _panel_ready() and session.get("ok") is True


def _csrf_ok() -> bool:
    sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
    return bool(sent) and hmac.compare_digest(sent, session.get("csrf", ""))


def _flash(kind: str, text: str):
    session["flash"] = [kind, text]


def _ago(iso):
    if not iso:
        return None
    mins = int((datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() // 60)
    if mins < 1:
        return "هلأ"
    if mins < 60:
        return f"قبل {mins} د"
    return f"قبل {mins // 60} س"


def _run_soon():
    """Check comments right after a change instead of waiting for the next round."""
    def job():
        try:
            log.info("run after panel change: %s", run_once())
        except Exception as e:
            log.error("run after panel change failed: %s", e)
    threading.Thread(target=job, daemon=True).start()


def _copy_rules():
    return [{"keys": list(r["keys"]), "link": r["link"]} for r in RULES_RAW]


def _storage_reachable() -> bool:
    """Before changing anything, be sure we are editing the saved list, not a fallback."""
    return _state.get("rules_synced", True) or load_rules()


PANEL_HTML = """<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>لوحة saiflex</title>
<style>
  :root{--bg:#0e0f13;--card:#171920;--line:#262a35;--ink:#f2f3f5;--mute:#9aa0ae;--accent:#ffb020;--ok:#3ddc97;--bad:#ff6b6b}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 "Segoe UI",Tahoma,system-ui,sans-serif}
  .wrap{max-width:640px;margin:0 auto;padding:20px 16px 60px}
  header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:18px}
  h1{font-size:22px;margin:0}
  h2{font-size:16px;margin:0 0 12px;color:var(--mute);font-weight:600}
  .pill{font-size:13px;color:var(--mute);border:1px solid var(--line);border-radius:999px;padding:4px 12px;white-space:nowrap}
  .dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--ok);margin-inline-end:6px}
  .dot.bad{background:var(--bad)}
  .card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:16px}
  label{display:block;font-weight:600;margin:0 0 6px}
  .hint{font-size:13px;color:var(--mute);margin:6px 0 16px}
  input,textarea{width:100%;background:#0f1116;color:var(--ink);border:1px solid var(--line);border-radius:12px;padding:12px 14px;font:inherit}
  input:focus,textarea:focus{outline:2px solid var(--accent);outline-offset:1px;border-color:transparent}
  textarea{min-height:76px;resize:vertical}
  .ltr{direction:ltr;text-align:left}
  button{font:inherit;font-weight:700;border:0;border-radius:12px;padding:12px 18px;cursor:pointer}
  .go{width:100%;background:var(--accent);color:#1a1300;font-size:17px}
  .ghost{background:transparent;color:var(--mute);border:1px solid var(--line);padding:6px 12px;font-weight:600;font-size:13px}
  .ghost.sure{color:#fff;background:var(--bad);border-color:var(--bad)}
  .msg{border-radius:12px;padding:12px 14px;margin-bottom:16px;border:1px solid}
  .msg.ok{border-color:var(--ok);color:var(--ok)} .msg.bad{border-color:var(--bad);color:var(--bad)}
  .msg.warn{border-color:var(--accent);color:var(--accent)}
  .rule{border-top:1px solid var(--line);padding:14px 0}
  .rule:first-of-type{border-top:0;padding-top:0}
  .keys{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px}
  .key{background:#0f1116;border:1px solid var(--line);border-radius:999px;padding:2px 12px;font-size:14px}
  .row{display:flex;align-items:center;justify-content:space-between;gap:10px}
  .link{color:var(--accent);font-size:13px;word-break:break-all;text-decoration:none}
  .tryrow{display:flex;gap:8px} .tryrow button{white-space:nowrap}
  #tryout{font-size:14px;margin-top:10px;min-height:22px;word-break:break-all}
  form.inline{margin:0}
</style>
</head>
<body><div class="wrap">
<header>
  <h1>لوحة saiflex</h1>
  {% if logged %}<span class="pill"><span class="dot{{ '' if alive else ' bad' }}"></span>{{ status }}</span>{% endif %}
</header>

{% if flash %}<div class="msg {{ flash[0] }}">{{ flash[1] }}</div>{% endif %}

{% if not ready %}
  <div class="card">
    <h2>اللوحة لسا مقفلة</h2>
    <p>عشان تفتح، حط كلمة سر للوحة على Render:</p>
    <p>خدمة <b>saiflex-sahra-bot</b> ← <b>Environment</b> ← أضف متغيّر اسمه
    <b class="ltr">ADMIN_PASSWORD</b> وقيمته كلمة السر ({{ minpw }} أحرف على الأقل) ← <b>Save, rebuild, and deploy</b>.</p>
  </div>
{% elif not logged %}
  <form class="card" method="post" action="/admin/login">
    <label for="pw">كلمة السر</label>
    <input id="pw" name="password" type="password" autocomplete="current-password" required autofocus>
    <div class="hint"></div>
    <button class="go">دخول</button>
  </form>
{% else %}
  {% if not stored %}<div class="msg warn">القواعد بتشتغل، بس ما رح تنحفظ إذا السيرفر أعاد التشغيل: ناقص RENDER_API_KEY و RENDER_SERVICE_ID على Render.</div>{% endif %}

  <form class="card" method="post" action="/admin/add">
    <input type="hidden" name="csrf" value="{{ csrf }}">
    <label for="kw">الكلمات (عربي وإنجليزي)</label>
    <textarea id="kw" name="keywords" required placeholder="مثال: سهرة, sahra, سهره"></textarea>
    <div class="hint">افصل بين الكلمات بفاصلة. أي تعليق فيه وحدة منها بيوصله الرابط، حتى لو الكلمة لازقة أو جوّا جملة.</div>
    <label for="ln">الرابط</label>
    <input id="ln" name="link" class="ltr" type="url" inputmode="url" required placeholder="https://">
    <div class="hint">بيشتغل على كل فيديوهاتك من آخر {{ days }} يوم.</div>
    <button class="go">حفظ وتشغيل</button>
  </form>

  <div class="card">
    <h2>جرّب تعليق</h2>
    <div class="tryrow">
      <input id="tryin" placeholder="اكتب تعليق زي ما المتابع بيكتبه">
      <button class="ghost" type="button" id="trybtn">جرّب</button>
    </div>
    <div id="tryout"></div>
  </div>

  <div class="card">
    <h2>القواعد الشغّالة ({{ rules|length }})</h2>
    {% for r in rules %}
    <div class="rule">
      <div class="keys">{% for k in r["keys"] %}<span class="key">{{ k }}</span>{% endfor %}</div>
      <div class="row">
        <a class="link ltr" href="{{ r["link"] }}" target="_blank" rel="noopener noreferrer">{{ r["link"] }}</a>
        <form class="inline" method="post" action="/admin/delete">
          <input type="hidden" name="csrf" value="{{ csrf }}">
          <input type="hidden" name="index" value="{{ loop.index0 }}">
          <input type="hidden" name="link" value="{{ r["link"] }}">
          <button class="ghost del" type="submit">حذف</button>
        </form>
      </div>
    </div>
    {% else %}<p class="hint">ما في قواعد. أضف أول وحدة من فوق.</p>{% endfor %}
  </div>

  <form method="post" action="/admin/logout">
    <input type="hidden" name="csrf" value="{{ csrf }}">
    <button class="ghost">خروج</button>
  </form>

  <script>
  // delete asks once more on the same button (no pop-up)
  document.querySelectorAll('.del').forEach(function(b){
    b.addEventListener('click', function(e){
      if(!b.classList.contains('sure')){
        e.preventDefault(); b.classList.add('sure'); b.textContent='متأكد؟ اكبس كمان مرة';
        setTimeout(function(){ b.classList.remove('sure'); b.textContent='حذف'; }, 4000);
      }
    });
  });
  var tin=document.getElementById('tryin'), tout=document.getElementById('tryout');
  function tryIt(){
    if(!tin.value.trim()){ tout.textContent=''; return; }
    fetch('/admin/test',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF':'{{ csrf }}'},
      body:JSON.stringify({text:tin.value})})
      .then(function(r){return r.json()})
      .then(function(d){ tout.textContent = d.link ? '✅ بيوصله: '+d.link : '❌ ما في قاعدة بتلقط هالتعليق'; })
      .catch(function(){ tout.textContent='صار خطأ، حدّث الصفحة'; });
  }
  document.getElementById('trybtn').addEventListener('click', tryIt);
  tin.addEventListener('keydown', function(e){ if(e.key==='Enter'){ e.preventDefault(); tryIt(); } });
  </script>
{% endif %}
</div></body></html>
"""


@app.get("/admin")
def admin_page():
    logged = _logged_in()
    last = _state.get("last_result") or {}
    alive = bool(_state["token"]) and last.get("ok", True) is not False
    ago = _ago(_state["last_run"])
    status = ("شغّالة" if alive else "في مشكلة") + (f" · آخر فحص {ago}" if ago else "") \
        + f" · {_state['sent_total']} رسالة"
    resp = app.make_response(render_template_string(
        PANEL_HTML, ready=_panel_ready(), logged=logged, flash=session.pop("flash", None),
        rules=RULES_RAW if logged else [], csrf=session.get("csrf", ""), stored=can_store_rules(),
        days=MEDIA_DAYS, minpw=MIN_PASSWORD, alive=alive, status=status))
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.post("/admin/login")
def admin_login():
    if not _panel_ready():
        return redirect("/admin")
    if _login_blocked():
        _flash("bad", "محاولات كثيرة غلط. استنى ربع ساعة وجرّب.")
        return redirect("/admin")
    given = request.form.get("password", "")
    if hmac.compare_digest(hashlib.sha256(given.encode()).digest(),
                           hashlib.sha256(ADMIN_PASSWORD.encode()).digest()):
        session.clear()
        session.permanent = True
        session["ok"] = True
        session["csrf"] = secrets.token_urlsafe(24)
        return redirect("/admin")
    now = time.time()
    _login_fails.setdefault(_client_ip(), []).append(now)
    _login_fails["all"].append(now)
    log.warning("panel: wrong password from %s", _client_ip())
    _flash("bad", "كلمة السر غلط.")
    return redirect("/admin")


@app.post("/admin/logout")
def admin_logout():
    if _logged_in() and _csrf_ok():
        session.clear()
    return redirect("/admin")


@app.post("/admin/add")
def admin_add():
    if not (_logged_in() and _csrf_ok()):
        return redirect("/admin")
    keys = [k for k in split_keys(request.form.get("keywords", "")) if normalize(k)]
    link = request.form.get("link", "").strip()
    short = [k for k in keys if len(normalize(k)) < 2]
    if not keys:
        _flash("bad", "اكتب كلمة وحدة على الأقل.")
    elif short:
        _flash("bad", f"الكلمة «{short[0]}» قصيرة كثير وبتلقط تعليقات غلط. خليها حرفين أو أكثر.")
    elif len(keys) > MAX_KEYS or any(len(k) > MAX_KEY_LEN for k in keys):
        _flash("bad", f"كثير: لحد {MAX_KEYS} كلمة، وكل كلمة لحد {MAX_KEY_LEN} حرف.")
    elif not re.fullmatch(r"https?://[^\s<>\"']{4,800}", link):
        _flash("bad", "الرابط لازم يبدأ بـ https:// وما يكون فيه فراغات.")
    elif not _storage_reachable():
        _flash("bad", "ما قدرت أوصل للقواعد المحفوظة على Render. جرّب كمان دقيقة.")
    else:
        raw = _copy_rules()
        same = next((r for r in raw if r["link"] == link), None)
        owner = {normalize(k): r for r in raw for k in r["keys"]}
        clash = [k for k in keys if normalize(k) in owner and owner[normalize(k)] is not same]
        if clash:
            _flash("bad", f"الكلمة «{clash[0]}» موجودة بقاعدة ثانية. احذف القاعدة القديمة أول.")
        elif not same and len(raw) >= MAX_RULES:
            _flash("bad", f"وصلت الحد ({MAX_RULES} قاعدة). احذف قواعد قديمة.")
        else:
            if same:  # same link again: just add the new words to it
                have = {normalize(k) for k in same["keys"]}
                same["keys"] += [k for k in keys if normalize(k) not in have]
                same["keys"] = same["keys"][:MAX_KEYS * 2]
            else:     # newest first, so it wins if a comment fits two rules
                raw.insert(0, {"keys": keys, "link": link})
            stored = save_rules(raw)
            _run_soon()
            log.info("panel: rule saved (%s keys) stored=%s", len(keys), stored)
            if stored or not can_store_rules():
                _flash("ok", "انحفظت وشغّالة. الأداة عم تفحص التعليقات هلأ.")
            else:
                _flash("warn", "شغّالة هلأ، بس ما انحفظت على Render. اكبس حفظ مرة ثانية بعد شوي.")
    return redirect("/admin")


@app.post("/admin/delete")
def admin_delete():
    if not (_logged_in() and _csrf_ok()):
        return redirect("/admin")
    if not _storage_reachable():
        _flash("bad", "ما قدرت أوصل للقواعد المحفوظة على Render. جرّب كمان دقيقة.")
        return redirect("/admin")
    raw = _copy_rules()
    try:
        i = int(request.form.get("index", "-1"))
    except ValueError:
        i = -1
    if 0 <= i < len(raw) and raw[i]["link"] == request.form.get("link", ""):
        raw.pop(i)
        stored = save_rules(raw)
        log.info("panel: rule deleted stored=%s", stored)
        if stored or not can_store_rules():
            _flash("ok", "انحذفت القاعدة.")
        else:
            _flash("warn", "انحذفت هلأ، بس التغيير ما انحفظ على Render. جرّب مرة ثانية بعد شوي.")
    else:
        _flash("bad", "القائمة تغيّرت. جرّب مرة ثانية.")
    return redirect("/admin")


@app.post("/admin/test")
def admin_test():
    if not (_logged_in() and _csrf_ok()):
        return jsonify(error="login"), 403
    text = str((request.get_json(silent=True) or {}).get("text", ""))[:500]
    return jsonify(link=link_for(text))


if __name__ == "__main__":
    print(run_once())
