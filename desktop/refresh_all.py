"""
Single-entry cross-platform refresh pipeline for Runlingo Desktop & Weekly Auto-Sync.

Runs sequentially:
  1. Ensure DuckDB views point to local machine parquet paths (portable across OS moves)
  2. Incremental Garmin Connect Personal API v1 pull (unless --skip-api)
  3. Atomic merge of new FIT + wellness data into data/silver/*.parquet
  4. Recompute physiology, ML & gamification models (analytics/models.py)
  5. Rebuild data/gold/studio_bundle.json (exports/build_web_data.py)
  6. Rebuild desktop/dist/parva_runalyze_studio.html (exports/rebuild_studio_html.py)
  7. Record sync metadata & history in data/gold/sync_state.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

STUDIO = Path(__file__).resolve().parent.parent
SILVER_DIR = STUDIO / "data" / "silver"
GOLD_DIR = STUDIO / "data" / "gold"
DB_PATH = GOLD_DIR / "parva.duckdb"
SYNC_STATE_PATH = GOLD_DIR / "sync_state.json"
SCHEDULE_LABEL = "Every Sunday 9:00 PM MST (America/Phoenix)"


def ensure_portable_duckdb_views() -> None:
    """Rebind DuckDB views to this computer's absolute silver parquet paths."""
    if not SILVER_DIR.is_dir():
        return
    GOLD_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(DB_PATH))
    try:
        for name in (
            "activities",
            "activity_streams",
            "health_daily",
            "naps",
            "weights",
            "races",
            "lactate_thresholds",
        ):
            p = SILVER_DIR / f"{name}.parquet"
            if p.is_file():
                safe_p = str(p.resolve()).replace("'", "''")
                con.execute(f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM read_parquet('{safe_p}')")
        con.execute(
            "CREATE OR REPLACE VIEW runs AS SELECT * FROM activities WHERE sport = 'Running' AND distance_km > 0"
        )
        con.execute(
            """
            CREATE OR REPLACE VIEW public_route_points AS
            SELECT activity_id, year, t_s, dist_km, hr, pace_s_km, gap_s_km, alt_m,
                   stamina, body_battery, perf_cond, lat, lon
            FROM activity_streams
            WHERE privacy_masked = FALSE AND lat IS NOT NULL AND lon IS NOT NULL
            """
        )
    finally:
        con.close()


def _load_state() -> dict[str, Any]:
    if SYNC_STATE_PATH.is_file():
        try:
            return json.loads(SYNC_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "last_synced_at": None,
        "last_data_date": "2026-12-27",
        "source": "runalyze_gdpr_seed",
        "status": "idle",
        "schedule": SCHEDULE_LABEL,
        "last_summary": {},
        "last_error": None,
        "history": [],
    }


def _save_state(state: dict[str, Any]) -> None:
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SYNC_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _run_py(rel_path: str, extra_args: list[str] | None = None) -> None:
    cmd = [sys.executable, str(STUDIO / rel_path)] + (extra_args or [])
    res = subprocess.run(cmd, cwd=str(STUDIO), capture_output=True, text=True)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "Unknown error").strip()
        raise RuntimeError(f"{rel_path} failed: {err[-400:]}")


def run_refresh(
    skip_api: bool = False,
    days: int | None = None,
    trigger: str = "manual",
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    def step(msg: str, pct: int) -> None:
        print(f"[{pct:3d}%] {msg}", flush=True)
        if progress_cb:
            progress_cb(msg, pct)

    state = _load_state()
    now_iso = datetime.now(timezone.utc).isoformat()
    merge_res: dict[str, Any] = {}
    pull_res: dict[str, Any] = {}

    try:
        step("Checking local DuckDB lakehouse views…", 8)
        ensure_portable_duckdb_views()

        if not skip_api:
            sys.path.insert(0, str(STUDIO / "coach_bot"))
            import garmin_sync

            step("Connecting to Garmin Connect Personal API…", 20)
            pull_res = garmin_sync.sync_from_garmin(
                days=days,
                progress_cb=lambda m: step(m, 38),
            )
            step("Merging new Garmin FIT & wellness data into lakehouse…", 58)
            sys.path.insert(0, str(STUDIO / "etl"))
            import merge_garmin

            merge_res = merge_garmin.merge_garmin_bronze()
            ensure_portable_duckdb_views()
        else:
            step("Skipping API pull — rebuilding from local lakehouse…", 45)

        step("Recomputing physiology, ML & gamification models…", 72)
        _run_py("analytics/models.py")

        step("Building updated Runlingo web bundle…", 85)
        _run_py("exports/build_web_data.py")

        step("Rebuilding Runlingo dashboard HTML…", 94)
        _run_py("exports/rebuild_studio_html.py")

        # Refresh last_data_date from DuckDB
        con = duckdb.connect(str(DB_PATH), read_only=True)
        try:
            max_act = con.execute("SELECT MAX(local_date) FROM activities").fetchone()[0]
            max_hl = con.execute("SELECT MAX(date) FROM health_daily").fetchone()[0]
            last_data_date = max(str(max_act or "2026-12-27"), str(max_hl or "2026-12-27"))
        finally:
            con.close()

        summary_txt = (
            f"+{merge_res.get('new_activities', 0)} runs/acts, "
            f"+{merge_res.get('new_sleep_days', 0)} sleep, "
            f"+{merge_res.get('new_hrv_days', 0)} HRV (thru {last_data_date})"
            if not skip_api
            else f"Rebuilt local snapshot (thru {last_data_date})"
        )
        state["last_synced_at"] = now_iso
        state["last_data_date"] = last_data_date
        state["source"] = "garmin_personal_api" if not skip_api else state.get("source", "local_rebuild")
        state["status"] = "ok"
        state["schedule"] = SCHEDULE_LABEL
        state["last_error"] = None
        state["last_summary"] = {"pull": pull_res, "merge": merge_res, "text": summary_txt, "trigger": trigger}
        hist = list(state.get("history") or [])
        hist.append({"at": now_iso, "ok": True, "trigger": trigger, "summary": summary_txt})
        state["history"] = hist[-20:]
        _save_state(state)

        step(f"Done! {summary_txt}", 100)
        return state

    except Exception as exc:
        err_msg = str(exc)
        state["status"] = "error"
        state["last_error"] = err_msg
        hist = list(state.get("history") or [])
        hist.append({"at": now_iso, "ok": False, "trigger": trigger, "summary": err_msg[:120]})
        state["history"] = hist[-20:]
        _save_state(state)
        raise


def main() -> None:
    ap = argparse.ArgumentParser(description="Refresh Runlingo from Garmin Personal API and rebuild dashboard")
    ap.add_argument("--skip-api", action="store_true", help="Skip Garmin network fetch and rebuild HTML from local DuckDB")
    ap.add_argument("--days", type=int, default=None, help="Explicit Garmin lookback days")
    ap.add_argument("--trigger", default="cli", help="Source label (cli, desktop_button, weekly_cron)")
    args = ap.parse_args()
    run_refresh(skip_api=args.skip_api, days=args.days, trigger=args.trigger)


if __name__ == "__main__":
    main()
