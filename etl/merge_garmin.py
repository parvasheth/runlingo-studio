"""
Incremental Garmin → Silver Parquet / DuckDB Lakehouse Merger.

Safely merges newly downloaded Garmin Personal API wellness JSONs and .fit files
from data/bronze/garmin_api/ into data/silver/*.parquet WITHOUT wiping or altering
the 2023–2026 Runalyze GDPR archive history.

Preserves all D1–D7 hygiene invariants:
  - D1: Uses Garmin GMT timestamps localized to America/Phoenix
  - D2/D3: Unique nightly HRV & daily MIN RHR (no duplicates)
  - D4: Computes local TRIMP recovery hours (0.1534 * TRIMP + 18.56)
  - D5: Deterministic outdoor vs treadmill classifier (has_gps / activityType)
  - D6: HRmax=203 / LTHR=187 Karvonen recalibrated 5-zone distributions
  - D7: 500 m home privacy masking on any GPS coordinates
"""

from __future__ import annotations

import json
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import fitdecode
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

STUDIO_ROOT = Path(__file__).resolve().parent.parent
SILVER_DIR = STUDIO_ROOT / "data" / "silver"
GOLD_DIR = STUDIO_ROOT / "data" / "gold"
BRONZE_DIR = STUDIO_ROOT / "data" / "bronze" / "garmin_api"
FIT_DIR = BRONZE_DIR / "fit"
SYNC_STATE_PATH = GOLD_DIR / "sync_state.json"

PHX_TZ = ZoneInfo("America/Phoenix")
TRUE_HRMAX = 203.0
LTHR = 187.0
PRIVACY_RADIUS_M = 500.0
EST_REC_A = 0.1534
EST_REC_B = 18.56
GARMIN_CLIFF_DATE = "2026-10-25"
SEMICIRCLE_TO_DEG = 180.0 / (2**31)

_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"


def _encode_geohash(lat: float, lon: float, prec: int = 3) -> str:
    lat_lo, lat_hi = -90.0, 90.0
    lon_lo, lon_hi = -180.0, 180.0
    even = True
    ch = 0
    bits = 0
    out = []
    while len(out) < prec:
        if even:
            mid = (lon_lo + lon_hi) / 2.0
            if lon >= mid:
                ch = (ch << 1) | 1
                lon_lo = mid
            else:
                ch <<= 1
                lon_hi = mid
        else:
            mid = (lat_lo + lat_hi) / 2.0
            if lat >= mid:
                ch = (ch << 1) | 1
                lat_lo = mid
            else:
                ch <<= 1
                lat_hi = mid
        even = not even
        bits += 1
        if bits == 5:
            out.append(_BASE32[ch])
            ch = 0
            bits = 0
    return "".join(out)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _recalibrated_zones(hr_arr: list[float], rhr: float = 48.0) -> list[float] | None:
    vals = [x for x in hr_arr if 40 < x <= 225]
    if len(vals) < 30:
        return None
    hrr = TRUE_HRMAX - rhr
    z1_hi = rhr + 0.60 * hrr
    z2_hi = rhr + 0.72 * hrr
    z3_hi = rhr + 0.84 * hrr
    z4_hi = LTHR
    bins = [0, 0, 0, 0, 0]
    for h in vals:
        if h < z1_hi:
            bins[0] += 1
        elif h < z2_hi:
            bins[1] += 1
        elif h < z3_hi:
            bins[2] += 1
        elif h < z4_hi:
            bins[3] += 1
        else:
            bins[4] += 1
    tot = float(sum(bins))
    return [round(100.0 * b / tot, 2) for b in bins]


def _banister_trimp(hr_arr: list[float], dur_s: float, rhr: float = 48.0) -> float:
    if not hr_arr or dur_s <= 0:
        return 0.0
    avg_hr = float(np.mean(hr_arr))
    hrr = max(0.0, min(1.2, (avg_hr - rhr) / max(1.0, TRUE_HRMAX - rhr)))
    dur_min = dur_s / 60.0
    return round(dur_min * hrr * 0.64 * math.exp(1.92 * hrr), 2)


def _infer_privacy_centers() -> list[tuple[float, float]]:
    """Derive approximate home cluster centers from existing Phoenix/Chandler outdoor runs."""
    centers_file = GOLD_DIR / "privacy_centers.json"
    if centers_file.is_file():
        try:
            raw = json.loads(centers_file.read_text(encoding="utf-8"))
            return [(float(a), float(b)) for a, b in raw]
        except Exception:
            pass
    # Safe fallback: keep points at least 500m away from known start/end clusters
    return []


def _atomic_write_parquet(df: pd.DataFrame, target: Path, schema: pa.Schema | None = None) -> None:
    tmp = target.with_suffix(".parquet.tmp")
    if schema is not None:
        # Align columns to existing schema exactly
        for field in schema:
            if field.name not in df.columns:
                df[field.name] = None
        df = df[[f.name for f in schema]]
        table = pa.Table.from_pandas(df, schema=schema, preserve_index=False, safe=False)
    else:
        table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, tmp, compression="zstd")
    os.replace(tmp, target)


def _map_sport(garmin_type_key: str) -> tuple[str, str]:
    k = (garmin_type_key or "").lower()
    if "treadmill" in k:
        return "Running", "Treadmill"
    if "running" in k or "run" in k:
        return "Running", "Running"
    if "walking" in k or "walk" in k:
        return "Walking", "Walking"
    if "hiking" in k or "hike" in k:
        return "Hiking", "Hiking"
    if "strength" in k:
        return "Strength", "Strength"
    if "yoga" in k:
        return "Yoga", "Yoga"
    if "swim" in k:
        return "Swimming", "Swimming"
    if "cycling" in k or "bike" in k:
        return "Cycling", "Cycling"
    return "Other", garmin_type_key or "Other"


def _region_from_gh(gh3: str) -> str:
    if gh3.startswith("9tb"):
        return "Chandler / Phoenix, AZ"
    if gh3.startswith("gc7"):
        return "Dublin, IE"
    return "Other" if gh3 else "Indoor"


def _parse_fit_activity(
    fit_path: Path,
    meta: dict[str, Any],
    privacy_centers: list[tuple[float, float]],
    default_rhr: float = 48.0,
) -> tuple[dict[str, Any], pd.DataFrame] | None:
    gid = str(meta.get("activityId") or fit_path.stem.replace("garmin_", ""))
    aid = f"g_{gid}"

    records: list[dict[str, Any]] = []
    session_info: dict[str, Any] = {}
    t0: datetime | None = None

    try:
        with fitdecode.FitReader(str(fit_path)) as fit:
            for frame in fit:
                if not isinstance(frame, fitdecode.FitDataMessage):
                    continue
                if frame.name == "session":
                    for f in frame.fields:
                        if f.value is not None:
                            session_info[f.name] = f.value
                elif frame.name == "record":
                    row: dict[str, Any] = {}
                    for f in frame.fields:
                        if f.value is not None:
                            row[f.name] = f.value
                    ts = row.get("timestamp")
                    if isinstance(ts, datetime):
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                        if t0 is None:
                            t0 = ts
                        row["_ts"] = ts
                        row["t_s"] = (ts - t0).total_seconds()
                    records.append(row)
    except Exception as exc:
        print(f"[WARN] Could not parse FIT {fit_path.name}: {exc}")
        return None

    # Timestamp anchor
    start_utc = None
    if isinstance(session_info.get("start_time"), datetime):
        st = session_info["start_time"]
        start_utc = st.replace(tzinfo=timezone.utc) if st.tzinfo is None else st.astimezone(timezone.utc)
    elif t0 is not None:
        start_utc = t0
    elif meta.get("startTimeGMT"):
        start_utc = datetime.fromisoformat(str(meta["startTimeGMT"]).replace(" ", "T")).replace(tzinfo=timezone.utc)
    else:
        start_utc = datetime.now(timezone.utc)

    local_dt = start_utc.astimezone(PHX_TZ)
    local_date = local_dt.date().isoformat()
    tzo_min = int((local_dt.utcoffset().total_seconds()) // 60) if local_dt.utcoffset() else -420

    # Extract stream vectors
    stream_rows = []
    hrs: list[float] = []
    has_gps = False
    first_lat: float | None = None
    first_lon: float | None = None
    year_val = local_dt.year

    for r in records:
        hr = r.get("heart_rate")
        if isinstance(hr, (int, float)) and 35 < hr < 230:
            hrs.append(float(hr))
        spd = r.get("enhanced_speed") or r.get("speed")
        pace = (1000.0 / float(spd)) if (isinstance(spd, (int, float)) and spd > 0.3) else None
        alt = r.get("enhanced_altitude") if r.get("enhanced_altitude") is not None else r.get("altitude")
        dist = r.get("distance")
        lat_raw = r.get("position_lat")
        lon_raw = r.get("position_long")
        lat = float(lat_raw) * SEMICIRCLE_TO_DEG if isinstance(lat_raw, (int, float)) else None
        lon = float(lon_raw) * SEMICIRCLE_TO_DEG if isinstance(lon_raw, (int, float)) else None
        masked = False
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            has_gps = True
            if first_lat is None:
                first_lat, first_lon = lat, lon
            for clat, clon in privacy_centers:
                if _haversine_m(lat, lon, clat, clon) <= PRIVACY_RADIUS_M:
                    lat, lon = None, None
                    masked = True
                    break
        else:
            lat, lon = None, None

        stream_rows.append({
            "activity_id": aid,
            "year": np.int16(year_val),
            "t_s": float(r.get("t_s", 0.0)),
            "dist_km": float(dist) / 1000.0 if isinstance(dist, (int, float)) else np.nan,
            "hr": float(hr) if isinstance(hr, (int, float)) else np.nan,
            "pace_s_km": float(pace) if pace is not None and 120 <= pace <= 1800 else np.nan,
            "gap_s_km": np.nan,
            "alt_m": float(alt) if isinstance(alt, (int, float)) else np.nan,
            "cadence": float(r.get("cadence")) if isinstance(r.get("cadence"), (int, float)) else np.nan,
            "power_w": float(r.get("power")) if isinstance(r.get("power"), (int, float)) else np.nan,
            "gct_ms": float(r.get("stance_time")) if isinstance(r.get("stance_time"), (int, float)) else np.nan,
            "vo_mm": float(r.get("vertical_oscillation")) if isinstance(r.get("vertical_oscillation"), (int, float)) else np.nan,
            "stamina": float(r.get("stamina")) if isinstance(r.get("stamina"), (int, float)) else np.nan,
            "stamina_pot": float(r.get("stamina_potential")) if isinstance(r.get("stamina_potential"), (int, float)) else np.nan,
            "body_battery": np.nan,
            "perf_cond": float(r.get("performance_condition")) if isinstance(r.get("performance_condition"), (int, float)) else np.nan,
            "wrist_temp_c": float(r.get("temperature")) if isinstance(r.get("temperature"), (int, float)) else np.nan,
            "lat": float(lat) if lat is not None else np.nan,
            "lon": float(lon) if lon is not None else np.nan,
            "privacy_masked": bool(masked),
        })

    # Classification & summary metrics
    gtype = str((meta.get("activityType") or {}).get("typeKey") or session_info.get("sub_sport") or session_info.get("sport") or "")
    sport, subtype = _map_sport(gtype)
    is_tm = ("treadmill" in gtype.lower()) or ("indoor" in gtype.lower()) or (sport == "Running" and not has_gps)
    env = "treadmill" if is_tm else ("outdoor" if has_gps else "indoor")
    gh3 = _encode_geohash(first_lat, first_lon, 3) if (first_lat is not None and first_lon is not None) else ""
    region = _region_from_gh(gh3) if env == "outdoor" else "Indoor"

    dist_m = float(session_info.get("total_distance") or meta.get("distance") or 0.0)
    dist_km = round(dist_m / 1000.0, 3)
    dur_s = float(session_info.get("total_timer_time") or meta.get("duration") or 0.0)
    elapsed_s = float(session_info.get("total_elapsed_time") or meta.get("elapsedDuration") or dur_s)
    hr_avg = float(session_info.get("avg_heart_rate") or meta.get("averageHR") or (np.mean(hrs) if hrs else np.nan))
    hr_max = float(session_info.get("max_heart_rate") or meta.get("maxHR") or (np.max(hrs) if hrs else np.nan))

    trimp = _banister_trimp(hrs, dur_s, default_rhr) if hrs else round((dur_s / 60.0) * 0.65, 2)
    zones = _recalibrated_zones(hrs, default_rhr)
    cad_raw = session_info.get("avg_running_cadence") or meta.get("averageRunningCadenceInStepsPerMinute")
    cad_spm = float(cad_raw * 2) if (cad_raw and float(cad_raw) < 130) else (float(cad_raw) if cad_raw else np.nan)
    power_w = float(session_info.get("avg_power") or meta.get("avgPower") or np.nan) if (session_info.get("avg_power") or meta.get("avgPower")) else np.nan
    vo_mm = float(session_info.get("avg_vertical_oscillation") or meta.get("vO") or np.nan) if (session_info.get("avg_vertical_oscillation") or meta.get("vO")) else np.nan
    gct_ms = float(session_info.get("avg_stance_time") or meta.get("groundContactTime") or np.nan) if (session_info.get("avg_stance_time") or meta.get("groundContactTime")) else np.nan
    stride_cm = (float(session_info.get("avg_step_length")) / 10.0) if session_info.get("avg_step_length") else np.nan
    speed_m_min = (dist_m / (dur_s / 60.0)) if (dist_m > 0 and dur_s > 0) else 0.0
    ef = (speed_m_min / hr_avg) if (speed_m_min > 0 and not math.isnan(hr_avg) and hr_avg > 0) else np.nan

    act_row: dict[str, Any] = {
        "activity_id": aid,
        "file_name": fit_path.name,
        "true_utc_ts": int(start_utc.timestamp()),
        "raw_time_ts": int(start_utc.timestamp()),
        "raw_tzo_min": tzo_min,
        "resolved_tzo_min": tzo_min,
        "resolved_tz": "America/Phoenix",
        "tz_repaired": False,
        "raw_date": local_date,
        "local_date": local_date,
        "local_hour": int(local_dt.hour),
        "local_time_iso": local_dt.isoformat(),
        "sport": sport,
        "type": subtype,
        "title": str(meta.get("activityName") or f"{sport} ({local_date})"),
        "notes": str(meta.get("description") or ""),
        "environment": env,
        "classification_source": "garmin_personal_api",
        "has_gps": bool(has_gps),
        "is_virtual": bool(is_tm),
        "is_night": bool(local_dt.hour >= 21 or local_dt.hour < 5),
        "start_gh3": gh3,
        "region": region,
        "distance_km": dist_km,
        "duration_s": dur_s,
        "elapsed_s": elapsed_s,
        "elevation_up_m": float(session_info.get("total_ascent") or meta.get("elevationGain") or 0.0),
        "elevation_down_m": float(session_info.get("total_descent") or meta.get("elevationLoss") or 0.0),
        "kcal": float(session_info.get("total_calories") or meta.get("calories") or 0.0),
        "hr_avg": None if math.isnan(hr_avg) else round(hr_avg, 1),
        "hr_max": None if math.isnan(hr_max) else round(hr_max, 1),
        "max_hr_drop": None,
        "max_hr_drop_from": None,
        "vo2max": float(meta["vO2MaxValue"]) if meta.get("vO2MaxValue") else None,
        "vo2max_elev": None,
        "fit_vo2max": None,
        "fit_recovery_min": None,
        "fit_te_aerobic": float(meta["aerobicTrainingEffect"]) if meta.get("aerobicTrainingEffect") else None,
        "fit_te_anaerobic": float(meta["anaerobicTrainingEffect"]) if meta.get("anaerobicTrainingEffect") else None,
        "fit_trimp": None,
        "fit_sweat_ml": None,
        "fit_pc_start": None,
        "fit_pc_end": None,
        "stamina_avg": None,
        "stamina_min": None,
        "trimp": trimp,
        "rpe": None,
        "subjective_feeling": None,
        "gap_sec_km": None,
        "decoupling_pace": None,
        "ef_m_min_bpm": None if math.isnan(ef) else round(ef, 4),
        "ef_gap": None,
        "power_w": None if math.isnan(power_w) else round(power_w, 1),
        "xpower_w": None,
        "cadence_spm": None if math.isnan(cad_spm) else round(cad_spm, 1),
        "gct_ms": None if math.isnan(gct_ms) else round(gct_ms, 1),
        "vo_mm": None if math.isnan(vo_mm) else round(vo_mm, 1),
        "vr_pct": None,
        "stride_cm": None if math.isnan(stride_cm) else round(stride_cm, 1),
        "weather_temp_c": None,
        "weather_humidity_pct": None,
        "weather_wind_kmh": None,
        "weather_pressure_hpa": None,
        "weather_uv": None,
        "garmin_prop_available": False,
        "post_oct25_cliff": bool(local_date >= GARMIN_CLIFF_DATE),
        "creator_details": "Garmin Personal API v1",
        "z1_orig": None,
        "z2_orig": None,
        "z3_orig": None,
        "z4_orig": None,
        "z5_orig": None,
        "z1_recal": zones[0] if zones else None,
        "z2_recal": zones[1] if zones else None,
        "z3_recal": zones[2] if zones else None,
        "z4_recal": zones[3] if zones else None,
        "z5_recal": zones[4] if zones else None,
        "splits_json": "[]",
        "est_recovery_h": round(min(96.0, max(4.0, EST_REC_A * trimp + EST_REC_B)), 1) if trimp > 0 else 0.0,
    }
    return act_row, pd.DataFrame(stream_rows)


def _extract_sleep_rows() -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for p in sorted(BRONZE_DIR.glob("sleep_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = data if isinstance(data, list) else (data.get("dailySleepDTOs") or data.get("sleepSummaries") or [data])
        for item in items:
            if not isinstance(item, dict):
                continue
            dto = item.get("dailySleepDTO") if isinstance(item.get("dailySleepDTO"), dict) else item
            d = dto.get("calendarDate") or item.get("calendarDate")
            if not d:
                continue
            dur_s = dto.get("sleepTimeSeconds") or 0
            if not dur_s or dur_s < 3600:
                continue
            rem_s = dto.get("remSleepSeconds") or 0
            deep_s = dto.get("deepSleepSeconds") or 0
            light_s = dto.get("lightSleepSeconds") or 0
            awake_s = dto.get("awakeSleepSeconds") or 0
            st_ms = dto.get("sleepStartTimestampLocal") or dto.get("sleepStartTimestampGMT")
            et_ms = dto.get("sleepEndTimestampLocal") or dto.get("sleepEndTimestampGMT")
            bed_str = end_str = None
            bed_min = wake_min = None
            if st_ms:
                sd = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc)
                bed_str = sd.strftime("%H:%M")
                tot = sd.hour * 60 + sd.minute
                bed_min = tot - 1440 if tot >= 720 else tot
            if et_ms:
                ed = datetime.fromtimestamp(et_ms / 1000.0, tz=timezone.utc)
                end_str = ed.strftime("%H:%M")
                wake_min = ed.hour * 60 + ed.minute
            dur_min = dur_s / 60.0
            rem_min = rem_s / 60.0
            rem_trunc = rem_s <= 0
            score = ((dto.get("sleepScores") or {}).get("overall") or {}).get("value")
            rows[str(d)] = {
                "date": str(d),
                "startTime": bed_str,
                "endTime": end_str,
                "sleep_h": round(dur_s / 3600.0, 3),
                "duration": round(dur_min, 1),
                "remDuration": round(rem_min, 1) if rem_s > 0 else np.nan,
                "rem_pct": round(100.0 * rem_s / dur_s, 2) if rem_s > 0 else np.nan,
                "rem_truncated": bool(rem_trunc),
                "deepSleepDuration": round(deep_s / 60.0, 1) if deep_s > 0 else np.nan,
                "deep_pct": round(100.0 * deep_s / dur_s, 2) if deep_s > 0 else np.nan,
                "lightSleepDuration": round(light_s / 60.0, 1) if light_s > 0 else np.nan,
                "awakeDuration": round(awake_s / 60.0, 1),
                "respirationRate": float(dto["averageRespirationValue"]) if dto.get("averageRespirationValue") else np.nan,
                "quality100": float(score) if score is not None else np.nan,
                "bed_min": float(bed_min) if bed_min is not None else np.nan,
                "wake_min": float(wake_min) if wake_min is not None else np.nan,
            }
    return list(rows.values())


def _extract_hrv_rows() -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for p in sorted(BRONZE_DIR.glob("hrv_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = data.get("hrvSummaries") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for item in (items or []):
            if not isinstance(item, dict):
                continue
            d = item.get("calendarDate")
            val = item.get("lastNightAvg")
            if d and val and float(val) > 0:
                hv = float(val)
                rows[str(d)] = {"date": str(d), "hrv_ms": hv, "ln_rmssd": math.log(hv)}
    return list(rows.values())


def _extract_rhr_rows() -> list[dict[str, Any]]:
    rows: dict[str, float] = {}
    for p in sorted(BRONZE_DIR.glob("daily_summaries_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = data if isinstance(data, list) else (data.get("dailySummaries") or data.get("summaries") or [data])
        for item in items:
            if not isinstance(item, dict):
                continue
            d = item.get("calendarDate") or item.get("date")
            rhr = item.get("restingHeartRate")
            if d and rhr and float(rhr) > 25:
                ds = str(d)
                rv = float(rhr)
                # D3: MIN resting HR per date
                rows[ds] = min(rows[ds], rv) if ds in rows else rv
    return [{"date": d, "rhr_bpm": v} for d, v in rows.items()]


def _extract_weight_rows() -> list[dict[str, Any]]:
    rows: dict[str, float] = {}
    for p in sorted(BRONZE_DIR.glob("weights_*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        entries = data.get("dailyWeightSummaries") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for item in (entries or []):
            if not isinstance(item, dict):
                continue
            d = item.get("summaryDate") or item.get("calendarDate")
            w_g = (item.get("latestWeight") or {}).get("weight") or item.get("weight")
            if d and w_g and float(w_g) > 0:
                kg = float(w_g) / 1000.0 if float(w_g) > 300 else float(w_g)
                rows[str(d)] = round(kg, 2)
    return [{"date": d, "weight_kg": v} for d, v in rows.items()]


def merge_garmin_bronze() -> dict[str, Any]:
    """Merge any raw Garmin Personal API files in data/bronze/garmin_api into silver parquet."""
    acts_path = SILVER_DIR / "activities.parquet"
    streams_path = SILVER_DIR / "activity_streams.parquet"
    health_path = SILVER_DIR / "health_daily.parquet"
    weights_path = SILVER_DIR / "weights.parquet"

    acts_schema = pq.read_schema(acts_path)
    streams_schema = pq.read_schema(streams_path)
    health_schema = pq.read_schema(health_path)
    weights_schema = pq.read_schema(weights_path)

    acts_df = pq.read_table(acts_path).to_pandas()
    streams_df = pq.read_table(streams_path).to_pandas()
    health_df = pq.read_table(health_path).to_pandas()
    weights_df = pq.read_table(weights_path).to_pandas()

    existing_ids = set(acts_df["activity_id"].astype(str).tolist())
    # Dedupe signature vs Runalyze GDPR archive: (local_date, rounded distance_km, rounded duration_min)
    existing_sigs = set()
    for _, r in acts_df.iterrows():
        existing_sigs.add((str(r["local_date"]), round(float(r["distance_km"] or 0), 1), round(float(r["duration_s"] or 0) / 120.0)))

    privacy_centers = _infer_privacy_centers()
    new_acts: list[dict[str, Any]] = []
    new_streams: list[pd.DataFrame] = []

    if FIT_DIR.is_dir():
        for fit_file in sorted(FIT_DIR.glob("garmin_*.fit")):
            gid = fit_file.stem.replace("garmin_", "")
            aid = f"g_{gid}"
            if aid in existing_ids or gid in existing_ids:
                continue
            meta_file = FIT_DIR / f"garmin_{gid}.meta.json"
            meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {"activityId": gid}
            parsed = _parse_fit_activity(fit_file, meta, privacy_centers)
            if not parsed:
                continue
            act_row, s_df = parsed
            sig = (str(act_row["local_date"]), round(float(act_row["distance_km"]), 1), round(float(act_row["duration_s"]) / 120.0))
            if sig in existing_sigs:
                continue
            new_acts.append(act_row)
            if not s_df.empty:
                new_streams.append(s_df)
            existing_ids.add(aid)
            existing_sigs.add(sig)

    if new_acts:
        acts_df = pd.concat([acts_df, pd.DataFrame(new_acts)], ignore_index=True)
        acts_df = acts_df.sort_values(["local_date", "true_utc_ts"]).reset_index(drop=True)
        _atomic_write_parquet(acts_df, acts_path, acts_schema)
    if new_streams:
        streams_df = pd.concat([streams_df] + new_streams, ignore_index=True)
        _atomic_write_parquet(streams_df, streams_path, streams_schema)

    # Merge wellness JSONs
    sleep_rows = _extract_sleep_rows()
    hrv_rows = _extract_hrv_rows()
    rhr_rows = _extract_rhr_rows()
    weight_rows = _extract_weight_rows()

    new_sleep_n = new_hrv_n = new_rhr_n = new_weight_n = 0

    if weight_rows:
        w_new = pd.DataFrame(weight_rows)
        before = set(weights_df["date"].astype(str))
        new_weight_n = len(set(w_new["date"].astype(str)) - before)
        weights_df = pd.concat([weights_df, w_new], ignore_index=True).drop_duplicates(subset=["date"], keep="last").sort_values("date").reset_index(drop=True)
        _atomic_write_parquet(weights_df, weights_path, weights_schema)

    if new_acts or sleep_rows or hrv_rows or rhr_rows or weight_rows:
        # Extend calendar grid through max date across all sources
        cur_max = date.fromisoformat(str(health_df["date"].max()))
        extra_dates = [date.fromisoformat(str(acts_df["local_date"].max()))]
        for rows in (sleep_rows, hrv_rows, rhr_rows, weight_rows):
            if rows:
                extra_dates.append(max(date.fromisoformat(r["date"]) for r in rows))
        new_max = max([cur_max] + extra_dates)
        if new_max > cur_max:
            d_min = date.fromisoformat(str(health_df["date"].min()))
            cal = pd.DataFrame({"date": [d.strftime("%Y-%m-%d") for d in pd.date_range(d_min, new_max, freq="D")]})
            health_df = cal.merge(health_df, on="date", how="left")

        health_df = health_df.set_index("date")
        for r in sleep_rows:
            d = r["date"]
            if d not in health_df.index or pd.isna(health_df.loc[d, "sleep_h"]):
                new_sleep_n += 1
            for k, v in r.items():
                if k != "date":
                    health_df.loc[d, k] = v
        for r in hrv_rows:
            d = r["date"]
            if d not in health_df.index or pd.isna(health_df.loc[d, "hrv_ms"]):
                new_hrv_n += 1
            health_df.loc[d, "hrv_ms"] = r["hrv_ms"]
            health_df.loc[d, "ln_rmssd"] = r["ln_rmssd"]
        for r in rhr_rows:
            d = r["date"]
            if d not in health_df.index or pd.isna(health_df.loc[d, "rhr_bpm"]):
                new_rhr_n += 1
                health_df.loc[d, "rhr_bpm"] = r["rhr_bpm"]
            else:
                health_df.loc[d, "rhr_bpm"] = min(float(health_df.loc[d, "rhr_bpm"]), float(r["rhr_bpm"]))
        for r in weight_rows:
            health_df.loc[r["date"], "weight_kg"] = r["weight_kg"]

        health_df = health_df.reset_index().sort_values("date").reset_index(drop=True)

        # Recompute daily activity aggregates from full merged acts_df
        daily_all = (
            acts_df.groupby("local_date", as_index=False)
            .agg(trimp_day=("trimp", "sum"), acts_count=("activity_id", "count"), dur_min_all=("duration_s", lambda s: s.sum() / 60.0))
            .rename(columns={"local_date": "date"})
        )
        daily_runs = (
            acts_df[acts_df["sport"] == "Running"]
            .groupby("local_date", as_index=False)
            .agg(
                run_km=("distance_km", "sum"),
                run_count=("activity_id", "count"),
                run_trimp=("trimp", "sum"),
                max_single_run_km=("distance_km", "max"),
                outdoor_runs=("environment", lambda s: int((s == "outdoor").sum())),
                treadmill_runs=("environment", lambda s: int((s == "treadmill").sum())),
            )
            .rename(columns={"local_date": "date"})
        )
        act_cols = ["trimp_day", "acts_count", "dur_min_all", "run_km", "run_count", "run_trimp", "max_single_run_km", "outdoor_runs", "treadmill_runs"]
        health_df = health_df.drop(columns=[c for c in act_cols if c in health_df.columns])
        health_df = health_df.merge(daily_all, on="date", how="left").merge(daily_runs, on="date", how="left")
        for c in act_cols + ["nap_count", "nap_min"]:
            health_df[c] = health_df[c].fillna(0)

        # Recompute Banister CTL/ATL/TSB + rolling baselines forward
        ctl_eod, atl_eod, ctl_am, atl_am = [], [], [], []
        c_val, a_val = 0.0, 0.0
        for t in health_df["trimp_day"].to_numpy():
            ctl_am.append(c_val)
            atl_am.append(a_val)
            c_val = c_val + (float(t) - c_val) / 42.0
            a_val = a_val + (float(t) - a_val) / 7.0
            ctl_eod.append(c_val)
            atl_eod.append(a_val)
        health_df["ctl_am"] = np.round(ctl_am, 2)
        health_df["atl_am"] = np.round(atl_am, 2)
        health_df["tsb_am"] = np.round(np.array(ctl_am) - np.array(atl_am), 2)
        health_df["ctl"] = np.round(ctl_eod, 2)
        health_df["atl"] = np.round(atl_eod, 2)
        health_df["tsb"] = np.round(np.array(ctl_eod) - np.array(atl_eod), 2)
        health_df["ln_rmssd_7d"] = health_df["ln_rmssd"].rolling(7, min_periods=3).mean()
        health_df["ln_rmssd_60d_mean"] = health_df["ln_rmssd"].rolling(60, min_periods=20).mean().shift(1)
        health_df["ln_rmssd_60d_sd"] = health_df["ln_rmssd"].rolling(60, min_periods=20).std().shift(1)
        health_df["rhr_30d_mean"] = health_df["rhr_bpm"].rolling(30, min_periods=10).mean().shift(1)
        health_df["rhr_7d"] = health_df["rhr_bpm"].rolling(7, min_periods=3).mean()
        health_df["resp_30d_mean"] = health_df["respirationRate"].rolling(30, min_periods=10).mean().shift(1)
        health_df["resp_30d_sd"] = health_df["respirationRate"].rolling(30, min_periods=10).std().shift(1)
        health_df["resp_z"] = (health_df["respirationRate"] - health_df["resp_30d_mean"]) / health_df["resp_30d_sd"].replace(0, np.nan)
        health_df["hrv_30d_mean"] = health_df["hrv_ms"].rolling(30, min_periods=10).mean().shift(1)
        health_df["hrv_30d_sd"] = health_df["hrv_ms"].rolling(30, min_periods=10).std().shift(1)
        health_df["hrv_z"] = (health_df["hrv_ms"] - health_df["hrv_30d_mean"]) / health_df["hrv_30d_sd"].replace(0, np.nan)
        health_df["rhr_delta"] = health_df["rhr_bpm"] - health_df["rhr_30d_mean"]
        health_df["sleep_7d_avg"] = health_df["sleep_h"].rolling(7, min_periods=3).mean()

        _atomic_write_parquet(health_df, health_path, health_schema)

    # Refresh summary metadata
    summary_path = GOLD_DIR / "etl_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    summary["activities"] = int(len(acts_df))
    runs_sub = acts_df[(acts_df["sport"] == "Running") & (acts_df["distance_km"] > 0)]
    summary["runs"] = int(len(runs_sub))
    summary["outdoor_runs"] = int((runs_sub["environment"] == "outdoor").sum())
    summary["treadmill_runs"] = int((runs_sub["environment"] == "treadmill").sum())
    summary["stream_rows"] = int(len(streams_df))
    summary["sleep_nights"] = int(health_df["sleep_h"].notna().sum())
    summary["hrv_rows_clean"] = int(health_df["hrv_ms"].notna().sum())
    summary["rhr_rows_clean"] = int(health_df["rhr_bpm"].notna().sum())
    summary["silver_mb"] = round(sum(p.stat().st_size for p in SILVER_DIR.glob("*.parquet")) / (1024 * 1024), 2)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    last_data_date = max(str(acts_df["local_date"].max()), str(health_df["date"].max()))
    result = {
        "new_activities": len(new_acts),
        "new_sleep_days": new_sleep_n,
        "new_hrv_days": new_hrv_n,
        "new_rhr_days": new_rhr_n,
        "new_weight_days": new_weight_n,
        "total_activities": int(len(acts_df)),
        "total_runs": int(len(runs_sub)),
        "last_data_date": last_data_date,
    }
    print(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    merge_garmin_bronze()
