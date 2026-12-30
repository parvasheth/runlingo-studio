"""
Builds compact privacy-masked JSON payload (data/gold/studio_bundle.json)
for the flagship Runlingo interactive web app: parva_runalyze_studio.html

v2 additions:
  - `replays`: 11 playable race & PB replays (all 7 official Raceresult entries +
    2025-11-30 HM PB, 2025-05-18 outdoor 10K PB, 2025-11-16 34 km LR, 2026-10-25 shock HM)
  - `runs_compact`: all 480 runs (compact objects) for exact client-side year / timeframe filtering!
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

STUDIO = Path(__file__).resolve().parent.parent
DB = STUDIO / "data" / "gold" / "parva.duckdb"
MODELS = STUDIO / "data" / "gold" / "models_output.json"
SYNC_STATE = STUDIO / "data" / "gold" / "sync_state.json"
OUT = STUDIO / "data" / "gold" / "studio_bundle.json"

FEATURED_REPLAYS = [
    ("158447983", "Phoenix Marathon (Full)", "Marathon", "4:26:49", "Dec 13, 2025 · Wall at km 24 · BodyBattery 50→11"),
    ("157058875", "Half Marathon PB (W22)", "Half Marathon", "1:54:00", "Nov 30, 2025 · 3:52 faster & −21 bpm vs 2023!"),
    ("144937227", "Chandler HM (First HM)", "Half Marathon", "1:57:52", "Oct 22, 2023 · All-out @ 191 bpm avg / 203 max"),
    ("180006056", "10K Time Trial PR (TM)", "10K", "49:39", "May 26, 2026 · Official TT · 3d post Mem Day 10K"),
    ("144937528", "Fastest Outdoor 10K PB", "10K", "51:56", "May 18, 2025 · Outdoor Chandler · HR 182/194"),
    ("166481413", "Mesa 10K Race (Outdoor)", "10K", "52:42", "Feb 14, 2026 · Cool 9 °C · HR 183/197"),
    ("179568901", "Memorial Day 10K (Heat)", "10K", "54:51", "May 23, 2026 · Too hot & sunny — blew up >6 km"),
    ("174331296", "Chandler 5K PR (Outdoor)", "5K", "23:38", "Apr 15, 2026 · 4:42/km · Cool 11 °C · HR 182"),
    ("144937236", "Tempe 5K Race (2024)", "5K", "24:17", "Jan 1, 2024 · New Year's Day 5K · 8 °C"),
    ("155521514", "34 km Peak Long Run", "Long Run", "3:10:40", "Nov 16, 2025 · 5:36/km · Peak CTL 85.7!"),
    ("218824647", "Oct 2026 Shock HM", "Half Marathon", "2:21:46", "Oct 25, 2026 · Off 7.6 km/60d → HRV 46 / sleep 3.4h"),
]


def clean_val(v: Any):
    if v is None:
        return None
    if isinstance(v, (float, np.floating)):
        return None if (math.isnan(v) or math.isinf(v)) else round(float(v), 3)
    if isinstance(v, (int, np.integer)):
        return int(v)
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    return str(v)


def extract_replay(con: duckdb.DuckDBPyConnection, health: pd.DataFrame, aid: str, label: str, cat: str, official_time: str, tagline: str) -> dict[str, Any] | None:
    meta = con.execute("SELECT * FROM runs WHERE activity_id = ?", [aid]).fetchdf()
    if meta.empty:
        return None
    m = meta.iloc[0]
    df = con.execute(
        """
        SELECT t_s, dist_km, hr, pace_s_km, gap_s_km, alt_m, stamina, stamina_pot,
               body_battery, perf_cond, wrist_temp_c, cadence, gct_ms, lat, lon
        FROM activity_streams
        WHERE activity_id = ? AND t_s IS NOT NULL
        ORDER BY t_s
        """,
        [aid],
    ).df()
    if df.empty:
        return None

    target_pts = 110 if float(m["distance_km"]) >= 18 else 80
    step = max(1, len(df) // target_pts)
    pts = []
    for i in range(0, len(df), step):
        seg = df.iloc[i : i + step]
        if seg.empty:
            continue
        p_valid = seg["pace_s_km"].replace(0, np.nan)
        p_valid = p_valid[(p_valid > 150) & (p_valid < 1100)]
        p_med = p_valid.median() if not p_valid.empty else np.nan
        pts.append({
            "t": round(float(seg["t_s"].mean())),
            "d": round(float(seg["dist_km"].mean()), 2) if seg["dist_km"].notna().any() else None,
            "p": round(float(p_med), 1) if pd.notna(p_med) else None,
            "hr": round(float(seg["hr"].mean()), 1) if seg["hr"].notna().any() else None,
            "al": round(float(seg["alt_m"].mean()), 1) if seg["alt_m"].notna().any() else None,
            "st": round(float(seg["stamina"].mean()), 1) if seg["stamina"].notna().any() else None,
            "bb": round(float(seg["body_battery"].mean()), 1) if seg["body_battery"].notna().any() else None,
            "pc": round(float(seg["perf_cond"].mean()), 1) if seg["perf_cond"].notna().any() else None,
            "wt": round(float(seg["wrist_temp_c"].mean()), 1) if seg["wrist_temp_c"].notna().any() else None,
            "cd": round(float(seg["cadence"].mean() * 2), 1) if seg["cadence"].notna().any() else None,
            "gc": round(float(seg["gct_ms"].mean()), 1) if seg["gct_ms"].notna().any() else None,
            "la": round(float(seg["lat"].mean()), 4) if seg["lat"].notna().any() else None,
            "lo": round(float(seg["lon"].mean()), 4) if seg["lon"].notna().any() else None,
        })

    # Smart auto-detected chapter jumps!
    n = len(pts)
    valid_p = [(i, p["p"]) for i, p in enumerate(pts) if p["p"] is not None and i >= 2 and i < n - 1]
    fast_i = min(valid_p, key=lambda x: x[1])[0] if valid_p else int(n * 0.25)
    slow_i = max(valid_p, key=lambda x: x[1])[0] if valid_p else int(n * 0.6)
    valid_hr = [(i, p["hr"]) for i, p in enumerate(pts) if p["hr"] is not None]
    peak_hr_i = max(valid_hr, key=lambda x: x[1])[0] if valid_hr else n - 1
    chapters = [
        {"lbl": "🏁 Start", "idx": 0},
        {"lbl": f"⚡ Fastest ({round(pts[fast_i]['d'] or 0,1)}k)", "idx": fast_i},
        {"lbl": f"🧱 Toughest ({round(pts[slow_i]['d'] or 0,1)}k)", "idx": slow_i},
        {"lbl": f"🔥 Peak HR ({round(pts[peak_hr_i]['d'] or 0,1)}k)", "idx": peak_hr_i},
        {"lbl": "🚀 Finish", "idx": n - 1},
    ]

    # Pre-race morning context from health_daily
    hr_row = health[health["date"] == str(m["local_date"])]
    ctx = {}
    if not hr_row.empty:
        h = hr_row.iloc[0]
        ctx = {
            "sleep_h": clean_val(h["sleep_h"]),
            "hrv_ms": clean_val(h["hrv_ms"]),
            "rhr_bpm": clean_val(h["rhr_bpm"]),
            "tsb_am": clean_val(h["tsb_am"]),
            "ctl_am": clean_val(h["ctl_am"]),
        }

    return {
        "id": aid,
        "label": label,
        "cat": cat,
        "date": str(m["local_date"]),
        "env": str(m["environment"]),
        "dist_km": round(float(m["distance_km"]), 2),
        "dur_s": int(round(float(m["duration_s"]))),
        "official_time": official_time,
        "hr_avg": clean_val(m["hr_avg"]),
        "hr_max": clean_val(m["hr_max"]),
        "vo2max": clean_val(m["vo2max"]),
        "dec_p": clean_val(m["decoupling_pace"]),
        "temp_c": clean_val(m["weather_temp_c"]),
        "sweat_ml": clean_val(m["fit_sweat_ml"]),
        "notes": str(m["notes"] or ""),
        "tagline": tagline,
        "has_garmin_prop": bool(m["garmin_prop_available"]),
        "ctx": ctx,
        "chapters": chapters,
        "pts": pts,
    }


def build_bundle() -> dict[str, Any]:
    con = duckdb.connect(str(DB), read_only=True)
    health = con.execute("SELECT * FROM health_daily ORDER BY date").df()
    runs = con.execute("SELECT * FROM runs ORDER BY local_date").df()
    acts = con.execute("SELECT * FROM activities ORDER BY local_date").df()
    naps = con.execute("SELECT * FROM naps ORDER BY date").df()
    weights = con.execute("SELECT * FROM weights ORDER BY date").df()
    models = json.loads(MODELS.read_text())

    # 1. Daily calendar array
    daily = []
    for _, r in health.iterrows():
        daily.append({
            "d": str(r["date"]),
            "km": clean_val(r["run_km"]),
            "tr": round(float(r["trimp_day"])) if r["trimp_day"] else 0,
            "dm": round(float(r["dur_min_all"])) if r["dur_min_all"] else 0,
            "sl": round(float(r["sleep_h"]), 2) if pd.notna(r["sleep_h"]) else None,
            "bd": int(round(r["bed_min"])) if pd.notna(r["bed_min"]) else None,
            "wk": int(round(r["wake_min"])) if pd.notna(r["wake_min"]) else None,
            "rm": round(float(r["rem_pct"]), 1) if pd.notna(r["rem_pct"]) else None,
            "hv": round(float(r["hrv_ms"]), 1) if pd.notna(r["hrv_ms"]) else None,
            "rh": round(float(r["rhr_bpm"]), 0) if pd.notna(r["rhr_bpm"]) else None,
            "rz": round(float(r["resp_z"]), 2) if pd.notna(r["resp_z"]) else None,
            "ct": round(float(r["ctl"]), 1) if pd.notna(r["ctl"]) else 0,
            "at": round(float(r["atl"]), 1) if pd.notna(r["atl"]) else 0,
            "ts": round(float(r["tsb"]), 1) if pd.notna(r["tsb"]) else 0,
            "np": int(r["nap_count"]) if r["nap_count"] else 0,
            "l7": round(float(r["ln_rmssd_7d"]), 3) if pd.notna(r["ln_rmssd_7d"]) else None,
            "b60": round(float(r["ln_rmssd_60d_mean"]), 3) if pd.notna(r["ln_rmssd_60d_mean"]) else None,
            "rr": round(float(r["respirationRate"]), 1) if pd.notna(r["respirationRate"]) else None,
            "aw": round(float(r["awakeDuration"]), 0) if pd.notna(r["awakeDuration"]) else None,
        })

    # 2. All 480 runs compact (for live client-side year / timeframe filtering!)
    runs_compact = []
    for _, r in runs.iterrows():
        runs_compact.append({
            "d": str(r["local_date"]),
            "km": round(float(r["distance_km"]), 2),
            "s": int(round(float(r["duration_s"]))),
            "hr": round(float(r["hr_avg"]), 1) if pd.notna(r["hr_avg"]) else None,
            "hm": round(float(r["hr_max"]), 0) if pd.notna(r["hr_max"]) else None,
            "v": round(float(r["vo2max"]), 1) if pd.notna(r["vo2max"]) else None,
            "tr": round(float(r["trimp"]), 0),
            "env": "out" if r["environment"] == "outdoor" else "tm",
            "reg": str(r["region"]),
            "t": round(float(r["weather_temp_c"]), 1) if pd.notna(r["weather_temp_c"]) else None,
            "ef": round(float(r["ef_m_min_bpm"]), 3) if pd.notna(r["ef_m_min_bpm"]) else None,
            "dp": round(float(r["decoupling_pace"]), 1) if pd.notna(r["decoupling_pace"]) else None,
            "cd": round(float(r["cadence_spm"]), 1) if pd.notna(r["cadence_spm"]) else None,
            "gc": round(float(r["gct_ms"]), 1) if pd.notna(r["gct_ms"]) else None,
            "vo": round(float(r["vo_mm"]), 1) if pd.notna(r["vo_mm"]) else None,
            "vr": round(float(r["vr_pct"]), 2) if pd.notna(r["vr_pct"]) else None,
            "st": round(float(r["stride_cm"]), 1) if pd.notna(r["stride_cm"]) else None,
            "pw": round(float(r["power_w"]), 1) if pd.notna(r["power_w"]) else None,
            "zr": [round(float(r[f"z{i}_recal"]), 1) for i in range(1, 6)] if pd.notna(r["z1_recal"]) else None,
            "zo": [round(float(r[f"z{i}_orig"]), 1) for i in range(1, 6)] if pd.notna(r["z1_orig"]) else None,
            "ttl": str(r["title"])[:32],
        })

    # 3. Naps list
    nap_list = []
    for _, n in naps.iterrows():
        def to_m(t):
            h, m = map(int, str(t).split(":")[:2])
            return h * 60 + m
        nap_list.append({
            "d": str(n["date"]),
            "s": to_m(n["startTime"]),
            "e": to_m(n["endTime"]),
            "dur": int(round(float(n["duration"]))),
            "st": str(n["startTime"]),
            "et": str(n["endTime"]),
        })

    # 4. ALL 11 Race & PB Replays!
    replays = []
    for aid, label, cat, off_t, tag in FEATURED_REPLAYS:
        rep = extract_replay(con, health, aid, label, cat, off_t, tag)
        if rep:
            replays.append(rep)

    # 5. Biomechanics presets
    def bio_vec(sub: pd.DataFrame, label: str):
        return {
            "label": label,
            "cadence": round(float(sub["cadence_spm"].mean()), 1),
            "gct": round(float(sub["gct_ms"].mean()), 1),
            "vo": round(float(sub["vo_mm"].mean()), 1),
            "vr": round(float(sub["vr_pct"].mean()), 2),
            "stride": round(float(sub["stride_cm"].mean()), 1),
            "power": round(float(sub["power_w"].mean()), 1),
        }
    bio_presets = [
        bio_vec(runs[runs["local_date"] == "2026-04-15"], "5K PR (23:38)"),
        bio_vec(runs[runs["activity_id"] == "157058875"], "HM PB (1:54:00)"),
        bio_vec(runs[runs["title"].str.contains("Phoenix Marathon", na=False)], "Phoenix Marathon"),
        bio_vec(runs[runs["activity_id"] == "180006056"], "10K TT PR (49:39)"),
    ]

    # 6. Simplified Outdoor Route Silhouettes
    def get_city_lines(gh3: str, max_runs: int = 85):
        df = con.execute(
            """
            SELECT p.activity_id, p.lat, p.lon, r.distance_km, r.local_date, r.region
            FROM public_route_points p JOIN runs r USING (activity_id)
            WHERE r.start_gh3 = ?
            ORDER BY r.distance_km DESC, p.t_s
            """,
            [gh3],
        ).df()
        if df.empty:
            return []
        la_lo, la_hi = np.percentile(df["lat"], [1, 99])
        lo_lo, lo_hi = np.percentile(df["lon"], [1, 99])
        cos_l = math.cos(math.radians(float(df["lat"].mean())))
        sx = max(1e-5, (lo_hi - lo_lo) * cos_l)
        sy = max(1e-5, (la_hi - la_lo))
        sc = min(280 / sx, 220 / sy)
        ox = (300 - sx * sc) / 2
        oy = (240 - sy * sc) / 2
        out = []
        for aid, grp in list(df.groupby("activity_id"))[:max_runs]:
            if len(grp) < 10:
                continue
            st = max(1, len(grp) // 36)
            pts = grp.iloc[::st]
            arr = []
            for la, lo in zip(pts["lat"], pts["lon"]):
                if la_lo - 0.02 <= la <= la_hi + 0.02 and lo_lo - 0.02 <= lo <= lo_hi + 0.02:
                    arr.append([round(ox + (lo - lo_lo) * cos_l * sc, 1), round(oy + (la_hi - la) * sc, 1)])
            if len(arr) >= 4:
                out.append({"d": str(grp["local_date"].iloc[0]), "km": round(float(grp["distance_km"].iloc[0]), 1), "pts": arr})
        return out

    # World tour small-multiples thumbnails
    gallery_df = con.execute(
        """
        SELECT p.activity_id, p.lat, p.lon, r.local_date, r.distance_km, r.region, r.title, r.weather_temp_c
        FROM public_route_points p JOIN runs r USING (activity_id)
        WHERE r.distance_km >= 4.0
        ORDER BY r.local_date, p.t_s
        """
    ).df()
    chosen_ids = list(gallery_df[gallery_df["region"] != "Chandler / Phoenix, AZ"]["activity_id"].unique()[:12])
    top_ids = list(
        runs[(runs["environment"] == "outdoor") & (runs["distance_km"] >= 10)]
        .sort_values("distance_km", ascending=False)["activity_id"]
        .head(18)
    )
    for tid in top_ids:
        if tid not in chosen_ids:
            chosen_ids.append(tid)
    chosen_ids = chosen_ids[:24]
    gallery = []
    for aid in chosen_ids:
        grp = gallery_df[gallery_df["activity_id"] == aid]
        if len(grp) < 12:
            continue
        st = max(1, len(grp) // 32)
        pts = grp.iloc[::st]
        la_lo, la_hi = pts["lat"].min(), pts["lat"].max()
        lo_lo, lo_hi = pts["lon"].min(), pts["lon"].max()
        cos_l = math.cos(math.radians(float(pts["lat"].mean())))
        sx = max(1e-5, (lo_hi - lo_lo) * cos_l)
        sy = max(1e-5, (la_hi - la_lo))
        sc = min(64 / sx, 64 / sy)
        ox = (80 - sx * sc) / 2
        oy = (80 - sy * sc) / 2
        arr = [[round(ox + (lo - lo_lo) * cos_l * sc, 1), round(oy + (la_hi - la) * sc, 1)] for la, lo in zip(pts["lat"], pts["lon"])]
        gallery.append({
            "d": str(grp["local_date"].iloc[0]),
            "km": round(float(grp["distance_km"].iloc[0]), 1),
            "reg": str(grp["region"].iloc[0]),
            "t": round(float(grp["weather_temp_c"].iloc[0]), 0) if pd.notna(grp["weather_temp_c"].iloc[0]) else None,
            "ttl": str(grp["title"].iloc[0])[:28],
            "pts": arr,
        })

    # Races list
    races_list = [
        {"id": "144937227", "d": "2023-10-22", "name": "Chandler HM", "dist": 21.16, "t": 7072, "hr": 191, "env": "outdoor", "vo2": 37.4},
        {"id": "144937236", "d": "2024-01-01", "name": "Tempe 5K", "dist": 5.02, "t": 1457, "hr": 184, "env": "outdoor", "vo2": 47.3},
        {"id": "144937528", "d": "2025-05-18", "name": "Outdoor 10K PB", "dist": 10.02, "t": 3116, "hr": 182, "env": "outdoor", "vo2": 44.2},
        {"id": "157058875", "d": "2025-11-30", "name": "HM PB (Best)", "dist": 21.17, "t": 6840, "hr": 170, "env": "outdoor", "vo2": 46.7},
        {"id": "158447983", "d": "2025-12-13", "name": "Phoenix Marathon", "dist": 42.56, "t": 16009, "hr": 170, "env": "outdoor", "vo2": 38.7},
        {"id": "166481413", "d": "2026-02-14", "name": "Mesa 10K", "dist": 10.08, "t": 3162, "hr": 183, "env": "outdoor", "vo2": 43.3},
        {"id": "174331296", "d": "2026-04-15", "name": "Chandler 5K PR", "dist": 5.02, "t": 1418, "hr": 182, "env": "outdoor", "vo2": 49.7},
        {"id": "179568901", "d": "2026-05-23", "name": "Mem Day 10K", "dist": 10.00, "t": 3291, "hr": 180, "env": "outdoor", "vo2": 41.9},
        {"id": "180006056", "d": "2026-05-26", "name": "10K TT (TM PR)", "dist": 10.00, "t": 2979, "hr": 182, "env": "treadmill", "vo2": 46.5},
    ]

    last_data_date = max(
        str(acts["local_date"].max()) if not acts.empty else "2026-12-27",
        str(health["date"].max()) if not health.empty else "2026-12-27",
    )
    sync_meta = {
        "last_synced_at": None,
        "last_data_date": last_data_date,
        "source": "runalyze_gdpr_seed",
        "schedule": "Every Sunday 9:00 PM MST (America/Phoenix)",
        "last_summary": {},
        "history": [],
    }
    if SYNC_STATE.is_file():
        try:
            loaded = json.loads(SYNC_STATE.read_text(encoding="utf-8"))
            sync_meta.update(loaded)
            sync_meta["last_data_date"] = max(str(sync_meta.get("last_data_date") or last_data_date), last_data_date)
        except Exception:
            pass

    bundle = {
        "etl": json.loads((STUDIO / "data" / "gold" / "etl_summary.json").read_text()),
        "sync": sync_meta,
        "models": models,
        "daily": daily,
        "runs_compact": runs_compact,
        "naps": nap_list,
        "replays": replays,
        "bio_presets": bio_presets,
        "races": races_list,
        "weights": [{"d": str(r["date"]), "kg": round(float(r["weight_kg"]), 2)} for _, r in weights.iterrows()],
        "az_lines": get_city_lines("9tb", 85),
        "ie_lines": get_city_lines("gc7", 20),
        "gallery": gallery,
        "sports": acts["sport"].value_counts().head(8).to_dict(),
    }
    con.close()
    OUT.write_text(json.dumps(bundle, separators=(",", ":"), default=lambda o: round(float(o), 3) if hasattr(o, "__float__") else str(o)))
    print(f"Wrote {OUT} ({OUT.stat().st_size / 1024:.1f} KB) | replays={len(replays)} | runs_compact={len(runs_compact)} | thru={last_data_date}")
    return bundle


if __name__ == "__main__":
    build_bundle()
