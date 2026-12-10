"""
relay_server.py — Cricket Control Panel relay (VPS-side)
v2 — bugfixes:
  [CRIT] xball + batsman_out passthrough in ball_event
  [CRIT] hash-only auth works (sha256 index)
  [HIGH] match_key validation (no path injection)
  [HIGH] session memory leak fixed
  [HIGH] token scrubbing in all logs
  [MED]  accept-then-close, stale panel re-check, api_match age check
  [MED]  dispatch backlog drop now warns (rate-limited)
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import websockets
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from auth_store import AuthStore, DeviceMacMismatchError, normalize_device_mac
from entity_stream import normalize_upstream, slim_match

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import uvloop
    uvloop.install()
except ImportError:
    pass

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


def _dumps(obj) -> str:
    if _orjson is not None:
        try:
            return _orjson.dumps(obj).decode("utf-8")
        except Exception:
            pass
    return json.dumps(obj, separators=(",", ":"), default=str)


# ═══════════════════════════════════════════════════════════
#  CONFIG
# ═══════════════════════════════════════════════════════════
log = logging.getLogger("relay")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_ES_TOKEN = os.environ.get("ES_TOKEN", "").strip()
PUSH_TOKEN = os.environ.get("ES_PUSH_TOKEN", "").strip() or _ES_TOKEN
REST_TOKEN = os.environ.get("ES_REST_TOKEN", "").strip() or _ES_TOKEN
PUSH_ENABLED = os.environ.get("ES_PUSH_ENABLED", "0").strip().lower() not in (
    "0", "false", "no", "off",
)
PUSH_URL   = os.environ.get("ES_PUSH_URL", "ws://webhook.entitysport.com:8087/connect")

_REST_RAW  = os.environ.get("ES_REST_BASE", "https://restapi.entitysport.com/v2").strip()
REST_BASE  = _REST_RAW.split("?")[0].rstrip("/")
REST_BASE  = re.sub(r"/matches/?$", "", REST_BASE).rstrip("/")

APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8443"))

USERS_FILE = Path(os.environ.get("USERS_FILE", "users.json"))
SERVICE_KEYS_FILE = Path(
    os.environ.get("SERVICE_KEYS_FILE")
    or (Path(__file__).resolve().parent / "service_keys.json")
)
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
SERVICE_KEY_CATEGORIES = {"delivery", "wicket", "batsman"}
BASE_DIR = Path(__file__).resolve().parent
LANDING_PAGE = BASE_DIR / "landing.html"
LANDING_CSS = BASE_DIR / "landing.css"
LANDING_JS = BASE_DIR / "landing.js"
LANDING_LOGO = BASE_DIR / "landing-logo.png"
ADMIN_PAGE = BASE_DIR / "admin.html"
ADMIN_CSS = BASE_DIR / "admin.css"
ADMIN_JS = BASE_DIR / "admin.js"
APP_INSTALLER_FILE = Path(
    os.environ.get("APP_INSTALLER_FILE")
    or (BASE_DIR / "downloads" / "DarkMullingSystemSetup.exe")
)

STATUS_MAP = {1: "not_started", 2: "completed", 3: "started", 4: "cancelled"}

MAX_CACHE = 500
CACHE_FRESH_MS = 60_000
REST_REFRESH_S = 25
CONN_QUEUE_SIZE = 500
MAX_DISPATCH_TASKS = 1000
BACKLOG_WARN_INTERVAL_S = 10.0

# ── token scrubbing ────────────────────────────────────
_TOKEN_RE = re.compile(r"(token=)[^&\s'\"<>]+", re.I)


def _scrub(obj) -> str:
    """Strip ES tokens from any exception/log string."""
    s = str(obj)
    s = _TOKEN_RE.sub(r"\1<redacted>", s)
    for v in (PUSH_TOKEN, REST_TOKEN):
        if v and len(v) > 8:
            s = s.replace(v, "<redacted>")
    return s


# ── match key validation ──────────────────────────────
_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def _valid_match_key(k: str) -> bool:
    return bool(k and _KEY_RE.match(k))


# ═══════════════════════════════════════════════════════════
#  USER DB  — hash-only + legacy plaintext + key_hash index
# ═══════════════════════════════════════════════════════════
USERS: dict[str, dict] = {}
_HASH_INDEX: dict[str, str] = {}     # sha256hex -> USERS key
AUTH_STORE: AuthStore | None = None
_AUTH_WS_SESSIONS: dict[str, set[WebSocket]] = {}


def _rebuild_hash_index():
    global _HASH_INDEX
    idx: dict[str, str] = {}
    for uid, u in USERS.items():
        kh = u.get("key_hash")
        if not kh:
            continue
        algo, _, digest = kh.partition(":")
        if algo != "sha256" or not digest:
            continue
        idx[digest.strip().lower()] = uid
    _HASH_INDEX = idx


def _load_users():
    global USERS
    try:
        if USERS_FILE.exists():
            USERS = json.loads(USERS_FILE.read_text(encoding="utf-8"))
            log.info("loaded %d users from %s", len(USERS), USERS_FILE)
        else:
            USERS = {}
            log.warning(
                "users file not found: %s (legacy user-key authentication disabled)",
                USERS_FILE,
            )
    except Exception as e:
        USERS = {}
        log.error("users load error: %s", _scrub(e))
    _rebuild_hash_index()


def check_user_key(key: str) -> bool:
    """
    Supports 3 formats in users.json:

      1) {"usr_xxx": {"expires": 123}}                          ← plaintext
      2) {"usr_xxx": {"key_hash": "sha256:<hex>", "expires": 123}}  ← legacy hash
      3) {"cust_001": {"key_hash": "sha256:<hex>", "expires": 123}} ← hash-only (best)

    Format 3 is the only one where the file never contains the actual key.
    """
    if not key or not key.startswith("usr_"):
        return False
    now = time.time()

    # 1) hash-index lookup (hash-only entries)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    uid = _HASH_INDEX.get(digest)
    if uid:
        u = USERS.get(uid) or {}
        exp = u.get("expires")
        if exp and exp < now:
            return False
        return True

    # 2) legacy plaintext
    u = USERS.get(key)
    if not u:
        return False
    exp = u.get("expires")
    if exp and exp < now:
        return False
    kh = u.get("key_hash")
    if kh:
        algo, _, h = kh.partition(":")
        if algo != "sha256":
            return False
        if hashlib.sha256(key.encode("utf-8")).hexdigest() != h.strip().lower():
            return False
    return True


SERVICE_KEYS: dict[str, set[str]] = {}


def _load_service_keys():
    global SERVICE_KEYS
    try:
        raw = json.loads(SERVICE_KEYS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        SERVICE_KEYS = {}
        log.warning("service keys file not found: %s (clicker starts disabled)", SERVICE_KEYS_FILE)
        return
    except (OSError, json.JSONDecodeError) as e:
        SERVICE_KEYS = {}
        log.error("service keys load error: %s", e)
        return

    if not isinstance(raw, dict):
        SERVICE_KEYS = {}
        log.error("service keys file must contain a category-to-hashes object")
        return

    loaded: dict[str, set[str]] = {}
    for category, hashes in raw.items():
        if category not in SERVICE_KEY_CATEGORIES:
            log.warning("ignoring unknown service-key category: %s", category)
            continue
        if not isinstance(hashes, list):
            log.warning("service-key hashes for %s must be a list", category)
            continue
        valid_hashes = set()
        for value in hashes:
            if not isinstance(value, str):
                log.warning("ignoring invalid service-key hash for %s", category)
                continue
            algorithm, separator, digest = value.partition(":")
            if (not separator or algorithm != "sha256"
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
                log.warning("ignoring invalid service-key hash for %s", category)
                continue
            valid_hashes.add(digest.lower())
        loaded[category] = valid_hashes

    SERVICE_KEYS = loaded
    key_count = sum(len(hashes) for hashes in loaded.values())
    log.info("loaded %d service-key hashes across %d categories", key_count, len(loaded))


def check_service_key(category: str, key: str) -> bool:
    if category not in SERVICE_KEY_CATEGORIES or not key:
        return False
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return any(
        hmac.compare_digest(digest, configured_hash)
        for configured_hash in SERVICE_KEYS.get(category, set())
    )


# ═══════════════════════════════════════════════════════════
#  STATE
# ═══════════════════════════════════════════════════════════
client = httpx.AsyncClient(timeout=15)

UP = {"connected": False, "msgs": 0, "last": 0.0}

LATEST_OBJ: "OrderedDict[str, dict]" = OrderedDict()
FIX: "OrderedDict[str, dict]" = OrderedDict()
_fix_pending: set[str] = set()
_dispatch_tasks: set[asyncio.Task] = set()
_last_backlog_warn_ts: float = 0.0

_rest = {
    "ts": 0.0, "rows": [], "last_error": "",
    "last_ok_ts": 0.0, "refreshing": False,
}
_rest_lock = asyncio.Lock()


def _lr_put(store: "OrderedDict[str, dict]", key: str, val: dict):
    store[key] = val
    store.move_to_end(key)
    while len(store) > MAX_CACHE:
        store.popitem(last=False)


def _lr_get(store: "OrderedDict[str, dict]", key: str):
    v = store.get(key)
    if v is not None:
        store.move_to_end(key)
    return v


def _schedule(coro_fn, *args):
    global _last_backlog_warn_ts
    if len(_dispatch_tasks) >= MAX_DISPATCH_TASKS:
        now = time.time()
        if now - _last_backlog_warn_ts >= BACKLOG_WARN_INTERVAL_S:
            _last_backlog_warn_ts = now
            log.warning(
                "dispatch backlog full (%d >= %d), dropping task — "
                "ball events may be missed",
                len(_dispatch_tasks), MAX_DISPATCH_TASKS,
            )
        return
    t = asyncio.create_task(coro_fn(*args))
    _dispatch_tasks.add(t)
    t.add_done_callback(_dispatch_tasks.discard)


# ═══════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════
def _i(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def fixture_row(mi):
    ta, tb = mi.get("teama") or {}, mi.get("teamb") or {}
    return {
        "key": str(mi.get("match_id")),
        "title": mi.get("title") or mi.get("short_title") or "",
        "format": mi.get("format_str") or "",
        "status": STATUS_MAP.get(_i(mi.get("status")), "not_started"),
        "start_at": mi.get("timestamp_start"),
        "teams": {"a": {"name": ta.get("name")}, "b": {"name": tb.get("name")}},
    }


def _fresh(obj):
    d = dict(obj)
    d["_server_ts"] = time.time() * 1000
    d.pop("_lag_ms", None)
    return d


# ═══════════════════════════════════════════════════════════
#  REST POLLING  (scrubbed errors)
# ═══════════════════════════════════════════════════════════
async def _fetch_status(status: int, per_page: int):
    try:
        r = await client.get(
            f"{REST_BASE}/matches/",
            params={"status": status, "per_page": per_page, "paged": 1, "token": REST_TOKEN},
        )
        if not r.is_success:
            return {"status": status, "error": f"HTTP {r.status_code}", "rows": []}
        resp = r.json().get("response")
        if not isinstance(resp, dict):
            return {"status": status, "error": "unexpected response type", "rows": []}
        items = resp.get("items") or []
        rows = [fixture_row(i) for i in items if isinstance(i, dict) and i.get("match_id")]
        return {"status": status, "error": "", "rows": rows}
    except Exception as e:
        return {"status": status, "error": f"exception: {_scrub(e)}", "rows": []}


async def _do_rest_fetch():
    if not REST_TOKEN:
        return
    async with _rest_lock:
        if _rest["refreshing"]:
            return
        _rest["refreshing"] = True
        try:
            parts = await asyncio.gather(
                _fetch_status(3, 50),
                _fetch_status(1, 50),
                _fetch_status(2, 50),
                _fetch_status(4, 20),
            )
            errors = [_scrub(p["error"]) for p in parts if p["error"]]
            merged: dict[str, dict] = {}
            for p in parts:
                for row in p["rows"]:
                    if row["key"] not in merged:
                        merged[row["key"]] = row
            rows = list(merged.values())
            now = time.time()
            _rest["rows"] = rows
            _rest["ts"] = now
            if not errors:
                _rest["last_error"] = ""
                _rest["last_ok_ts"] = now
            else:
                _rest["last_error"] = "; ".join(errors)
                log.warning("REST partial failure: %s", _rest["last_error"])
            log.info("REST refresh: %d fixtures", len(rows))
        finally:
            _rest["refreshing"] = False


async def _fixture_refresh_loop():
    if not REST_TOKEN:
        log.warning("ES_REST_TOKEN missing — fixture limited to push only")
        return
    try:
        await _do_rest_fetch()
    except Exception as e:
        log.warning("initial REST fetch failed: %s", _scrub(e))
    while True:
        await asyncio.sleep(REST_REFRESH_S)
        try:
            await _do_rest_fetch()
        except Exception as e:
            log.warning("periodic REST fetch failed: %s", _scrub(e))


# ═══════════════════════════════════════════════════════════
#  FIX (push fallback metadata)
# ═══════════════════════════════════════════════════════════
def _create_stub_fix(mid: str):
    if mid in FIX:
        return
    _lr_put(FIX, mid, {
        "key": mid, "title": f"Match {mid}", "format": "",
        "status": "started", "start_at": None,
        "teams": {"a": {}, "b": {}},
    })


async def _fetch_fix_metadata(mid: str):
    try:
        if not REST_TOKEN:
            _create_stub_fix(mid)
            return
        r = await client.get(f"{REST_BASE}/matches/{mid}/info", params={"token": REST_TOKEN})
        if not r.is_success:
            _create_stub_fix(mid)
            return
        resp = r.json().get("response") or {}
        mi = resp.get("match_info") if isinstance(resp.get("match_info"), dict) else resp
        if isinstance(mi, dict) and mi.get("match_id"):
            _lr_put(FIX, mid, fixture_row(mi))
            log.info("FIX populated via REST: %s → %s", mid, FIX[mid].get("title"))
        else:
            _create_stub_fix(mid)
    except Exception as e:
        log.warning("FIX fetch %s failed: %s", mid, _scrub(e))
        _create_stub_fix(mid)
    finally:
        _fix_pending.discard(mid)


def _ensure_fix(mid: str):
    if mid in FIX:
        return
    if REST_TOKEN:
        if mid not in _fix_pending:
            _fix_pending.add(mid)
            _schedule(_fetch_fix_metadata, mid)
        return
    _create_stub_fix(mid)


# ═══════════════════════════════════════════════════════════
#  PER-USER SESSIONS  (with cleanup)
# ═══════════════════════════════════════════════════════════
class UserSession:
    def __init__(self, user_key: str):
        self.user_key = user_key
        self.panels: dict[WebSocket, str] = {}
        self.clickers: dict[WebSocket, str] = {}

    def panel_targets(self, mid: str) -> list[WebSocket]:
        return [ws for ws, w in self.panels.items() if w == mid]


_sessions: dict[str, UserSession] = {}


def _session(user_key: str) -> UserSession:
    s = _sessions.get(user_key)
    if s is None:
        s = UserSession(user_key)
        _sessions[user_key] = s
    return s


def _maybe_cleanup_session(token: str):
    sess = _sessions.get(token)
    if sess is not None and not sess.panels and not sess.clickers:
        _sessions.pop(token, None)


# ═══════════════════════════════════════════════════════════
#  DISPATCH  (per-panel stale re-check)
# ═══════════════════════════════════════════════════════════
async def _dispatch_event(mid: str, out: dict):
    txt = _dumps(out)
    for sess in list(_sessions.values()):
        for clicker, clicker_match in list(sess.clickers.items()):
            if clicker_match != mid:
                continue
            try:
                await clicker.send_text(txt)
            except Exception:
                sess.clickers.pop(clicker, None)
        targets = sess.panel_targets(mid)
        dead = []
        for p in targets:
            if sess.panels.get(p) != mid:
                continue
            try:
                await p.send_text(txt)
            except Exception:
                dead.append(p)
        for p in dead:
            sess.panels.pop(p, None)


async def _dispatch_match(mid: str, out: dict):
    txt = _dumps(out)
    for sess in list(_sessions.values()):
        targets = sess.panel_targets(mid)
        dead = []
        for p in targets:
            if sess.panels.get(p) != mid:
                continue
            try:
                await p.send_text(txt)
            except Exception:
                dead.append(p)
        for p in dead:
            sess.panels.pop(p, None)


# ═══════════════════════════════════════════════════════════
#  UPSTREAM  — xball + batsman_out passthrough
# ═══════════════════════════════════════════════════════════
def handle_upstream(raw):
    update = normalize_upstream(raw)
    if update is None:
        return
    mid = update["id"]
    match_info = update["match_info"]

    if match_info.get("match_id"):
        _lr_put(FIX, mid, fixture_row(match_info))
        _fix_pending.discard(mid)
    else:
        _ensure_fix(mid)

    if update["kind"] == "event":
        _schedule(_dispatch_event, mid, update["payload"])
        return

    _lr_put(LATEST_OBJ, mid, update["payload"])
    _schedule(_dispatch_match, mid, update["payload"])


async def upstream_loop():
    if not PUSH_TOKEN:
        log.warning("ES_PUSH_TOKEN missing — push disabled")
        return
    url = f"{PUSH_URL}?token={PUSH_TOKEN}"
    delay = 3
    while True:
        t0 = time.time()
        msgs0 = UP["msgs"]
        try:
            async with websockets.connect(url, ping_interval=None, max_size=None) as ws:
                UP["connected"] = True
                log.info("Entity push connected")
                async for raw in ws:
                    UP["msgs"] += 1
                    UP["last"] = time.time()
                    try:
                        handle_upstream(raw)
                    except Exception as e:
                        log.warning("push message skip: %s", _scrub(e))
                    await asyncio.sleep(0)
                log.warning("Entity push server close (code=%s)", ws.close_code)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Entity push disconnected: %s", _scrub(e))
        UP["connected"] = False
        if time.time() - t0 > 30 or UP["msgs"] > msgs0:
            delay = 3
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


# ═══════════════════════════════════════════════════════════
#  APP + LIFESPAN
# ═══════════════════════════════════════════════════════════
def _validate_deployment_config(database_url: str) -> None:
    if APP_ENV not in {"development", "production"}:
        raise RuntimeError("APP_ENV must be 'development' or 'production'")
    if APP_ENV != "production":
        return
    if not database_url:
        raise RuntimeError("DATABASE_URL is required in production")
    if not ALLOWED_ORIGINS or "*" in ALLOWED_ORIGINS:
        raise RuntimeError(
            "ALLOWED_ORIGINS must contain explicit trusted origins in production"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global AUTH_STORE
    _load_users()
    _load_service_keys()
    database_url = os.environ.get("DATABASE_URL", "").strip()
    _validate_deployment_config(database_url)
    if database_url:
        AUTH_STORE = await AuthStore.connect(database_url)
        await AUTH_STORE.seed_entity_push_token(PUSH_TOKEN)
        admin_values = (
            os.environ.get("BOOTSTRAP_ADMIN_USERNAME", "").strip(),
            os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "").strip(),
            os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", ""),
        )
        if any(admin_values) and not all(admin_values):
            raise RuntimeError(
                "Set BOOTSTRAP_ADMIN_USERNAME, BOOTSTRAP_ADMIN_EMAIL, "
                "and BOOTSTRAP_ADMIN_PASSWORD together"
            )
        if all(admin_values):
            await AUTH_STORE.bootstrap_admin(*admin_values)
    else:
        log.warning("DATABASE_URL missing — username/password login disabled")
    if ALLOWED_ORIGINS == ["*"]:
        log.warning("CORS allow_origins=['*'] — set ALLOWED_ORIGINS in production")
    tasks = []
    if PUSH_TOKEN and PUSH_ENABLED:
        tasks.append(asyncio.create_task(upstream_loop()))
    elif PUSH_TOKEN:
        log.info("Entity push disabled on relay; desktop main owns the push connection")
    if REST_TOKEN:
        tasks.append(asyncio.create_task(_fixture_refresh_loop()))
    log.info("relay up | REST=%s | push=%s | users=%d | hashed=%d",
             bool(REST_TOKEN), bool(PUSH_TOKEN and PUSH_ENABLED), len(USERS), len(_HASH_INDEX))
    yield
    for t in tasks:
        t.cancel()
        try:
            await t
        except BaseException:
            pass
    for t in list(_dispatch_tasks):
        t.cancel()
    if _dispatch_tasks:
        await asyncio.gather(*_dispatch_tasks, return_exceptions=True)
    await client.aclose()
    if AUTH_STORE:
        await AUTH_STORE.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _bearer_value(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer token")
    return authorization[7:].strip()


async def _auth_header(authorization: str | None) -> str:
    key = _bearer_value(authorization)
    if check_user_key(key):
        return key
    if AUTH_STORE:
        session = await AUTH_STORE.find_session(key)
        if session:
            return f"app:{session['id']}"
    raise HTTPException(401, "invalid or expired session")


async def _require_admin(authorization: str | None) -> dict:
    token = _bearer_value(authorization)
    if AUTH_STORE is None:
        raise HTTPException(503, "database authentication is not configured")
    session = await AUTH_STORE.find_session(token)
    if session is None:
        raise HTTPException(401, "invalid or expired session")
    if session["role"] != "admin":
        raise HTTPException(403, "admin access required")
    return dict(session)


async def _close_auth_session_sockets(session_ids: list[str]) -> None:
    for session_id in session_ids:
        for socket in list(_AUTH_WS_SESSIONS.pop(session_id, set())):
            try:
                await socket.close(code=4401, reason="session access revoked")
            except Exception:
                pass


def _admin_user_json(user: dict) -> dict:
    result = dict(user)
    created_at = result.get("created_at")
    if created_at is not None:
        result["created_at"] = created_at.isoformat()
    return result


@app.get("/", response_class=HTMLResponse)
async def landing_page():
    if not LANDING_PAGE.is_file():
        raise HTTPException(404, "landing page is missing")
    return FileResponse(LANDING_PAGE, media_type="text/html")


@app.get("/landing.css")
async def landing_css():
    if not LANDING_CSS.is_file():
        raise HTTPException(404, "landing stylesheet is missing")
    return FileResponse(
        LANDING_CSS,
        media_type="text/css",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/landing.js")
async def landing_js():
    if not LANDING_JS.is_file():
        raise HTTPException(404, "landing script is missing")
    return FileResponse(
        LANDING_JS,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/landing-logo.png")
async def landing_logo():
    if not LANDING_LOGO.is_file():
        raise HTTPException(404, "landing logo is missing")
    return FileResponse(
        LANDING_LOGO,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    if not ADMIN_PAGE.is_file():
        raise HTTPException(404, "admin panel is missing")
    return FileResponse(
        ADMIN_PAGE,
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin.css")
async def admin_css():
    if not ADMIN_CSS.is_file():
        raise HTTPException(404, "admin stylesheet is missing")
    return FileResponse(
        ADMIN_CSS,
        media_type="text/css",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin.js")
async def admin_js():
    if not ADMIN_JS.is_file():
        raise HTTPException(404, "admin script is missing")
    return FileResponse(
        ADMIN_JS,
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/app/download-info")
async def app_download_info():
    if not APP_INSTALLER_FILE.is_file():
        return {"available": False, "filename": "DarkMullingSystemSetup.exe", "size_bytes": 0}
    return {
        "available": True,
        "filename": "DarkMullingSystemSetup.exe",
        "size_bytes": APP_INSTALLER_FILE.stat().st_size,
    }


@app.get("/download")
async def app_download():
    if not APP_INSTALLER_FILE.is_file():
        raise HTTPException(503, "App installer is not available yet")
    return FileResponse(
        APP_INSTALLER_FILE,
        media_type="application/vnd.microsoft.portable-executable",
        filename="DarkMullingSystemSetup.exe",
    )


@app.post("/api/auth/signup", status_code=201)
async def api_auth_signup(req: Request):
    if AUTH_STORE is None:
        raise HTTPException(503, "Account registration is not configured")
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    username = body.get("username")
    email = body.get("email")
    password = body.get("password")
    if not isinstance(username, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]{3,32}", username.strip()
    ):
        raise HTTPException(
            400, "Username must be 3-32 letters, numbers, dots, underscores or hyphens"
        )
    if (
        not isinstance(email, str)
        or len(email.strip()) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email.strip())
    ):
        raise HTTPException(400, "A valid email address is required")
    if not isinstance(password, str) or len(password) < 10 or len(password) > 1024:
        raise HTTPException(400, "Password must be at least 10 characters")

    try:
        user = await AUTH_STORE.register_user(
            username.strip(), email.strip().lower(), password
        )
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return {"status": "ok", "user": user, "approved": True}


@app.post("/api/auth/login")
async def api_auth_login(req: Request):
    if AUTH_STORE is None:
        raise HTTPException(503, "password authentication is not configured")
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    identifier = body.get("identifier")
    password = body.get("password")
    if (not isinstance(identifier, str) or not identifier.strip()
            or not isinstance(password, str) or not password or len(password) > 1024):
        raise HTTPException(400, "username/email and password are required")
    result = await AUTH_STORE.authenticate(identifier, password, admin_only=True)
    if result is None:
        raise HTTPException(401, "invalid credentials or account not approved")
    return result


@app.post("/api/auth/desktop-login")
async def api_auth_desktop_login(req: Request):
    if AUTH_STORE is None:
        raise HTTPException(503, "password authentication is not configured")
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    identifier = body.get("identifier")
    password = body.get("password")
    device_mac = body.get("device_mac")
    if (
        not isinstance(identifier, str)
        or not identifier.strip()
        or not isinstance(password, str)
        or not password
        or len(password) > 1024
    ):
        raise HTTPException(400, "username/email and password are required")
    try:
        device_mac = normalize_device_mac(device_mac)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    if not await AUTH_STORE.get_entity_push_token():
        raise HTTPException(503, "EntitySports push token is not configured")
    try:
        result = await AUTH_STORE.authenticate_desktop(
            identifier, password, device_mac
        )
    except DeviceMacMismatchError as e:
        raise HTTPException(
            403,
            "This account is registered to another device. Contact an administrator to reset it.",
        ) from e
    if result is None:
        raise HTTPException(401, "invalid credentials or account not approved")
    return result


@app.get("/api/auth/entity-push-token")
async def api_auth_entity_push_token(authorization: str | None = Header(None)):
    token = _bearer_value(authorization)
    if AUTH_STORE is None:
        raise HTTPException(503, "password authentication is not configured")
    session = await AUTH_STORE.find_session(token)
    if session is None:
        raise HTTPException(401, "invalid or expired session")
    if (
        session["client_type"] != "desktop"
        or not session["device_mac"]
        or session["device_mac"] != session["registered_device_mac"]
    ):
        raise HTTPException(403, "a registered desktop session is required")
    push_token = await AUTH_STORE.get_entity_push_token()
    if not push_token:
        raise HTTPException(503, "EntitySports push token is not configured")
    return JSONResponse(
        {"es_token": push_token},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/auth/ws-ticket")
async def api_auth_ws_ticket(authorization: str | None = Header(None)):
    token = _bearer_value(authorization)
    if AUTH_STORE is None:
        raise HTTPException(503, "password authentication is not configured")
    if await AUTH_STORE.find_session(token) is None:
        raise HTTPException(401, "invalid or expired session")
    ticket = await AUTH_STORE.create_ticket(token)
    if ticket is None:
        raise HTTPException(401, "invalid or expired session")
    return {"ticket": ticket, "expires_in": 30}


@app.post("/api/auth/logout")
async def api_auth_logout(authorization: str | None = Header(None)):
    token = _bearer_value(authorization)
    if AUTH_STORE is None:
        raise HTTPException(503, "password authentication is not configured")
    revoked = await AUTH_STORE.revoke_session(token)
    if revoked is None:
        raise HTTPException(401, "invalid or expired session")
    await _close_auth_session_sockets([str(revoked["id"])])
    return {"status": "ok"}


@app.get("/api/admin/status")
async def api_admin_status(authorization: str | None = Header(None)):
    session = await _require_admin(authorization)
    assert AUTH_STORE is not None
    return {
        "status": "ok",
        "user": {
            "id": session["user_id"],
            "username": session["username"],
            "email": session["email"],
            "role": session["role"],
        },
        "database": await AUTH_STORE.database_stats(),
    }


@app.get("/api/admin/settings/entity-push-token")
async def api_admin_get_entity_push_token(authorization: str | None = Header(None)):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    return {
        "status": "ok",
        "configured": bool(await AUTH_STORE.get_entity_push_token()),
    }


@app.put("/api/admin/settings/entity-push-token")
async def api_admin_set_entity_push_token(
    req: Request,
    authorization: str | None = Header(None),
):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    push_token = body.get("token") if isinstance(body, dict) else None
    if (
        not isinstance(push_token, str)
        or not push_token.strip()
        or len(push_token.strip()) > 4096
    ):
        raise HTTPException(400, "EntitySports push token must be 1-4096 characters")
    await AUTH_STORE.set_entity_push_token(push_token)
    return {"status": "ok", "configured": True}


@app.get("/api/admin/users")
async def api_admin_users(authorization: str | None = Header(None)):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    users = await AUTH_STORE.list_users()
    return {"status": "ok", "users": [_admin_user_json(user) for user in users]}


@app.post("/api/admin/users", status_code=201)
async def api_admin_create_user(
    req: Request,
    authorization: str | None = Header(None),
):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    username = body.get("username")
    email = body.get("email")
    password = body.get("password")
    role = body.get("role", "user")
    approved = body.get("approved", True)
    disabled = body.get("disabled", False)
    if not isinstance(username, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]{3,32}", username.strip()
    ):
        raise HTTPException(400, "invalid username")
    if (
        not isinstance(email, str)
        or len(email.strip()) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email.strip())
    ):
        raise HTTPException(400, "invalid email")
    if not isinstance(password, str) or len(password) < 10 or len(password) > 1024:
        raise HTTPException(400, "password must be 10-1024 characters")
    if role not in ("admin", "user"):
        raise HTTPException(400, "role must be admin or user")
    if not isinstance(approved, bool) or not isinstance(disabled, bool):
        raise HTTPException(400, "approved and disabled must be boolean")
    try:
        user = await AUTH_STORE.create_managed_user(
            username.strip(),
            email.strip().lower(),
            password,
            role=role,
            approved=approved,
            disabled=disabled,
        )
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return {"status": "ok", "user": _admin_user_json(user)}


@app.patch("/api/admin/users/{user_id}")
async def api_admin_update_user(
    user_id: int,
    req: Request,
    authorization: str | None = Header(None),
):
    session = await _require_admin(authorization)
    assert AUTH_STORE is not None
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    role = body.get("role")
    approved = body.get("approved")
    disabled = body.get("disabled")
    if role not in ("admin", "user"):
        raise HTTPException(400, "role must be admin or user")
    if not isinstance(approved, bool) or not isinstance(disabled, bool):
        raise HTTPException(400, "approved and disabled must be boolean")
    if (
        user_id == session["user_id"]
        and (role != "admin" or approved is not True or disabled is not False)
    ):
        raise HTTPException(400, "you cannot remove your own admin access")
    try:
        user = await AUTH_STORE.update_user(
            user_id,
            role=role,
            approved=approved,
            disabled=disabled,
        )
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not approved or disabled:
        session_ids = await AUTH_STORE.session_ids_for_user(user_id)
        await AUTH_STORE.revoke_user_sessions(user_id)
        await _close_auth_session_sockets(session_ids)
    return {"status": "ok", "user": _admin_user_json(user)}


@app.post("/api/admin/users/{user_id}/password")
async def api_admin_reset_password(
    user_id: int,
    req: Request,
    authorization: str | None = Header(None),
):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str) or len(password) < 10 or len(password) > 1024:
        raise HTTPException(400, "password must be 10-1024 characters")
    if not await AUTH_STORE.reset_user_password(user_id, password):
        raise HTTPException(404, "user not found")
    session_ids = await AUTH_STORE.session_ids_for_user(user_id)
    await AUTH_STORE.revoke_user_sessions(user_id)
    await _close_auth_session_sockets(session_ids)
    return {"status": "ok"}


@app.post("/api/admin/users/{user_id}/revoke-sessions")
async def api_admin_revoke_sessions(
    user_id: int,
    authorization: str | None = Header(None),
):
    session = await _require_admin(authorization)
    assert AUTH_STORE is not None
    if user_id == session["user_id"]:
        raise HTTPException(400, "you cannot revoke your own current session")
    session_ids = await AUTH_STORE.session_ids_for_user(user_id)
    revoked = await AUTH_STORE.revoke_user_sessions(user_id)
    await _close_auth_session_sockets(session_ids)
    return {"status": "ok", "revoked": revoked}


@app.post("/api/admin/users/{user_id}/device/reset")
async def api_admin_reset_user_device(
    user_id: int,
    authorization: str | None = Header(None),
):
    await _require_admin(authorization)
    assert AUTH_STORE is not None
    session_ids = await AUTH_STORE.reset_user_device(user_id)
    if session_ids is None:
        raise HTTPException(404, "user not found")
    await _close_auth_session_sockets(session_ids)
    return {"status": "ok", "device_mac": None, "revoked": len(session_ids)}


@app.delete("/api/admin/users/{user_id}")
async def api_admin_delete_user(
    user_id: int,
    authorization: str | None = Header(None),
):
    session = await _require_admin(authorization)
    assert AUTH_STORE is not None
    session_ids = await AUTH_STORE.session_ids_for_user(user_id)
    try:
        deleted = await AUTH_STORE.delete_user(user_id, session["user_id"])
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not deleted:
        raise HTTPException(404, "user not found")
    await _close_auth_session_sockets(session_ids)
    return {"status": "ok"}


@app.post("/api/service/validate")
async def api_validate_service_key(
    req: Request,
    authorization: str | None = Header(None),
):
    await _auth_header(authorization)
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    category = body.get("category")
    service_key = body.get("service_key")
    if not isinstance(category, str) or category not in SERVICE_KEY_CATEGORIES:
        raise HTTPException(400, "invalid service category")
    if not isinstance(service_key, str) or not service_key.strip():
        raise HTTPException(400, "service_key required")
    if not check_service_key(category, service_key.strip()):
        raise HTTPException(403, "invalid service key")
    return {"status": "ok", "valid": True}


# ═══════════════════════════════════════════════════════════
#  WS /relay  — accept-then-close + match_key validation
# ═══════════════════════════════════════════════════════════
@app.websocket("/relay")
async def relay_ws(ws: WebSocket):
    token = ws.query_params.get("token", "")
    ticket = ws.query_params.get("ticket", "")
    role = ws.query_params.get("role", "panel").lower()

    await ws.accept()                                    # accept first

    auth_session_id = None
    if ticket:
        if role != "panel" or AUTH_STORE is None:
            await ws.close(code=4401, reason="invalid WebSocket ticket")
            return
        try:
            auth_session = await AUTH_STORE.consume_ticket(ticket)
        except Exception as e:
            log.error("WebSocket ticket validation failed: %s", _scrub(e))
            await ws.close(code=1011, reason="authentication unavailable")
            return
        if auth_session is None:
            await ws.close(code=4401, reason="invalid or expired WebSocket ticket")
            return
        auth_session_id = auth_session["session_id"]
        token = f"app:{auth_session_id}"
        _AUTH_WS_SESSIONS.setdefault(auth_session_id, set()).add(ws)
    elif not check_user_key(token):
        await ws.close(code=4401, reason="invalid user key")
        return

    sess = _session(token)

    # ── CLICKER ─────────────────────────────────────────
    if role == "clicker":
        sess.clickers[ws] = ""
        log.info("clicker connected: user=%s...", token[:10])

        try:
            while True:
                raw = await ws.receive_text()
                if raw == "ping":
                    await ws.send_text("pong")
                    continue
                try:
                    m = json.loads(raw)
                except Exception:
                    continue
                t = m.get("type")
                if t == "watch":
                    new_key = (m.get("key") or "").strip()
                    if new_key and not _valid_match_key(new_key):
                        log.warning("clicker watch: invalid key %r", new_key)
                        continue
                    sess.clickers[ws] = new_key
                    log.info("clicker watch: user=%s... key=%s",
                             token[:10], new_key or "(none)")
                    if new_key:
                        obj = _lr_get(LATEST_OBJ, new_key)
                        if obj:
                            try:
                                await ws.send_text(_dumps(_fresh(obj)))
                            except Exception:
                                pass
                elif t == "ping":
                    await ws.send_text("pong")
        except WebSocketDisconnect:
            pass
        except Exception as e:
            log.warning("clicker err: %s", _scrub(e))
        finally:
            sess.clickers.pop(ws, None)
            if auth_session_id:
                _AUTH_WS_SESSIONS.get(auth_session_id, set()).discard(ws)
            _maybe_cleanup_session(token)
            log.info("clicker disconnected: user=%s...", token[:10])
        return

    # ── PANEL ───────────────────────────────────────────
    sess.panels[ws] = ""
    log.info("panel connected: user=%s... (%d panels)", token[:10], len(sess.panels))
    try:
        while True:
            raw = await ws.receive_text()
            if raw == "ping":
                await ws.send_text("pong")
                continue
            if raw.startswith("watch:"):
                new_key = raw[6:].strip()
                if new_key and not _valid_match_key(new_key):
                    log.warning("panel watch: invalid key %r", new_key)
                    continue
                sess.panels[ws] = new_key
                log.info("watch: user=%s... key=%s", token[:10], new_key or "(none)")

                for clicker in list(sess.clickers):
                    sess.clickers[clicker] = new_key
                    try:
                        await clicker.send_text(
                            _dumps({"type": "watch", "key": new_key})
                        )
                    except Exception:
                        sess.clickers.pop(clicker, None)

                if new_key:
                    obj = _lr_get(LATEST_OBJ, new_key)
                    if obj:
                        await ws.send_text(_dumps(_fresh(obj)))
                    else:
                        _schedule(_send_baseline, ws, sess, new_key)
                continue
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        sess.panels.pop(ws, None)
        if auth_session_id:
            sockets = _AUTH_WS_SESSIONS.get(auth_session_id)
            if sockets:
                sockets.discard(ws)
                if not sockets:
                    _AUTH_WS_SESSIONS.pop(auth_session_id, None)
        _maybe_cleanup_session(token)
        log.info("panel disconnected: user=%s... (%d panels left)",
                 token[:10], len(sess.panels))


async def _send_baseline(ws: WebSocket, sess: UserSession, mid: str):
    if not REST_TOKEN:
        return
    if not _valid_match_key(mid):
        return
    if sess.panels.get(ws) != mid:
        return                                       # panel already moved on

    obj = _lr_get(LATEST_OBJ, mid)
    if obj is None:
        try:
            r = await client.get(f"{REST_BASE}/matches/{mid}/info",
                                 params={"token": REST_TOKEN})
            if not r.is_success:
                return
            resp = r.json().get("response") or {}
            mi = resp.get("match_info") if isinstance(resp.get("match_info"), dict) else resp
            if not isinstance(mi, dict) or not mi.get("match_id"):
                return
            obj = slim_match({"response": {"match_id": mid, "match_info": mi}}, time.time())
            obj["id"] = str(mid)
            _lr_put(LATEST_OBJ, mid, obj)
        except Exception as e:
            log.warning("baseline fetch failed %s: %s", mid, _scrub(e))
            return

    if sess.panels.get(ws) != mid:
        return
    try:
        await ws.send_text(_dumps(_fresh(obj)))
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════
#  REST API
# ═══════════════════════════════════════════════════════════
@app.get("/api/matches")
async def api_matches(authorization: str | None = Header(None)):
    await _auth_header(authorization)
    merged: dict[str, dict] = {}

    for row in _rest["rows"]:
        merged[row["key"]] = dict(row)

    for k, row in FIX.items():
        is_stub = str(row.get("title", "")).startswith("Match ") and not row.get("format")
        if is_stub and k in merged:
            continue
        if k in merged:
            base = merged[k]
            for kk, vv in row.items():
                if vv not in (None, "", {}):
                    base[kk] = vv
        else:
            merged[k] = dict(row)

    order = {"started": 0, "not_started": 1, "completed": 2, "cancelled": 3}
    matches = sorted(merged.values(), key=lambda r: order.get(r.get("status"), 9))
    return {"status": "ok", "data": {"matches": matches}}


@app.get("/api/match/{match_key}")
async def api_match(match_key: str, authorization: str | None = Header(None)):
    await _auth_header(authorization)
    if not _valid_match_key(match_key):
        raise HTTPException(400, "invalid match key")

    # 1. fresh cache
    obj = _lr_get(LATEST_OBJ, match_key)
    if obj:
        age_ms = time.time() * 1000 - obj.get("_server_ts", 0)
        if age_ms < CACHE_FRESH_MS:
            return {"status": "ok", "data": _fresh(obj)}

    # 2. REST
    if REST_TOKEN:
        try:
            r = await client.get(f"{REST_BASE}/matches/{match_key}/info",
                                 params={"token": REST_TOKEN})
            if r.is_success:
                try:
                    resp = r.json().get("response") or {}
                except Exception:
                    resp = {}
                if not (isinstance(resp, dict) and resp.get("error")):
                    mi = resp.get("match_info") if isinstance(resp.get("match_info"), dict) else resp
                    if isinstance(mi, dict) and mi.get("match_id"):
                        obj = slim_match(
                            {"response": {"match_id": match_key, "match_info": mi}},
                            time.time(),
                        )
                        obj["id"] = str(match_key)
                        _lr_put(LATEST_OBJ, match_key, obj)
                        return {"status": "ok", "data": _fresh(obj)}
        except Exception as e:
            log.warning("baseline %s err: %s", match_key, _scrub(e))

    # 3. stale cache fallback
    if obj:
        return {"status": "ok", "data": _fresh(obj), "stale": True}

    # 4. FIX fallback
    fix = _lr_get(FIX, match_key)
    if fix:
        return {
            "status": "ok",
            "data": {
                "t": "match", "id": str(match_key),
                "_server_ts": time.time() * 1000,
                "status": fix.get("status", "started"),
                "fmt": fix.get("format", ""),
                "title": fix.get("title", ""),
                "a": {"name": fix.get("teams", {}).get("a", {}).get("name", "")},
                "b": {"name": fix.get("teams", {}).get("b", {}).get("name", "")},
                "score": None, "comm": [],
            },
        }

    return JSONResponse(
        {"status": "error", "message": "match info not available"},
        status_code=404,
    )


@app.post("/api/click")
async def api_click(req: Request, authorization: str | None = Header(None)):
    user_key = await _auth_header(authorization)
    try:
        body = await req.json()
    except Exception:
        body = {}

    sess = _sessions.get(user_key)
    delivered = False
    clicker = next(reversed(sess.clickers), None) if sess and sess.clickers else None
    if clicker is not None:
        try:
            await clicker.send_text(_dumps({"type": "manual_click", "payload": body}))
            delivered = True
        except Exception:
            pass
    return {"status": "ok", "delivered": delivered}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "push_connected": UP["connected"],
        "push_msgs": UP["msgs"],
        "push_last_age_s": round(time.time() - UP["last"], 1) if UP["last"] else None,
        "matches_cached": len(LATEST_OBJ),
        "fixtures_cached": len(FIX),
        "rest_token_set": bool(REST_TOKEN),
        "rest_cache_age_s": round(time.time() - _rest["ts"], 1) if _rest["ts"] else None,
        "rest_rows": len(_rest["rows"]),
        "sessions": len(_sessions),
        "users_online": len([s for s in _sessions.values() if s.panels or s.clickers]),
        "panels_total": sum(len(s.panels) for s in _sessions.values()),
        "clickers_total": sum(len(s.clickers) for s in _sessions.values()),
        "dispatch_backlog": len(_dispatch_tasks),
        "users_loaded": len(USERS),
        "hashed_users": len(_HASH_INDEX),
    }


# ═══════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "relay_server:app",
        host=HOST,
        port=PORT,
        workers=1,
        access_log=False,
        log_level="warning",
        ws_per_message_deflate=False,
    )