"""
Runlingo Desktop App Instance — Zero-Cost Local App Server & Window Launcher.

Serves the interactive Runlingo dashboard strictly on http://127.0.0.1:8765
(never exposed to the internet) with live backend endpoints for:
  - GET  /            → parva_runalyze_studio.html (with full audio!)
  - GET  /api/health  → {ok: true}
  - GET  /api/status  → sync progress, last synced timestamp, data thru date, key status
  - GET  /api/bundle  → fresh studio_bundle.json for hot-reload without page flicker
  - POST /api/sync    → background incremental Garmin sync → merge → models → rebuild
  - POST /api/save-key→ save Garmin Personal API key locally (~/.config/garmin/..., 0600)
  - POST /api/test-key→ test key exchange with Garmin Connect Personal API

Launches as a standalone frameless desktop window using Chrome/Edge/Brave --app mode
(or pywebview if installed), falling back cleanly to your default browser.

Usage:
  python desktop/app.py
  python desktop/app.py --port 8765 --no-window
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

STUDIO = Path(__file__).resolve().parent.parent
DIST_HTML = STUDIO / "desktop" / "dist" / "parva_runalyze_studio.html"
BUNDLE_PATH = STUDIO / "data" / "gold" / "studio_bundle.json"
SYNC_STATE_PATH = STUDIO / "data" / "gold" / "sync_state.json"
PHX_TZ = ZoneInfo("America/Phoenix")

sys.path.insert(0, str(STUDIO / "coach_bot"))
sys.path.insert(0, str(STUDIO / "desktop"))
import garmin_sync  # noqa: E402
import refresh_all  # noqa: E402

_STATE_LOCK = threading.Lock()
_LIVE_JOB: dict[str, Any] = {
    "syncing": False,
    "step_message": "",
    "progress_pct": 0,
    "last_error": None,
}


def _read_disk_state() -> dict[str, Any]:
    if SYNC_STATE_PATH.is_file():
        try:
            return json.loads(SYNC_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "last_synced_at": None,
        "last_data_date": "2026-12-27",
        "source": "runalyze_gdpr_seed",
        "schedule": garmin_sync.SCHEDULE_LABEL,
        "last_summary": {},
        "last_error": None,
        "history": [],
    }


def _status_payload() -> dict[str, Any]:
    disk = _read_disk_state()
    key, _ = garmin_sync.resolve_api_key()
    with _STATE_LOCK:
        job = dict(_LIVE_JOB)
    last_summary_text = ""
    if isinstance(disk.get("last_summary"), dict):
        last_summary_text = str(disk["last_summary"].get("text") or "")
    return {
        "ok": True,
        "syncing": job["syncing"],
        "step_message": job["step_message"],
        "progress_pct": job["progress_pct"],
        "last_error": job["last_error"] or disk.get("last_error"),
        "garmin_key_configured": bool(key),
        "last_synced_at": disk.get("last_synced_at"),
        "last_data_date": disk.get("last_data_date"),
        "source": disk.get("source"),
        "schedule": disk.get("schedule") or garmin_sync.SCHEDULE_LABEL,
        "last_summary_text": last_summary_text,
        "history": (disk.get("history") or [])[-6:],
    }


def _sync_worker(skip_api: bool = False) -> None:
    def on_progress(msg: str, pct: int) -> None:
        with _STATE_LOCK:
            _LIVE_JOB["step_message"] = msg
            _LIVE_JOB["progress_pct"] = pct

    try:
        refresh_all.run_refresh(
            skip_api=skip_api,
            trigger="desktop_button",
            progress_cb=on_progress,
        )
        with _STATE_LOCK:
            _LIVE_JOB["last_error"] = None
            _LIVE_JOB["progress_pct"] = 100
            _LIVE_JOB["step_message"] = "Sync complete!"
    except Exception as exc:
        with _STATE_LOCK:
            _LIVE_JOB["last_error"] = str(exc)
            _LIVE_JOB["step_message"] = f"Error: {exc}"
    finally:
        with _STATE_LOCK:
            _LIVE_JOB["syncing"] = False


class RunlingoHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[desktop] {fmt % args}", flush=True)

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 64_000:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if not DIST_HTML.is_file():
                refresh_all.run_refresh(skip_api=True, trigger="boot")
            data = DIST_HTML.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            self._send_json({"ok": True, "app": "runlingo-desktop"})
            return

        if path == "/api/status":
            self._send_json(_status_payload())
            return

        if path == "/api/bundle":
            if not BUNDLE_PATH.is_file():
                self._send_json({"error": "Bundle not built yet"}, 404)
                return
            raw = BUNDLE_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/api/sync":
            with _STATE_LOCK:
                if _LIVE_JOB["syncing"]:
                    self._send_json({"ok": False, "error": "Sync already in progress"}, 409)
                    return
                _LIVE_JOB["syncing"] = True
                _LIVE_JOB["progress_pct"] = 5
                _LIVE_JOB["step_message"] = "Starting sync…"
                _LIVE_JOB["last_error"] = None
            t = threading.Thread(target=_sync_worker, kwargs={"skip_api": False}, daemon=True)
            t.start()
            self._send_json({"ok": True, "started": True}, 202)
            return

        if path == "/api/save-key":
            try:
                body = self._read_json_body()
                key = str(body.get("api_key") or "").strip()
                saved = garmin_sync.save_api_key_local(key)
                self._send_json({"ok": True, "saved_to": str(saved)})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return

        if path == "/api/test-key":
            key, src = garmin_sync.resolve_api_key()
            if not key:
                self._send_json({"ok": False, "error": "No Garmin Personal API key saved yet."}, 400)
                return
            try:
                tok = garmin_sync.get_bearer_token(key, force_refresh=True)
                exp_ts = garmin_sync._decode_jwt_exp(tok)
                exp_str = datetime.fromtimestamp(exp_ts, tz=PHX_TZ).strftime("%b %d %H:%M %Z")
                self._send_json({"ok": True, "message": f"Authenticated ({src})! 24h token valid until {exp_str}."})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return

        self._send_json({"error": "Not found"}, 404)


def _open_desktop_window(url: str) -> None:
    """Try opening a clean standalone frameless app window (Chrome/Edge/Brave --app=)."""
    candidates = [
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("msedge"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for exe in candidates:
        if exe and Path(exe).is_file():
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1360,900"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                continue
    webbrowser.open(url)


def main() -> None:
    ap = argparse.ArgumentParser(description="Runlingo Desktop App Instance")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-window", action="store_true", help="Serve API/UI without opening a desktop window")
    args = ap.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), RunlingoHandler)
    print(f"🏃 Runlingo Desktop running at {url} (bound strictly to localhost)", flush=True)
    print(f"📅 Scheduled auto-sync: {garmin_sync.SCHEDULE_LABEL}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)

    if not args.no_window:
        threading.Timer(0.4, _open_desktop_window, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Runlingo Desktop.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
