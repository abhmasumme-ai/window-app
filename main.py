"""Desktop API for relay-backed auth/REST, direct EntitySports push, and clicker control."""
import asyncio
import json
import logging
import math
import os
import re
import secrets
import threading
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from playwright.sync_api import Error as PlaywrightError, sync_playwright
from entity_stream import normalize_upstream

from clicker_manager import (
    CDP_URL,
    start as cm_start,
    stop as cm_stop,
    reset as cm_reset,
    stop_all as cm_stop_all,
    status as cm_status,
)

log = logging.getLogger("proxy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = Path(__file__).resolve().parent

# ── config.json: APPDATA first, project config as fallback ──
_APPDATA = Path(os.environ.get("APPDATA") or Path.home())
_APPDATA_CFG = _APPDATA / "DarkMullingSystem" / "config.json"
_LEGACY_APPDATA_CFG = _APPDATA / "CricketPanel" / "config.json"
_PROJECT_CFG = BASE_DIR / "config.json"


def _read_cfg():
    for path in (_APPDATA_CFG, _LEGACY_APPDATA_CFG, _PROJECT_CFG):
        try:
            return json.loads(path.read_text())
        except Exception:
            continue
    return {}


CFG = _read_cfg()

# ── URL parsing ────────────────────────────────────────────
# relay_url examples:
#   wss://relay.example.com/relay   ← recommended (WS path is /relay)
#   ws://127.0.0.1:8443/relay
_RAW_URL = (CFG.get("relay_url") or "").strip().rstrip("/")
if _RAW_URL in (
    "wss://relay.yourdomain.com/relay",
    "ws://relay.yourdomain.com/relay",
):
    _RAW_URL = ""
RELAY_WS = _RAW_URL

# REST base = same host, but WS-only suffix (/relay or /ws) stripped
_rest_base = _RAW_URL
for _suffix in ("/relay", "/ws"):
    if _rest_base.endswith(_suffix):
        _rest_base = _rest_base[: -len(_suffix)]
        break
RELAY_HTTP = (
    _rest_base
    .replace("wss://", "https://")
    .replace("ws://", "http://")
    .rstrip("/")
)
ENTITY_PUSH_URL = os.environ.get(
    "ES_PUSH_URL", "ws://webhook.entitysport.com:8087/connect"
).strip()

if RELAY_WS and not RELAY_WS.endswith("/relay"):
    log.warning(
        "relay_url %r does not end with /relay — WebSocket connect may fail. "
        "Recommended: wss://<host>/relay",
        RELAY_WS,
    )

_RAW_USER_KEY = (CFG.get("user_key") or "").strip()
USER_KEY = "" if _RAW_USER_KEY in (
    "usr_xxxxxxxxxxxxxxxxxxxx",
    "usr_xxxxxxxxxx",
) else _RAW_USER_KEY
LOCAL_PORT = int(CFG.get("local_port", 5000))
AUTH_SESSION_TOKEN: str | None = None
AUTH_USER: dict | None = None
LOCAL_WS_TOKEN: str | None = None
ES_TOKEN: str | None = None

RECONNECT_MAX_S = 30
LOCAL_WS_QUEUE_SIZE = 512
_LOCAL_WS_CLIENTS: dict[WebSocket, dict] = {}
_UPSTREAM_SOCKET = None
_UPSTREAM_TASK = None
_ENTITY_TOKEN_READY = asyncio.Event()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _UPSTREAM_TASK
    log.info("local=%s relay_ws=%s relay_http=%s key_set=%s",
             LOCAL_PORT, RELAY_WS or "(none)", RELAY_HTTP or "(none)", bool(USER_KEY))
    _UPSTREAM_TASK = asyncio.create_task(_entity_push_loop())
    yield
    if _UPSTREAM_TASK:
        _UPSTREAM_TASK.cancel()
        try:
            await _UPSTREAM_TASK
        except asyncio.CancelledError:
            pass
    cm_stop_all()
    stop_all_browser_hosts()
    await _http.aclose()


app = FastAPI(lifespan=lifespan)
_http = httpx.AsyncClient(timeout=15)

CLICKER_METRICS = {
    kind: {
        "clicks": 0,
        "last_run": None,
        "last_duration_ms": None,
        "server_latency_ms": None,
        "match_key": "",
    }
    for kind in ("delivery", "wicket", "batsman")
}
CLICKER_RING_KEYS = {
    "delivery": {"0.5 over", "0.5 under", "2 run over", "4 run over"},
    "batsman": {"batsman under"},
    "wicket": {"wicket in fall"},
}
CLICKER_RING_COUNTS = {
    key: 0 for ring_keys in CLICKER_RING_KEYS.values() for key in ring_keys
}
CLICKER_RING_MATCH_KEY = ""
CLICKER_LAST = None
CLICKER_LAST_SERVER_LATENCY = None
BROWSER_TARGET_ID = None
BROWSER_TARGET_URL = ""
_BROWSER_HOST_STOP = threading.Event()
_BROWSER_HOST_READY = threading.Event()
_BROWSER_HOST_LOCK = threading.Lock()
_BROWSER_HOST_THREAD: threading.Thread | None = None
_BROWSER_HOST_ERROR: PlaywrightError | OSError | None = None
_BROWSER_STORAGE_STATE: dict | None = None
_CLICKER_BROWSER_PORT_OFFSETS = {"delivery": 1, "wicket": 2, "batsman": 3}
_CLICKER_BROWSER_HOSTS = {}
_CLICKER_BROWSER_HOSTS_LOCK = threading.RLock()
_PRIMARY_CLICKER_KIND: str | None = None
CLICKER_PROXY_SETTINGS: dict | None = None
GUARD_MAX_BETS_PER_MATCH = 0
GUARD_BADGE_STATE = "offline"
GUARD_OBSERVED_BY_MATCH: OrderedDict[str, int] = OrderedDict()
GUARD_LOCK = threading.Lock()
CLICKER_MATCH_KEYS = {
    kind: "" for kind in ("delivery", "wicket", "batsman", "custom")
}


class _ClickerBrowserHost:
    def __init__(self, kind: str, cdp_port: int) -> None:
        self.kind = kind
        self.cdp_port = cdp_port
        self.initial_url = ""
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.error: PlaywrightError | OSError | None = None
        self.storage_state: dict | None = None

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}"


def _playwright_browser_host(
    initial_url: str,
    cdp_port: int,
    proxy_settings: dict | None,
    storage_state: dict | None,
    host: _ClickerBrowserHost | None = None,
) -> None:
    global _BROWSER_HOST_ERROR, _BROWSER_STORAGE_STATE
    stop_event = host.stop_event if host else _BROWSER_HOST_STOP
    ready_event = host.ready_event if host else _BROWSER_HOST_READY
    try:
        with sync_playwright() as p:
            launch_options = {
                "headless": False,
                "args": [
                    f"--remote-debugging-port={cdp_port}",
                    "--disable-popup-blocking",
                    "--window-size=1093,795",
                ],
            }
            if proxy_settings:
                launch_options["proxy"] = proxy_settings
            browser = p.chromium.launch(**launch_options)
            context_options = {"viewport": None}
            if storage_state:
                context_options["storage_state"] = storage_state
            context = browser.contexts[0] if browser.contexts else browser.new_context(
                **context_options
            )
            page = context.new_page()
            page.goto(initial_url, wait_until="domcontentloaded")
            ready_event.set()
            while browser.is_connected() and not stop_event.wait(0.2):
                pass
            if browser.is_connected():
                try:
                    state = context.storage_state()
                    if host:
                        host.storage_state = state
                    else:
                        _BROWSER_STORAGE_STATE = state
                except PlaywrightError as error:
                    log.warning("could not save browser session before shutdown: %s", error)
                browser.close()
    except (PlaywrightError, OSError) as error:
        if host:
            host.error = error
        else:
            _BROWSER_HOST_ERROR = error
    finally:
        ready_event.set()


def _start_playwright_browser(initial_url: str) -> None:
    global _BROWSER_HOST_ERROR, _BROWSER_HOST_THREAD, BROWSER_TARGET_URL
    with _BROWSER_HOST_LOCK:
        if _BROWSER_HOST_THREAD and _BROWSER_HOST_THREAD.is_alive():
            return
        _BROWSER_HOST_STOP.clear()
        _BROWSER_HOST_READY.clear()
        _BROWSER_HOST_ERROR = None
        BROWSER_TARGET_URL = initial_url
        cdp_port = urlsplit(CDP_URL).port or 9222
        proxy_settings = dict(CLICKER_PROXY_SETTINGS) if CLICKER_PROXY_SETTINGS else None
        storage_state = _BROWSER_STORAGE_STATE
        _BROWSER_HOST_THREAD = threading.Thread(
            target=_playwright_browser_host,
            args=(initial_url, cdp_port, proxy_settings, storage_state),
            daemon=True,
            name="playwright-browser-host",
        )
        _BROWSER_HOST_THREAD.start()


async def _ensure_playwright_browser(initial_url: str) -> None:
    _start_playwright_browser(initial_url)
    if not await asyncio.to_thread(_BROWSER_HOST_READY.wait, 35):
        raise HTTPException(503, "Playwright browser startup timed out")
    if _BROWSER_HOST_ERROR:
        log.warning("Playwright browser failed to start: %s", _BROWSER_HOST_ERROR)
        raise HTTPException(503, "Playwright browser failed to start") from _BROWSER_HOST_ERROR


async def _ensure_clicker_browser_host(
    kind: str,
    initial_url: str,
) -> _ClickerBrowserHost:
    base_port = urlsplit(CDP_URL).port or 9222
    cdp_port = base_port + _CLICKER_BROWSER_PORT_OFFSETS[kind]
    if cdp_port > 65535:
        raise HTTPException(503, "No available CDP port for the selected clicker")

    with _CLICKER_BROWSER_HOSTS_LOCK:
        host = _CLICKER_BROWSER_HOSTS.get(kind)
        if host is None:
            host = _ClickerBrowserHost(kind, cdp_port)
            _CLICKER_BROWSER_HOSTS[kind] = host

        if host.thread and host.thread.is_alive() and host.initial_url != initial_url:
            host.stop_event.set()
            host.thread.join(timeout=5)
            if host.thread.is_alive():
                raise HTTPException(503, "Clicker browser did not stop for the website change")

        if not host.thread or not host.thread.is_alive():
            host.initial_url = initial_url
            host.stop_event.clear()
            host.ready_event.clear()
            host.error = None
            proxy_settings = dict(CLICKER_PROXY_SETTINGS) if CLICKER_PROXY_SETTINGS else None
            host.thread = threading.Thread(
                target=_playwright_browser_host,
                args=(initial_url, cdp_port, proxy_settings, host.storage_state, host),
                daemon=True,
                name=f"playwright-{kind}-browser-host",
            )
            host.thread.start()

    if not await asyncio.to_thread(host.ready_event.wait, 35):
        raise HTTPException(503, "Clicker browser startup timed out")
    if host.error:
        log.warning("%s browser failed to start: %s", kind, host.error)
        raise HTTPException(503, f"{kind.title()} browser failed to start") from host.error
    return host


async def _prepare_clicker_browser(kind: str, initial_url: str) -> str:
    global _PRIMARY_CLICKER_KIND
    if kind not in _CLICKER_BROWSER_PORT_OFFSETS:
        await _ensure_playwright_browser(initial_url)
        return CDP_URL

    with _CLICKER_BROWSER_HOSTS_LOCK:
        if _PRIMARY_CLICKER_KIND is None:
            _PRIMARY_CLICKER_KIND = kind
        is_primary = kind == _PRIMARY_CLICKER_KIND

    if is_primary:
        await _ensure_playwright_browser(initial_url)
        return CDP_URL

    host = await _ensure_clicker_browser_host(kind, initial_url)
    return host.cdp_url


def _stop_clicker_browser_hosts(
    *, clear: bool = False, raise_on_timeout: bool = False
) -> None:
    with _CLICKER_BROWSER_HOSTS_LOCK:
        hosts = list(_CLICKER_BROWSER_HOSTS.values())
        for host in hosts:
            host.stop_event.set()
        for host in hosts:
            if host.thread and host.thread.is_alive():
                host.thread.join(timeout=5)

        still_running = [host.kind for host in hosts if host.thread and host.thread.is_alive()]
        if still_running and raise_on_timeout:
            raise HTTPException(
                503,
                f"Clicker browser shutdown timed out: {', '.join(still_running)}",
            )
        if clear and not still_running:
            _CLICKER_BROWSER_HOSTS.clear()


def stop_all_browser_hosts() -> None:
    stop_browser_host()
    _stop_clicker_browser_hosts()


def stop_browser_host() -> None:
    global BROWSER_TARGET_ID
    _BROWSER_HOST_STOP.set()
    if _BROWSER_HOST_THREAD and _BROWSER_HOST_THREAD.is_alive():
        _BROWSER_HOST_THREAD.join(timeout=5)
    BROWSER_TARGET_ID = None


async def _restart_clicker_browser_hosts_for_proxy_change() -> None:
    with _CLICKER_BROWSER_HOSTS_LOCK:
        hosts = list(_CLICKER_BROWSER_HOSTS.values())
    for host in hosts:
        if host.thread and host.thread.is_alive():
            host.stop_event.set()
            host.thread.join(timeout=5)
            if host.thread.is_alive():
                raise HTTPException(
                    503,
                    f"{host.kind.title()} browser did not shut down before the proxy change",
                )
            await _ensure_clicker_browser_host(host.kind, host.initial_url)


async def _restart_browser_host_for_proxy_change() -> None:
    global BROWSER_TARGET_ID
    initial_url = BROWSER_TARGET_URL
    if not initial_url:
        raise HTTPException(503, "Cannot restart the browser without its last website URL")

    previous_thread = _BROWSER_HOST_THREAD
    stop_browser_host()
    if previous_thread and previous_thread.is_alive():
        raise HTTPException(503, "Browser did not shut down before the proxy change")
    await _ensure_playwright_browser(initial_url)
    cdp_base = CDP_URL.rstrip("/")
    try:
        response = await _http.get(f"{cdp_base}/json/list", timeout=3)
        response.raise_for_status()
        targets = response.json()
    except (httpx.HTTPError, ValueError) as error:
        log.warning("browser target listing failed after proxy restart: %s", error)
        raise HTTPException(503, "Browser did not become available after proxy change") from error

    target = next(
        (
            item for item in targets
            if isinstance(item, dict)
            and item.get("type") == "page"
            and item.get("url") not in (None, "", "about:blank")
            and item.get("id")
        ),
        None,
    ) if isinstance(targets, list) else None
    if target is None:
        raise HTTPException(502, "Browser did not open the saved website after proxy change")
    BROWSER_TARGET_ID = str(target["id"])


def _parse_proxy_settings(value: str) -> dict:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as e:
        raise HTTPException(400, "Invalid proxy URL or port.") from e
    if parsed.scheme not in ("http", "https", "socks5") or not parsed.hostname or not port:
        raise HTTPException(400, "Use a proxy URL like http://user:pass@host:port.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise HTTPException(400, "Proxy URL must not include a path, query, or fragment.")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    settings = {"server": f"{parsed.scheme}://{host}:{port}"}
    if parsed.username is not None:
        settings["username"] = unquote(parsed.username)
    if parsed.password is not None:
        settings["password"] = unquote(parsed.password)
    return settings


# ═══════════════════════════════════════════════════════════
#  REST proxies (relay)
# ═══════════════════════════════════════════════════════════
def _hdr():
    token = AUTH_SESSION_TOKEN or USER_KEY
    return {"Authorization": f"Bearer {token}"} if token else {}


def _device_mac_address() -> str:
    node = uuid.getnode()
    if node == 0 or node & (1 << 40):
        raise HTTPException(503, "a valid device MAC address could not be detected")
    return ":".join(f"{(node >> shift) & 0xFF:02X}" for shift in range(40, -1, -8))


@app.post("/api/auth/login")
async def api_auth_login(req: Request):
    global AUTH_SESSION_TOKEN, AUTH_USER, LOCAL_WS_TOKEN, ES_TOKEN, _UPSTREAM_SOCKET
    if not RELAY_HTTP:
        raise HTTPException(503, "relay authentication is not configured")
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    identifier = body.get("identifier")
    password = body.get("password")
    if not isinstance(identifier, str) or not identifier.strip():
        raise HTTPException(400, "username/email is required")
    if not isinstance(password, str) or not password or len(password) > 1024:
        raise HTTPException(400, "password is required")

    try:
        response = await _http.post(
            f"{RELAY_HTTP}/api/auth/desktop-login",
            json={
                "identifier": identifier.strip(),
                "password": password,
                "device_mac": _device_mac_address(),
            },
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, "relay login service unavailable") from e
    if response.status_code != 200:
        try:
            detail = response.json().get("detail", "login failed")
        except ValueError:
            detail = "login failed"
        raise HTTPException(response.status_code, detail)
    try:
        result = response.json()
    except ValueError as e:
        raise HTTPException(502, "invalid login response from relay") from e
    if not isinstance(result, dict):
        raise HTTPException(502, "invalid login response from relay")
    token = result.get("access_token")
    user = result.get("user")
    if not isinstance(token, str) or not token or not isinstance(user, dict):
        raise HTTPException(502, "invalid login response from relay")

    try:
        token_response = await _http.get(
            f"{RELAY_HTTP}/api/auth/entity-push-token",
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, "relay EntitySports token service unavailable") from e
    if token_response.status_code != 200:
        try:
            error_body = token_response.json()
            detail = (
                error_body.get("detail", "EntitySports token unavailable")
                if isinstance(error_body, dict)
                else "EntitySports token unavailable"
            )
        except ValueError:
            detail = "EntitySports token unavailable"
        raise HTTPException(token_response.status_code, detail)
    try:
        token_body = token_response.json()
    except ValueError as e:
        raise HTTPException(502, "invalid EntitySports token response from relay") from e
    es_token = token_body.get("es_token") if isinstance(token_body, dict) else None
    if not isinstance(es_token, str) or not es_token.strip():
        raise HTTPException(503, "EntitySports push token is not configured on the relay")

    previous_socket = _UPSTREAM_SOCKET
    AUTH_SESSION_TOKEN = token
    AUTH_USER = user
    LOCAL_WS_TOKEN = secrets.token_urlsafe(32)
    ES_TOKEN = es_token.strip()
    _ENTITY_TOKEN_READY.set()
    if previous_socket is not None:
        await previous_socket.close()
    return {"status": "ok", "user": user, "local_token": LOCAL_WS_TOKEN}


@app.get("/api/auth/status")
async def api_auth_status():
    if not AUTH_SESSION_TOKEN or not LOCAL_WS_TOKEN:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": AUTH_USER,
        "local_token": LOCAL_WS_TOKEN,
    }


def _require_local_auth(req: Request) -> None:
    if not AUTH_SESSION_TOKEN or not LOCAL_WS_TOKEN:
        raise HTTPException(401, "login required")
    authorization = req.headers.get("authorization", "").strip()
    if authorization != f"Bearer {LOCAL_WS_TOKEN}":
        raise HTTPException(401, "invalid or expired local session")


@app.post("/api/auth/logout")
async def api_auth_logout():
    global AUTH_SESSION_TOKEN, AUTH_USER, LOCAL_WS_TOKEN, ES_TOKEN, _UPSTREAM_SOCKET
    token = AUTH_SESSION_TOKEN
    AUTH_SESSION_TOKEN = None
    AUTH_USER = None
    LOCAL_WS_TOKEN = None
    ES_TOKEN = None
    _ENTITY_TOKEN_READY.clear()
    for ws in list(_LOCAL_WS_CLIENTS):
        try:
            await ws.close(code=4401, reason="session logged out")
        except Exception:
            pass
    _LOCAL_WS_CLIENTS.clear()
    cm_stop_all()
    upstream = _UPSTREAM_SOCKET
    _UPSTREAM_SOCKET = None
    if upstream is not None:
        try:
            await upstream.close()
        except Exception:
            pass
    if token and RELAY_HTTP:
        try:
            response = await _http.post(
                f"{RELAY_HTTP}/api/auth/logout",
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code not in (200, 401):
                raise HTTPException(502, "relay could not revoke the session")
        except httpx.HTTPError as e:
            raise HTTPException(502, "relay logout service unavailable") from e
    return {"status": "ok"}


@app.get("/api/matches")
async def api_matches(req: Request):
    _require_local_auth(req)
    if not AUTH_SESSION_TOKEN:
        raise HTTPException(401, "login required")
    if not RELAY_HTTP:
        raise HTTPException(503, "relay is not configured")
    try:
        r = await _http.get(f"{RELAY_HTTP}/api/matches", headers=_hdr())
        return JSONResponse(r.json(), status_code=r.status_code)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=200)


@app.get("/api/match/{key}")
async def api_match(key: str, req: Request):
    _require_local_auth(req)
    if not AUTH_SESSION_TOKEN:
        raise HTTPException(401, "login required")
    if not RELAY_HTTP:
        raise HTTPException(503, "relay is not configured")
    try:
        r = await _http.get(f"{RELAY_HTTP}/api/match/{key}", headers=_hdr())
        return JSONResponse(r.json(), status_code=r.status_code)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=503)


@app.post("/api/click")
async def api_click(req: Request):
    _require_local_auth(req)
    if not AUTH_SESSION_TOKEN:
        raise HTTPException(401, "login required")
    try:
        body = await req.json()
    except Exception:
        body = {}
    if not RELAY_HTTP:
        return JSONResponse({"status": "error", "message": "not configured"}, status_code=503)
    try:
        r = await _http.post(f"{RELAY_HTTP}/api/click", headers=_hdr(), json=body)
        return JSONResponse(r.json(), status_code=r.status_code)
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=502)


@app.get("/api/relay/status")
async def api_relay_status(req: Request):
    _require_local_auth(req)
    if not RELAY_HTTP:
        return {"status": "disconnected", "connected": False}
    try:
        r = await _http.get(f"{RELAY_HTTP}/health")
        r.raise_for_status()
        relay_status = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.debug("relay status check failed: %s", e)
        return JSONResponse(
            {"status": "error", "connected": False, "message": str(e)},
            status_code=502,
        )
    if not isinstance(relay_status, dict):
        return JSONResponse(
            {"status": "error", "connected": False, "message": "invalid relay health response"},
            status_code=502,
        )
    return {
        "status": "ok",
        "connected": relay_status.get("push_connected") is True,
    }


def _stop_clickers_for_proxy_change() -> int:
    running = sum(
        1 for state in cm_status().values()
        if state.get("running")
    )
    cm_stop_all()
    with GUARD_LOCK:
        for kind in CLICKER_MATCH_KEYS:
            CLICKER_MATCH_KEYS[kind] = ""
    return running


@app.post("/api/proxy/apply")
async def api_proxy_apply(req: Request):
    _require_local_auth(req)
    global CLICKER_PROXY_SETTINGS, GUARD_BADGE_STATE
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict) or not isinstance(body.get("proxy"), str):
        raise HTTPException(400, "proxy URL required")

    settings = _parse_proxy_settings(body["proxy"])
    stopped = 0
    if settings != CLICKER_PROXY_SETTINGS:
        primary_browser_was_running = bool(
            _BROWSER_HOST_THREAD and _BROWSER_HOST_THREAD.is_alive()
        )
        with _CLICKER_BROWSER_HOSTS_LOCK:
            clicker_hosts = list(_CLICKER_BROWSER_HOSTS.values())
        clicker_browsers_were_running = any(
            host.thread and host.thread.is_alive()
            for host in clicker_hosts
        )
        stopped = _stop_clickers_for_proxy_change()
        CLICKER_PROXY_SETTINGS = settings
        if primary_browser_was_running:
            await _restart_browser_host_for_proxy_change()
        if clicker_browsers_were_running:
            await _restart_clicker_browser_hosts_for_proxy_change()
    with GUARD_LOCK:
        GUARD_BADGE_STATE = "proxy"
    return {
        "status": "ok",
        "enabled": True,
        "stopped_clickers": stopped,
    }


@app.post("/api/proxy/reset")
async def api_proxy_reset(req: Request):
    _require_local_auth(req)
    global CLICKER_PROXY_SETTINGS, GUARD_BADGE_STATE
    stopped = 0
    if CLICKER_PROXY_SETTINGS is not None:
        primary_browser_was_running = bool(
            _BROWSER_HOST_THREAD and _BROWSER_HOST_THREAD.is_alive()
        )
        with _CLICKER_BROWSER_HOSTS_LOCK:
            clicker_hosts = list(_CLICKER_BROWSER_HOSTS.values())
        clicker_browsers_were_running = any(
            host.thread and host.thread.is_alive()
            for host in clicker_hosts
        )
        stopped = _stop_clickers_for_proxy_change()
        CLICKER_PROXY_SETTINGS = None
        if primary_browser_was_running:
            await _restart_browser_host_for_proxy_change()
        if clicker_browsers_were_running:
            await _restart_clicker_browser_hosts_for_proxy_change()
    with GUARD_LOCK:
        GUARD_BADGE_STATE = "limit" if GUARD_MAX_BETS_PER_MATCH > 0 else "offline"
    return {
        "status": "ok",
        "enabled": False,
        "stopped_clickers": stopped,
    }


@app.post("/api/browser/launch")
async def api_browser_launch(req: Request):
    _require_local_auth(req)
    global BROWSER_TARGET_ID, BROWSER_TARGET_URL, _PRIMARY_CLICKER_KIND
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(400, "website URL required")
    url = url.strip()
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise HTTPException(400, "website URL must start with http:// or https://")

    await asyncio.to_thread(cm_stop_all)
    await asyncio.to_thread(
        _stop_clicker_browser_hosts,
        clear=True,
        raise_on_timeout=True,
    )
    with _CLICKER_BROWSER_HOSTS_LOCK:
        _PRIMARY_CLICKER_KIND = None

    cdp_base = CDP_URL.rstrip("/")
    browser_started_for_request = False
    try:
        targets_response = await _http.get(f"{cdp_base}/json/list", timeout=3)
        targets_response.raise_for_status()
        targets = targets_response.json()
    except (httpx.ConnectError, httpx.ConnectTimeout):
        await _ensure_playwright_browser(url)
        browser_started_for_request = True
        try:
            targets_response = await _http.get(f"{cdp_base}/json/list", timeout=3)
            targets_response.raise_for_status()
            targets = targets_response.json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("browser target listing failed after startup: %s", e)
            raise HTTPException(503, "Playwright browser did not become available") from e
    except (httpx.HTTPError, ValueError) as e:
        log.warning("browser target listing failed: %s", e)
        raise HTTPException(503, "Browser is unavailable; start the desktop browser first") from e
    if not isinstance(targets, list):
        raise HTTPException(502, "Browser returned an invalid target list")

    if browser_started_for_request:
        target = next(
            (
                item for item in targets
                if isinstance(item, dict)
                and item.get("type") == "page"
                and item.get("url") not in (None, "", "about:blank")
                and item.get("id")
            ),
            None,
        )
        if target is None:
            raise HTTPException(502, "Playwright browser did not open the requested website")
        BROWSER_TARGET_ID = str(target["id"])
        BROWSER_TARGET_URL = url
        return {"status": "ok", "running": True}

    previous_target_id = BROWSER_TARGET_ID
    if previous_target_id and any(
        isinstance(target, dict)
        and target.get("type") == "page"
        and target.get("id") == previous_target_id
        for target in targets
    ):
        try:
            response = await _http.get(
                f"{cdp_base}/json/close/{quote(previous_target_id, safe='')}",
                timeout=3,
            )
            if response.status_code != 404:
                response.raise_for_status()
        except httpx.HTTPError as e:
            log.warning("could not close previous website page: %s", e)
            raise HTTPException(503, "Could not close the previous website page") from e
    BROWSER_TARGET_ID = None

    endpoint = f"{cdp_base}/json/new?{quote(url, safe='')}"
    try:
        response = await _http.put(endpoint, timeout=3)
        response.raise_for_status()
        target = response.json()
    except httpx.HTTPError as e:
        log.warning("browser launch failed: %s", e)
        raise HTTPException(503, "Browser is unavailable; start the desktop browser first") from e
    except ValueError as e:
        raise HTTPException(502, "Browser returned an invalid launch response") from e

    if not isinstance(target, dict) or target.get("type") != "page" or not target.get("id"):
        raise HTTPException(502, "Browser did not return a valid page")

    target_id = str(target["id"])
    try:
        activation = await _http.get(
            f"{cdp_base}/json/activate/{quote(target_id, safe='')}",
            timeout=3,
        )
        activation.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("could not bring the launched website to the front: %s", e)
        raise HTTPException(
            503, "Website opened but could not be brought to the foreground"
        ) from e

    BROWSER_TARGET_ID = target_id
    BROWSER_TARGET_URL = url
    return {"status": "ok", "running": True}


@app.post("/api/browser/prepare-clicker")
async def api_browser_prepare_clicker(req: Request):
    _require_local_auth(req)
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as error:
        raise HTTPException(400, "invalid JSON body") from error
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in _CLICKER_BROWSER_PORT_OFFSETS:
        raise HTTPException(400, "valid clicker type required")
    url = body.get("site_url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(400, "website URL required")
    url = url.strip()
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise HTTPException(400, "website URL must start with http:// or https://")

    cdp_url = await _prepare_clicker_browser(kind, url)
    is_primary = cdp_url == CDP_URL
    return {
        "status": "ok",
        "browser": "launch" if is_primary else "separate",
        "manual_login_required": not is_primary,
    }


@app.get("/api/browser/status")
async def api_browser_status(req: Request):
    _require_local_auth(req)
    global BROWSER_TARGET_ID
    if not BROWSER_TARGET_ID:
        return {"status": "offline", "running": False}

    try:
        response = await _http.get(f"{CDP_URL.rstrip('/')}/json/list", timeout=2)
        response.raise_for_status()
        targets = response.json()
    except (httpx.HTTPError, ValueError):
        return {"status": "offline", "running": False}

    running = isinstance(targets, list) and any(
        isinstance(target, dict)
        and target.get("type") == "page"
        and target.get("id") == BROWSER_TARGET_ID
        for target in targets
    )
    if not running:
        BROWSER_TARGET_ID = None
    return {
        "status": "online" if running else "offline",
        "running": running,
    }


# ═══════════════════════════════════════════════════════════
#  Clicker control
# ═══════════════════════════════════════════════════════════
@app.post("/api/guard/apply")
async def api_guard_apply(req: Request):
    _require_local_auth(req)
    global GUARD_MAX_BETS_PER_MATCH, GUARD_BADGE_STATE
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    limit = body.get("max_bets_per_match")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise HTTPException(400, "max_bets_per_match must be a non-negative integer")
    with GUARD_LOCK:
        GUARD_MAX_BETS_PER_MATCH = limit
        GUARD_BADGE_STATE = (
            "limit" if limit > 0
            else "proxy" if CLICKER_PROXY_SETTINGS is not None
            else "offline"
        )
    return {"status": "ok", "max_bets_per_match": limit}


@app.post("/api/guard/observe")
async def api_guard_observe(req: Request):
    _require_local_auth(req)
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    kind = body.get("type")
    match_key = body.get("match_key")
    if not isinstance(kind, str) or not isinstance(match_key, str) or not match_key.strip():
        raise HTTPException(400, "valid clicker type and match_key required")
    with GUARD_LOCK:
        used = GUARD_OBSERVED_BY_MATCH.get(match_key, 0)
        limit = GUARD_MAX_BETS_PER_MATCH
        if CLICKER_MATCH_KEYS.get(kind) != match_key:
            return {
                "observed": False,
                "warning": "match_mismatch",
                "used": used,
                "limit": limit,
            }
        used += 1
        GUARD_OBSERVED_BY_MATCH[match_key] = used
        GUARD_OBSERVED_BY_MATCH.move_to_end(match_key)
        if len(GUARD_OBSERVED_BY_MATCH) > 100:
            GUARD_OBSERVED_BY_MATCH.popitem(last=False)
        warning = None
        if limit and used == limit:
            warning = "limit_reached"
        elif limit and used > limit:
            warning = "limit_exceeded"
    return {
        "observed": True,
        "warning": warning,
        "used": used,
        "limit": limit,
    }


@app.post("/api/clicker/start")
async def api_clicker_start(req: Request):
    _require_local_auth(req)
    global CLICKER_LAST_SERVER_LATENCY, CLICKER_RING_COUNTS, CLICKER_RING_MATCH_KEY
    global BROWSER_TARGET_ID, BROWSER_TARGET_URL
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    kind      = str(body.get("type") or "").strip().lower()
    mode      = str(body.get("mode") or "solo").strip().lower()
    match_key = str(body.get("match_key") or "").strip()
    site_url  = (body.get("site_url") or "").strip()
    match_url = (body.get("match_url") or "").strip()
    licensed_kind = kind in ("delivery", "wicket", "batsman")
    service_key_value = body.get("service_key")
    if licensed_kind and not isinstance(service_key_value, str):
        raise HTTPException(400, "service_key required")
    service_key = service_key_value.strip() if isinstance(service_key_value, str) else ""

    if not kind:
        raise HTTPException(400, "type required")
    if not licensed_kind and kind != "custom":
        raise HTTPException(400, "unsupported service category")
    if not match_key:
        raise HTTPException(400, "match_key required — activate a match first")
    if not site_url:
        raise HTTPException(400, "site_url required")
    if not match_url:
        raise HTTPException(400, "match_url required")
    if licensed_kind and not service_key:
        raise HTTPException(400, "service_key required")
    if mode not in ("solo", "hybrid"):
        mode = "solo"
    if licensed_kind:
        if not (RELAY_HTTP and USER_KEY):
            raise HTTPException(503, "service key validation is not configured")

        try:
            validation = await _http.post(
                f"{RELAY_HTTP}/api/service/validate",
                headers=_hdr(),
                json={"category": kind, "service_key": service_key},
            )
        except httpx.HTTPError as e:
            raise HTTPException(502, f"service key validation unavailable: {e}") from e

        if validation.status_code == 401:
            raise HTTPException(503, "relay user authentication failed")
        if validation.status_code == 403:
            raise HTTPException(403, "invalid service key for this category")
        if validation.status_code == 400:
            try:
                detail = validation.json().get("detail", "invalid service key request")
            except ValueError:
                detail = "invalid service key request"
            raise HTTPException(400, detail)
        if not validation.is_success:
            raise HTTPException(
                502,
                f"service key validation failed with HTTP {validation.status_code}",
            )
        try:
            validation_result = validation.json()
        except ValueError as e:
            raise HTTPException(502, "invalid service key validation response") from e
        if not isinstance(validation_result, dict) or validation_result.get("valid") is not True:
            raise HTTPException(502, "invalid service key validation response")

    clicker_cdp_url = await _prepare_clicker_browser(kind, site_url)
    if clicker_cdp_url == CDP_URL:
        try:
            targets_response = await _http.get(
                f"{clicker_cdp_url.rstrip('/')}/json/list", timeout=3
            )
            targets_response.raise_for_status()
            targets = targets_response.json()
        except (httpx.HTTPError, ValueError) as error:
            log.warning("browser target listing failed before clicker start: %s", error)
            raise HTTPException(503, "Launch browser is unavailable") from error
        if not isinstance(targets, list):
            raise HTTPException(502, "Browser returned an invalid target list")

        target = next(
            (
                item for item in targets
                if isinstance(item, dict)
                and item.get("type") == "page"
                and item.get("url") not in (None, "", "about:blank")
                and item.get("id")
            ),
            None,
        )
        if target is None:
            try:
                response = await _http.put(
                    f"{clicker_cdp_url.rstrip('/')}/json/new?{quote(site_url, safe='')}",
                    timeout=3,
                )
                response.raise_for_status()
                target = response.json()
            except (httpx.HTTPError, ValueError) as error:
                log.warning("could not open a page in the Launch browser: %s", error)
                raise HTTPException(503, "Launch browser could not open the website") from error
            if not isinstance(target, dict) or target.get("type") != "page" or not target.get("id"):
                raise HTTPException(502, "Browser did not return a valid page")
        BROWSER_TARGET_ID = str(target["id"])
        BROWSER_TARGET_URL = site_url

    with GUARD_LOCK:
        CLICKER_MATCH_KEYS[kind] = ""
    try:
        info = cm_start(kind, match_key, site_url, match_url, mode,
                        local_port=LOCAL_PORT,
                        user_key=LOCAL_WS_TOKEN or USER_KEY,
                        relay_ws_url="",
                        proxy_settings=CLICKER_PROXY_SETTINGS,
                        cdp_url=clicker_cdp_url,
                        guard_url=f"http://127.0.0.1:{LOCAL_PORT}/api/guard/observe")
        with GUARD_LOCK:
            CLICKER_MATCH_KEYS[kind] = match_key
        if kind in CLICKER_METRICS:
            CLICKER_METRICS[kind] = {
                "clicks": 0,
                "last_run": None,
                "last_duration_ms": None,
                "server_latency_ms": None,
                "match_key": match_key,
            }
            if CLICKER_RING_MATCH_KEY != match_key:
                CLICKER_RING_COUNTS = {
                    key: 0
                    for ring_keys in CLICKER_RING_KEYS.values()
                    for key in ring_keys
                }
                CLICKER_RING_MATCH_KEY = match_key
            if (
                CLICKER_LAST_SERVER_LATENCY
                and CLICKER_LAST_SERVER_LATENCY["match_key"] != match_key
            ):
                CLICKER_LAST_SERVER_LATENCY = None
        return {"status": "ok", **info}
    except Exception as e:
        raise HTTPException(500, f"start failed: {e!r}")


@app.post("/api/clicker/report")
async def api_clicker_report(req: Request):
    _require_local_auth(req)
    global CLICKER_LAST, CLICKER_LAST_SERVER_LATENCY
    try:
        body = await req.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(400, "invalid JSON body") from e
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")

    kind = body.get("type")
    if not isinstance(kind, str) or kind not in CLICKER_METRICS:
        raise HTTPException(400, "unsupported clicker type")
    def read_duration(field: str) -> float | None:
        value = body.get(field)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HTTPException(400, f"{field} must be a non-negative number")
        try:
            value = float(value)
        except OverflowError as e:
            raise HTTPException(400, f"{field} must be a non-negative number") from e
        if not math.isfinite(value) or value < 0:
            raise HTTPException(400, f"{field} must be a non-negative number")
        return value

    duration_ms = read_duration("duration_ms")
    server_latency_ms = read_duration("server_latency_ms")
    if duration_ms is None and server_latency_ms is None:
        raise HTTPException(400, "duration_ms or server_latency_ms required")
    ring_key = body.get("ring_key")
    if ring_key is not None:
        if not isinstance(ring_key, str) or ring_key not in CLICKER_RING_COUNTS:
            raise HTTPException(400, "unsupported ring key")
        if ring_key not in CLICKER_RING_KEYS[kind]:
            raise HTTPException(400, "ring key does not match clicker type")
    match_key = body.get("match_key")
    if not isinstance(match_key, str) or not match_key.strip():
        raise HTTPException(400, "match_key required")

    metrics = CLICKER_METRICS[kind]
    if match_key != metrics["match_key"]:
        return {"status": "ok", "accepted": False}

    if server_latency_ms is not None:
        metrics["server_latency_ms"] = round(server_latency_ms)
        CLICKER_LAST_SERVER_LATENCY = {
            "type": kind,
            "latency_ms": round(server_latency_ms),
            "match_key": match_key,
        }

    if duration_ms is not None:
        metrics["clicks"] += 1
        metrics["last_duration_ms"] = round(duration_ms)
        if ring_key is not None:
            CLICKER_RING_COUNTS[ring_key] += 1
        if kind == "delivery":
            run = body.get("run")
            metrics["last_run"] = str(run)[:16] if run is not None else None
        CLICKER_LAST = {
            "type": kind,
            "duration_ms": round(duration_ms),
            "match_key": match_key,
        }
    return {"status": "ok", "accepted": True}


@app.post("/api/clicker/stop")
async def api_clicker_stop(req: Request):
    _require_local_auth(req)
    try:
        body = await req.json()
    except Exception:
        body = {}
    kind = (body.get("type") or "").strip().lower()
    do_reset = bool(body.get("reset"))

    if not kind:
        cm_stop_all()
        with GUARD_LOCK:
            for clicker_kind in CLICKER_MATCH_KEYS:
                CLICKER_MATCH_KEYS[clicker_kind] = ""
        return {"status": "ok", "stopped": "all"}

    if do_reset:
        ok = cm_reset(kind, local_port=LOCAL_PORT,
                      user_key=LOCAL_WS_TOKEN or USER_KEY,
                      relay_ws_url="",
                      proxy_settings=CLICKER_PROXY_SETTINGS,
                      guard_url=f"http://127.0.0.1:{LOCAL_PORT}/api/guard/observe")
        if not ok:
            with GUARD_LOCK:
                if kind in CLICKER_MATCH_KEYS:
                    CLICKER_MATCH_KEYS[kind] = ""
        return {"status": "ok", "reset": ok}
    stopped = cm_stop(kind)
    with GUARD_LOCK:
        if kind in CLICKER_MATCH_KEYS:
            CLICKER_MATCH_KEYS[kind] = ""
    return {"status": "ok", "stopped": stopped}


@app.get("/api/clicker/status")
async def api_clicker_status(req: Request):
    _require_local_auth(req)
    match_key = req.query_params.get("match_key", "").strip()
    with GUARD_LOCK:
        guard_limit = GUARD_MAX_BETS_PER_MATCH
        guard_badge_state = GUARD_BADGE_STATE
        guard_used = GUARD_OBSERVED_BY_MATCH.get(match_key, 0) if match_key else 0
    return {
        "status": "ok",
        "clickers": cm_status(),
        "guard": {
            "max_bets_per_match": guard_limit,
            "indicator": guard_badge_state,
            "used": guard_used,
            "limit_reached": bool(guard_limit and guard_used >= guard_limit),
        },
        "proxy": {"enabled": CLICKER_PROXY_SETTINGS is not None},
        "metrics": CLICKER_METRICS,
        "ring_counts": CLICKER_RING_COUNTS,
        "last_click": CLICKER_LAST,
        "last_server_latency": CLICKER_LAST_SERVER_LATENCY,
    }


# ═══════════════════════════════════════════════════════════
#  EntitySports stream, fanned out locally to the panel and clickers
# ═══════════════════════════════════════════════════════════
def _watch_key_from_message(message: str) -> str | None:
    if message.startswith("watch:"):
        return message[6:].strip()
    try:
        payload = json.loads(message)
    except ValueError:
        return None
    if isinstance(payload, dict) and payload.get("type") == "watch":
        key = payload.get("key")
        return key.strip() if isinstance(key, str) else ""
    return None


async def _close_slow_local_client(ws: WebSocket) -> None:
    try:
        await ws.close(code=1013, reason="local event queue is full")
    except Exception:
        pass


def _fanout_local(message: str) -> None:
    match_key = ""
    message_type = None
    try:
        payload = json.loads(message)
        if isinstance(payload, dict):
            match_key = str(payload.get("id") or "")
            message_type = payload.get("t")
    except ValueError:
        pass

    for ws, state in list(_LOCAL_WS_CLIENTS.items()):
        if state["closed"]:
            continue
        if state["role"] == "clicker" and message_type not in {"ev", "reset"}:
            continue
        if match_key and state["match_key"] and state["match_key"] != match_key:
            continue
        try:
            state["queue"].put_nowait(message)
        except asyncio.QueueFull:
            state["closed"] = True
            asyncio.create_task(_close_slow_local_client(ws))


async def _local_ws_writer(ws: WebSocket, state: dict) -> None:
    while True:
        message = await state["queue"].get()
        await ws.send_text(message)


def _entity_ws_url(token: str) -> str:
    parts = urlsplit(ENTITY_PUSH_URL)
    if parts.scheme not in ("ws", "wss") or not parts.netloc:
        raise ValueError("ES_PUSH_URL must be a ws:// or wss:// URL")
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if key.lower() != "token"]
    query.append(("token", token))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _scrub_entity_error(error: Exception, token: str) -> str:
    message = str(error)
    if token:
        message = message.replace(token, "<redacted>")
    return re.sub(r"([?&]token=)[^&\s]+", r"\1<redacted>", message, flags=re.IGNORECASE)


async def _entity_push_loop() -> None:
    global _UPSTREAM_SOCKET
    delay = 3
    while True:
        await _ENTITY_TOKEN_READY.wait()
        token = ES_TOKEN
        if not token:
            continue
        active_socket = None
        try:
            async with websockets.connect(
                _entity_ws_url(token), ping_interval=None, max_size=None,
            ) as upstream:
                active_socket = upstream
                _UPSTREAM_SOCKET = upstream
                delay = 3
                log.info("EntitySports push connected")
                async for raw in upstream:
                    update = normalize_upstream(raw)
                    if update is None:
                        continue
                    _fanout_local(json.dumps(
                        update["payload"], separators=(",", ":"), default=str
                    ))
                    await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("EntitySports push disconnected: %s", _scrub_entity_error(e, token))
        finally:
            if _UPSTREAM_SOCKET is active_socket:
                _UPSTREAM_SOCKET = None
        if ES_TOKEN != token:
            delay = 1
            continue
        await asyncio.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_S)


@app.websocket("/ws")
async def ws_hub(ws: WebSocket):
    await ws.accept()
    role = ws.query_params.get("role", "panel").lower()
    client_token = (ws.query_params.get("token") or "").strip()
    if not RELAY_WS:
        await ws.close(code=1011, reason="relay not configured")
        return
    if not LOCAL_WS_TOKEN or not client_token or client_token != LOCAL_WS_TOKEN:
        await ws.close(code=4401, reason="invalid local session")
        return

    state = {
        "role": "clicker" if role == "clicker" else "panel",
        "match_key": "",
        "queue": asyncio.Queue(maxsize=LOCAL_WS_QUEUE_SIZE),
        "closed": False,
    }
    _LOCAL_WS_CLIENTS[ws] = state
    writer = asyncio.create_task(_local_ws_writer(ws, state))
    try:
        while True:
            message = await ws.receive_text()
            if message == "ping":
                try:
                    state["queue"].put_nowait("pong")
                except asyncio.QueueFull:
                    await ws.close(code=1013, reason="local event queue is full")
                    return
                continue
            match_key = _watch_key_from_message(message)
            if match_key is not None:
                state["match_key"] = match_key
    except WebSocketDisconnect:
        pass
    finally:
        _LOCAL_WS_CLIENTS.pop(ws, None)
        writer.cancel()
        await asyncio.gather(writer, return_exceptions=True)


# ═══════════════════════════════════════════════════════════
#  Static files
# ═══════════════════════════════════════════════════════════
def _file(name: str):
    f = BASE_DIR / name
    if not f.exists():
        return JSONResponse({"detail": f"{name} not found"}, status_code=404)
    return FileResponse(f)


@app.get("/")
async def index():
    return _file("index.html")


@app.get("/index.css")
async def css():
    return _file("index.css")


@app.get("/script.js")
async def js():
    return _file("script.js")


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "relay_configured": bool(RELAY_HTTP and USER_KEY),
        "relay_ws": RELAY_WS or None,
        "relay_http": RELAY_HTTP or None,
        "user_key_set": bool(USER_KEY),
        "local_port": LOCAL_PORT,
        "clickers": cm_status(),
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=LOCAL_PORT,
                access_log=False, log_level="warning")