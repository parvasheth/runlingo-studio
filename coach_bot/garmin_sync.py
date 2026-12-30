"""
Garmin Connect Personal API v1 — Zero-Cost Incremental Sync Client
Uses the official Garmin Connect Personal API (https://personal.connectapi.garmin.com)
with free self-generated keys from https://connect.garmin.com/app/settings/personalApiToken.

Features:
  - Discovers key from: GARMIN_PERSONAL_API_KEY, GARMIN_PERSONAL_API_TOKEN,
    or ~/.config/garmin/connect-personal-api-key
  - Exchanges key for a 24h JWT bearer token (cached with 0600 perms in
    ~/.config/garmin/connect-personal-api-bearer-token.json; auto-refreshes on 401)
  - Incremental: picks up from (last_data_date - 2 days overlap) through today
    in America/Phoenix (chunked into <=28-day windows, strictly sequential concurrency=1)
  - Downloads original .fit ZIP archives for NEW activities not yet archived
  - Writes raw JSON + FIT files into data/bronze/garmin_api/ and status to data/gold/sync_state.json

Usage:
  .venv/bin/python coach_bot/garmin_sync.py                 # incremental from last date
  .venv/bin/python coach_bot/garmin_sync.py --days 14       # explicit lookback
  .venv/bin/python coach_bot/garmin_sync.py --test-auth     # verify key exchange only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import stat
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import httpx

STUDIO_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = STUDIO_ROOT / "data" / "gold" / "parva.duckdb"
BRONZE_DIR = STUDIO_ROOT / "data" / "bronze" / "garmin_api"
FIT_DIR = BRONZE_DIR / "fit"
SYNC_STATE_PATH = STUDIO_ROOT / "data" / "gold" / "sync_state.json"

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
DEFAULT_KEY_FILE = Path.home() / ".config" / "garmin" / "connect-personal-api-key"
TOKEN_CACHE_FILE = Path.home() / ".config" / "garmin" / "connect-personal-api-bearer-token.json"
PHX_TZ = ZoneInfo("America/Phoenix")
SCHEDULE_LABEL = "Every Sunday 9:00 PM MST (America/Phoenix)"


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def resolve_api_key(key_file: Path | None = None) -> tuple[str | None, str]:
    """Return (api_key, source_name). Never logs or prints the key value."""
    if key_file is not None:
        if key_file.is_file():
            val = key_file.read_text(encoding="utf-8").strip()
            if val:
                return val, f"file:{key_file}"
        return None, "missing"

    for env_name in ("GARMIN_PERSONAL_API_KEY", "GARMIN_PERSONAL_API_TOKEN"):
        val = (os.getenv(env_name) or "").strip()
        if val:
            return val, f"env:{env_name}"

    if DEFAULT_KEY_FILE.is_file():
        val = DEFAULT_KEY_FILE.read_text(encoding="utf-8").strip()
        if val:
            return val, f"file:{DEFAULT_KEY_FILE}"

    return None, "missing"


def save_api_key_local(api_key: str, key_file: Path = DEFAULT_KEY_FILE) -> Path:
    """Save the user's Garmin Personal API key locally with 0600 permissions."""
    cleaned = api_key.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("API key must be non-empty with no spaces or newlines.")
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(cleaned + "\n", encoding="utf-8")
    _chmod_600(key_file)
    return key_file


def _decode_jwt_exp(token: str) -> float:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Token response is not a valid JWT.")
    payload_b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        raise ValueError("JWT missing numeric exp claim.")
    return float(exp)


def _key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def get_bearer_token(api_key: str, force_refresh: bool = False, timeout: float = 25.0) -> str:
    """Exchange Personal API key for a cached 24h JWT bearer token."""
    kh = _key_hash(api_key)
    now = time.time()
    if not force_refresh and TOKEN_CACHE_FILE.is_file():
        try:
            cache = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            if (
                cache.get("key_hash") == kh
                and isinstance(cache.get("access_token"), str)
                and float(cache.get("expires_at", 0)) - now > 3600
            ):
                return cache["access_token"]
        except Exception:
            pass

    url = f"{BASE_URL}{TOKEN_PATH}"
    headers = {"Authorization": f"ApiKey {api_key}", "Accept": "text/plain, application/json"}
    with httpx.Client(timeout=timeout) as client:
        r = client.post(url, headers=headers)
    if r.status_code == 401:
        raise RuntimeError("Garmin rejected the Personal API key (HTTP 401). Check if expired or revoked.")
    if r.status_code == 500:
        raise RuntimeError(
            "Garmin token endpoint returned HTTP 500. Note: since Dec 2026 Garmin sometimes returns "
            "HTTP 500 to cloud/datacenter IPs while succeeding from your home desktop connection."
        )
    if r.status_code >= 400:
        raise RuntimeError(f"Garmin token exchange failed (HTTP {r.status_code}): {r.text[:160]}")

    raw = r.text.strip()
    token = raw
    if raw.startswith("{"):
        parsed = json.loads(raw)
        token = str(parsed.get("access_token") or parsed.get("token") or "")
    exp = _decode_jwt_exp(token)

    TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_CACHE_FILE.write_text(
        json.dumps({"key_hash": kh, "access_token": token, "expires_at": exp}, indent=2),
        encoding="utf-8",
    )
    _chmod_600(TOKEN_CACHE_FILE)
    return token


def get_last_data_date() -> date:
    """Find the most recent activity/health date already stored in DuckDB."""
    dates: list[date] = []
    if DB_PATH.is_file():
        con = duckdb.connect(str(DB_PATH), read_only=True)
        try:
            for sql in (
                "SELECT MAX(local_date) FROM activities",
                "SELECT MAX(date) FROM health_daily WHERE sleep_h IS NOT NULL",
                "SELECT MAX(date) FROM health_daily WHERE hrv_ms IS NOT NULL",
            ):
                val = con.execute(sql).fetchone()[0]
                if val:
                    dates.append(date.fromisoformat(str(val)[:10]))
        finally:
            con.close()
    return max(dates) if dates else date(2026, 12, 27)


def get_existing_activity_ids() -> set[str]:
    ids: set[str] = set()
    if DB_PATH.is_file():
        con = duckdb.connect(str(DB_PATH), read_only=True)
        try:
            rows = con.execute("SELECT activity_id FROM activities").fetchall()
            ids.update(str(r[0]) for r in rows)
        finally:
            con.close()
    # Also check already-downloaded garmin activity ids
    manifest = BRONZE_DIR / "downloaded_ids.json"
    if manifest.is_file():
        try:
            ids.update(str(x) for x in json.loads(manifest.read_text(encoding="utf-8")))
        except Exception:
            pass
    return ids


def _date_windows(start_d: date, end_d: date, max_days: int = 28) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cur = start_d
    while cur <= end_d:
        win_end = min(cur + timedelta(days=max_days - 1), end_d)
        windows.append((cur, win_end))
        cur = win_end + timedelta(days=1)
    return windows


def _load_sync_state() -> dict[str, Any]:
    if SYNC_STATE_PATH.is_file():
        try:
            return json.loads(SYNC_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "last_synced_at": None,
        "last_data_date": get_last_data_date().isoformat(),
        "source": "runalyze_gdpr_seed",
        "status": "idle",
        "schedule": SCHEDULE_LABEL,
        "history": [],
    }


def _save_sync_state(state: dict[str, Any]) -> None:
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SYNC_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _api_get(
    client: httpx.Client,
    path: str,
    api_key: str,
    bearer_box: dict[str, str],
    params: dict[str, Any] | None = None,
    expect_bytes: bool = False,
) -> Any:
    url = f"{BASE_URL}{path}"
    for attempt in range(2):
        headers = {
            "Authorization": f"Bearer {bearer_box['token']}",
            "Accept": "application/octet-stream, application/zip" if expect_bytes else "application/json",
        }
        r = client.get(url, headers=headers, params=params)
        if r.status_code == 401 and attempt == 0:
            bearer_box["token"] = get_bearer_token(api_key, force_refresh=True)
            continue
        if r.status_code == 204:
            return None
        if r.status_code == 429:
            raise RuntimeError("Garmin API rate limit hit (HTTP 429). Wait a few minutes and try again.")
        if r.status_code >= 400:
            raise RuntimeError(f"GET {path} HTTP {r.status_code}: {r.text[:160]}")
        return r.content if expect_bytes else r.json()
    return None


def sync_from_garmin(
    days: int | None = None,
    progress_cb: Any = None,
    key_file: Path | None = None,
) -> dict[str, Any]:
    """Incrementally pull new activities & wellness from Garmin Connect Personal API v1."""
    def emit(msg: str) -> None:
        print(msg, flush=True)
        if progress_cb:
            progress_cb(msg)

    api_key, key_src = resolve_api_key(key_file)
    if not api_key:
        raise RuntimeError(
            "No Garmin Personal API key configured. Generate a free key at "
            "https://connect.garmin.com/app/settings/personalApiToken and save it via "
            "Sync Settings (or ~/.config/garmin/connect-personal-api-key)."
        )

    BRONZE_DIR.mkdir(parents=True, exist_ok=True)
    FIT_DIR.mkdir(parents=True, exist_ok=True)

    today_phx = datetime.now(PHX_TZ).date()
    if days is not None:
        start_d = today_phx - timedelta(days=max(1, days))
    else:
        last_d = get_last_data_date()
        # 2-day overlap catches late watch syncs without missing anything
        start_d = min(last_d - timedelta(days=2), today_phx)
    end_d = today_phx

    emit(f"Exchanging Garmin Personal API key ({key_src}) for 24h bearer token…")
    bearer_box = {"token": get_bearer_token(api_key)}

    existing_ids = get_existing_activity_ids()
    windows = _date_windows(start_d, end_d, max_days=28)
    counts = {
        "window_start": start_d.isoformat(),
        "window_end": end_d.isoformat(),
        "sleep_windows": 0,
        "hrv_windows": 0,
        "summary_windows": 0,
        "weight_windows": 0,
        "vo2_windows": 0,
        "activities_listed": 0,
        "fit_downloaded": 0,
        "warnings": [],
    }

    downloaded_manifest_path = BRONZE_DIR / "downloaded_ids.json"
    downloaded_ids: set[str] = set()
    if downloaded_manifest_path.is_file():
        try:
            downloaded_ids = set(str(x) for x in json.loads(downloaded_manifest_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    # Strictly sequential (concurrency=1) to stay polite under Garmin rate limits
    with httpx.Client(timeout=30.0) as client:
        for ws, we in windows:
            tag = f"{ws.isoformat()}_{we.isoformat()}"
            emit(f"Pulling wellness {ws.isoformat()} → {we.isoformat()}…")

            for label, path, params, out_prefix, count_key in (
                (
                    "sleep",
                    "/sleep-service/sleep/dailySleepSummariesByDate",
                    {"startDate": ws.isoformat(), "endDate": we.isoformat()},
                    "sleep",
                    "sleep_windows",
                ),
                (
                    "hrv",
                    f"/hrv-service/hrv/daily/{ws.isoformat()}/{we.isoformat()}",
                    None,
                    "hrv",
                    "hrv_windows",
                ),
                (
                    "daily_summaries",
                    "/usersummary-service/v2/dailysummaries",
                    {"startDate": ws.isoformat(), "endDate": we.isoformat()},
                    "daily_summaries",
                    "summary_windows",
                ),
                (
                    "weights",
                    f"/weight-service/weight/range/{ws.isoformat()}/{we.isoformat()}",
                    {"includeAll": "true"},
                    "weights",
                    "weight_windows",
                ),
                (
                    "vo2max",
                    f"/metrics-service/metrics/maxmet/daily/{ws.isoformat()}/{we.isoformat()}",
                    None,
                    "vo2max",
                    "vo2_windows",
                ),
                (
                    "body_battery",
                    "/wellness-service/wellness/bodyBattery/reports/daily",
                    {"startDate": ws.isoformat(), "endDate": we.isoformat()},
                    "body_battery",
                    None,
                ),
            ):
                try:
                    data = _api_get(client, path, api_key, bearer_box, params=params)
                    if data is not None:
                        (BRONZE_DIR / f"{out_prefix}_{tag}.json").write_text(
                            json.dumps(data, indent=2), encoding="utf-8"
                        )
                        if count_key:
                            counts[count_key] += 1
                except Exception as exc:
                    warn = f"{label} ({tag}): {exc}"
                    counts["warnings"].append(warn)
                    emit(f"[WARN] {warn}")
                time.sleep(0.25)

        # Paginated activity search
        emit(f"Listing Garmin activities {start_d.isoformat()} → {end_d.isoformat()}…")
        all_acts: list[dict[str, Any]] = []
        offset = 0
        limit = 45
        while True:
            page = _api_get(
                client,
                "/activitylist-service/activities/search/activities",
                api_key,
                bearer_box,
                params={
                    "start": offset,
                    "limit": limit,
                    "startDate": start_d.isoformat(),
                    "endDate": end_d.isoformat(),
                },
            )
            if not page or not isinstance(page, list):
                break
            all_acts.extend(page)
            if len(page) < limit:
                break
            offset += limit
            time.sleep(0.25)

        counts["activities_listed"] = len(all_acts)
        (BRONZE_DIR / f"activities_{start_d.isoformat()}_{end_d.isoformat()}.json").write_text(
            json.dumps(all_acts, indent=2), encoding="utf-8"
        )

        # Download original .fit ZIP for new activities
        for act in all_acts:
            gid = str(act.get("activityId") or "")
            if not gid or not gid.isdigit():
                continue
            fit_target = FIT_DIR / f"garmin_{gid}.fit"
            meta_target = FIT_DIR / f"garmin_{gid}.meta.json"
            if f"g_{gid}" in existing_ids or gid in existing_ids or gid in downloaded_ids or fit_target.exists():
                continue
            # Also skip if startTimeLocal + distance matches an existing Runalyze run? Handled in merge_garmin.py!
            emit(f"Downloading FIT for activity {gid} ({act.get('activityName', 'activity')})…")
            try:
                blob = _api_get(
                    client,
                    f"/download-service/files/activity/{gid}",
                    api_key,
                    bearer_box,
                    expect_bytes=True,
                )
                if blob:
                    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                        fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
                        if fit_names:
                            fit_target.write_bytes(zf.read(fit_names[0]))
                            meta_target.write_text(json.dumps(act, indent=2), encoding="utf-8")
                            downloaded_ids.add(gid)
                            counts["fit_downloaded"] += 1
            except Exception as exc:
                warn = f"fit {gid}: {exc}"
                counts["warnings"].append(warn)
                emit(f"[WARN] {warn}")
            time.sleep(0.35)

    downloaded_manifest_path.write_text(json.dumps(sorted(downloaded_ids), indent=2), encoding="utf-8")
    emit(f"Garmin pull done: {counts['activities_listed']} listed, {counts['fit_downloaded']} new FIT files.")
    return counts


def main() -> None:
    ap = argparse.ArgumentParser(description="Incremental sync from Garmin Connect Personal API v1")
    ap.add_argument("--days", type=int, default=None, help="Explicit lookback window (days); defaults to last_data_date - 2d")
    ap.add_argument("--test-auth", action="store_true", help="Only test key exchange and print token expiry")
    ap.add_argument("--api-key-file", type=Path, default=None, help="Optional custom path to Personal API key file")
    args = ap.parse_args()

    if args.test_auth:
        key, src = resolve_api_key(args.api_key_file)
        if not key:
            raise SystemExit("No Garmin Personal API key found (env GARMIN_PERSONAL_API_KEY or ~/.config/garmin/connect-personal-api-key).")
        tok = get_bearer_token(key, force_refresh=True)
        exp_ts = _decode_jwt_exp(tok)
        exp_str = datetime.fromtimestamp(exp_ts, tz=PHX_TZ).strftime("%Y-%m-%d %H:%M %Z")
        print(f"[OK] Authenticated via {src}. Bearer JWT valid until {exp_str}.")
        return

    res = sync_from_garmin(days=args.days, key_file=args.api_key_file)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
