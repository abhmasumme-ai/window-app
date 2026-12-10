"""
clicker_manager.py — spawn / stop / reset clicker subprocesses.
"""
import logging
import os
import subprocess
import sys
import threading
import json
from collections import deque
from pathlib import Path

log = logging.getLogger("clickers")
BASE = Path(__file__).resolve().parent
CLICKERS_DIR = BASE / "clickers"

CLICKERS = {
    "delivery": "clicker_delivery.py",
    "wicket":   "clicker_wicket.py",
    "batsman":  "clicker_batsman.py",
    "custom":   "clicker_custom.py",
}

PROCS: dict[str, subprocess.Popen] = {}
LAST:  dict[str, tuple] = {}
LAST_RELAY_WS: dict[str, str] = {}
LAST_CDP_URL: dict[str, str] = {}
OUTPUT_LIMIT = 200
OUTPUTS = {kind: deque(maxlen=OUTPUT_LIMIT) for kind in CLICKERS}
OUTPUT_SEQUENCES = {kind: 0 for kind in CLICKERS}
_OUTPUT_LOCK = threading.Lock()
CDP_URL = os.environ.get("PLAYWRIGHT_CDP_URL", "http://127.0.0.1:9222")


def _kill_tree(pid: int):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=5)
        except Exception as e:
            log.warning("taskkill %s: %r", pid, e)
        return

    # POSIX: SIGTERM → wait 2s → SIGKILL
    import signal
    import time as _time
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return

    deadline = _time.time() + 2.0
    while _time.time() < deadline:
        try:
            os.killpg(pgid, 0)   # probe: still alive?
        except OSError:
            return               # exited cleanly
        _time.sleep(0.1)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _python() -> str:
    if getattr(sys, "frozen", False):
        return os.environ.get("CLICKER_PYTHON", "python")
    return sys.executable


def _capture_output(kind: str, process: subprocess.Popen, show: bool):
    if process.stdout is None:
        return
    try:
        for raw_line in process.stdout:
            line = raw_line.rstrip("\r\n")[:2000]
            with _OUTPUT_LOCK:
                if PROCS.get(kind) is not process:
                    continue
                OUTPUT_SEQUENCES[kind] += 1
                OUTPUTS[kind].append({
                    "seq": OUTPUT_SEQUENCES[kind],
                    "text": line,
                })
            if show:
                print(f"[{kind}] {line}", flush=True)
    finally:
        process.stdout.close()


def start(kind: str, match_key: str, site_url: str = "",
          match_url: str = "", mode: str = "solo",
          *, local_port: int = 5000, user_key: str = "",
          relay_ws_url: str = "", proxy_settings: dict | None = None,
          cdp_url: str | None = None, guard_url: str = "") -> dict:
    if kind not in CLICKERS:
        raise ValueError(f"unknown clicker kind: {kind!r}")
    script = CLICKERS_DIR / CLICKERS[kind]
    if not script.exists():
        raise FileNotFoundError(f"clicker script missing: {script}")

    stop(kind)

    cmd = [_python(), "-u", str(script), str(match_key)]
    if mode == "hybrid":
        cmd.append("multi")

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"]   = "1"
    env["CLICKER_NO_PROMPT"]  = "1"
    env["CLICKER_SITE_URL"]   = site_url or ""
    env["CLICKER_MATCH_URL"]  = match_url or ""
    env["CLICKER_MATCH_ID"]   = str(match_key)
    env["CLICKER_REPORT_URL"] = f"http://127.0.0.1:{local_port}/api/clicker/report"
    env["CLICKER_GUARD_URL"]  = guard_url or ""
    env["CLICKER_AUTH_TOKEN"] = user_key or ""
    if proxy_settings:
        env["CLICKER_PROXY_SETTINGS"] = json.dumps(proxy_settings, separators=(",", ":"))
    else:
        env.pop("CLICKER_PROXY_SETTINGS", None)
    if relay_ws_url:
        separator = "&" if "?" in relay_ws_url else "?"
        env["CLICKER_WS_URL"] = f"{relay_ws_url}{separator}role=clicker"
    else:
        env["CLICKER_WS_URL"] = f"ws://127.0.0.1:{local_port}/ws?role=clicker"
    env["CLICKER_WS_TOKEN"]   = user_key or ""
    effective_cdp_url = cdp_url or os.environ.get("PLAYWRIGHT_CDP_URL", CDP_URL)
    env["PLAYWRIGHT_CDP_URL"] = effective_cdp_url
    env["CLICKER_TAB_KIND"]   = kind
    if mode == "hybrid":
        env["CLICKER_MULTI"] = "1"
    else:
        env.pop("CLICKER_MULTI", None)

    show = os.environ.get("CLICKER_SHOW_OUTPUT") == "1"

    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    p = subprocess.Popen(
        cmd, env=env, cwd=str(BASE),
        creationflags=flags,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    with _OUTPUT_LOCK:
        OUTPUTS[kind].clear()
        OUTPUT_SEQUENCES[kind] = 0
        PROCS[kind] = p
    LAST[kind]  = (match_key, site_url, match_url, mode)
    LAST_RELAY_WS[kind] = relay_ws_url
    LAST_CDP_URL[kind] = effective_cdp_url
    threading.Thread(
        target=_capture_output, args=(kind, p, show),
        name=f"clicker-output-{kind}", daemon=True,
    ).start()
    log.info("started %s pid=%s mode=%s key=%s", kind, p.pid, mode, match_key)
    return {"pid": p.pid, "cmd": " ".join(cmd), "mode": mode}


def stop(kind: str) -> bool:
    with _OUTPUT_LOCK:
        p = PROCS.pop(kind, None)
    if p is None:
        return False
    if p.poll() is None:
        _kill_tree(p.pid)
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    log.info("stopped %s (pid=%s rc=%s)", kind, p.pid, p.returncode)
    return True


def reset(kind: str, *, local_port: int = 5000, user_key: str = "",
          relay_ws_url: str | None = None, proxy_settings: dict | None = None,
          guard_url: str = "") -> bool:
    params = LAST.get(kind)
    stop(kind)
    if not params:
        return False
    match_key, site_url, match_url, mode = params
    try:
        start(kind, match_key, site_url, match_url, mode,
              local_port=local_port, user_key=user_key,
              relay_ws_url=(
                  LAST_RELAY_WS.get(kind, "")
                  if relay_ws_url is None else relay_ws_url
              ),
              proxy_settings=proxy_settings,
              cdp_url=LAST_CDP_URL.get(kind),
              guard_url=guard_url)
        return True
    except Exception as e:
        log.warning("reset %s failed: %r", kind, e)
        return False


def stop_all():
    for k in list(PROCS):
        stop(k)


def status() -> dict:
    out = {}
    for kind in CLICKERS:
        with _OUTPUT_LOCK:
            p = PROCS.get(kind)
            output = list(OUTPUTS[kind])
        if p is None:
            out[kind] = {"running": False, "output": output}
        else:
            rc = p.poll()
            out[kind] = {
                "running": rc is None,
                "pid": p.pid,
                "returncode": rc,
                "last_params": LAST.get(kind),
                "output": output,
            }
    return out