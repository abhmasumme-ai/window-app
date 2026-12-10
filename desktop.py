"""Starts the local server and opens the app in a native Windows WebView2 window."""
import json
import os
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from urllib.parse import urlsplit

import httpx
import uvicorn
import webview

from clicker_manager import stop_all as stop_all_clickers


APP_DIR = Path(__file__).resolve().parent
APP_ICON = APP_DIR / "installer" / "app_icon.ico"
_INSTANCE_MUTEX_NAME = "Local\\DarkMullingSystem.Desktop.1"
_INSTANCE_MUTEX_HANDLE = None
_LOCAL_RELAY_SERVER = None
_LOCAL_RELAY_THREAD = None


def acquire_single_instance() -> bool:
    if os.name != "nt":
        return True

    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    create_mutex.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (ctypes.c_void_p,)
    close_handle.restype = ctypes.c_int
    ctypes.set_last_error(0)
    handle = create_mutex(None, True, _INSTANCE_MUTEX_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        close_handle(handle)
        return False

    global _INSTANCE_MUTEX_HANDLE
    _INSTANCE_MUTEX_HANDLE = handle
    return True


def set_windows_app_id() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "DarkMullingSystem.Desktop.1"
        )
    except (AttributeError, OSError):
        pass


def _read_cfg():
    appdata = Path(os.environ.get("APPDATA") or Path.home())
    appdata_cfg = appdata / "DarkMullingSystem" / "config.json"
    legacy_appdata_cfg = appdata / "CricketPanel" / "config.json"
    project = Path(__file__).resolve().parent / "config.json"
    for path in (appdata_cfg, legacy_appdata_cfg, project):
        try:
            return json.loads(path.read_text())
        except Exception:
            continue
    return {}


def wait_until_up(port: int, timeout: float = 20.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def _local_relay_port(cfg: dict) -> int | None:
    relay_url = str(cfg.get("relay_url") or "").strip()
    if not relay_url:
        return None
    try:
        parsed = urlsplit(relay_url)
        port = parsed.port
    except ValueError as error:
        raise RuntimeError("Invalid relay_url in config.json") from error
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        return None
    return port or (443 if parsed.scheme == "wss" else 80)


def _relay_health(port: int) -> bool:
    try:
        response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
    except httpx.ConnectError:
        return False
    if response.status_code != 200:
        raise RuntimeError(
            f"Local relay port {port} is responding with HTTP {response.status_code}"
        )
    return True


def start_local_relay_if_needed(cfg: dict) -> None:
    global _LOCAL_RELAY_SERVER, _LOCAL_RELAY_THREAD
    port = _local_relay_port(cfg)
    if port is None or _relay_health(port):
        return

    try:
        from dotenv import load_dotenv
    except ImportError as error:
        raise RuntimeError("python-dotenv is required to load local relay settings") from error
    load_dotenv(APP_DIR / ".env", override=False)
    os.environ["ES_PUSH_ENABLED"] = "0"

    _LOCAL_RELAY_SERVER = uvicorn.Server(
        uvicorn.Config(
            "relay_server:app",
            host="127.0.0.1",
            port=port,
            log_level="info",
        )
    )
    _LOCAL_RELAY_THREAD = threading.Thread(
        target=_LOCAL_RELAY_SERVER.run,
        name="local-relay",
        daemon=True,
    )
    _LOCAL_RELAY_THREAD.start()

    deadline = time.time() + 30.0
    while time.time() < deadline:
        if _LOCAL_RELAY_THREAD is None or not _LOCAL_RELAY_THREAD.is_alive():
            stop_local_relay()
            raise RuntimeError("Local relay failed to start; check its startup logs")
        if _relay_health(port):
            return
        time.sleep(0.3)

    stop_local_relay()
    raise RuntimeError("Local relay did not become ready within 30 seconds")


def stop_local_relay() -> None:
    global _LOCAL_RELAY_SERVER, _LOCAL_RELAY_THREAD
    if _LOCAL_RELAY_SERVER is not None:
        _LOCAL_RELAY_SERVER.should_exit = True
    if _LOCAL_RELAY_THREAD is not None:
        _LOCAL_RELAY_THREAD.join(timeout=10.0)
    _LOCAL_RELAY_SERVER = None
    _LOCAL_RELAY_THREAD = None


def show_error(error: BaseException) -> None:
    root = tk.Tk()
    root.withdraw()
    messagebox.showerror("Dark Mulling System", str(error))
    root.destroy()


def set_window_icon(window) -> None:
    if os.name != "nt" or not APP_ICON.is_file():
        return

    from System import Action
    from System.Drawing import Icon

    def apply_icon() -> None:
        window.native.Icon = Icon(str(APP_ICON))

    window.native.Invoke(Action(apply_icon))


def main():
    if not acquire_single_instance():
        return
    set_windows_app_id()
    cfg = _read_cfg()
    port = int(cfg.get("local_port", 5000))
    cdp_port = int(os.environ.get("PLAYWRIGHT_CDP_PORT", "9222"))
    start_local_relay_if_needed(cfg)

    try:
        # Set CDP URL before the uvicorn thread imports main.py.
        os.environ["PLAYWRIGHT_CDP_URL"] = f"http://127.0.0.1:{cdp_port}"
        os.environ.setdefault("PYTHONUNBUFFERED", "1")

        threading.Thread(
            target=uvicorn.run,
            args=("main:app",),
            kwargs={"host": "127.0.0.1", "port": port,
                    "access_log": False, "log_level": "warning"},
            daemon=True,
        ).start()

        if not wait_until_up(port):
            raise RuntimeError("main.py failed to start")

        window = webview.create_window(
            title="Dark Mulling System",
            url=f"http://127.0.0.1:{port}/",
            width=1440,
            height=900,
            min_size=(1100, 700),
            text_select=False,
            confirm_close=True,
        )

        def on_closing() -> None:
            import main as app_server

            stop_all_clickers()
            app_server.stop_all_browser_hosts()

        window.events.shown += set_window_icon
        window.events.closing += on_closing
        webview.start(gui="edgechromium")
    finally:
        stop_local_relay()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        show_error(error)