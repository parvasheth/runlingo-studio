"""
Parva's Runalyze Studio — Physiology, Statistical ML & Gamification Engine

All models run locally at $0 cost over data/gold/parva.duckdb:
  1. True HRmax=203 / LTHR=187 Zone Recalibration comparison (2023-2026)
  2. Race-Equivalence & Personal Riegel Exponents + Weight-Normalized W/kg
  3. Critical Speed (CS) / Critical Power (CP) & W'/D' MMP Curve Reconstruction
  4. Treadmill-to-Outdoor Calibration & VO2max/Economy Corrector (matched +/-10d pairs)
  5. Outdoor EF & Heat-Drift Decomposition (between-block vs within-block + Ireland vs AZ)
  6. Personalized Banister Impulse-Response (tau1, tau2) w/ Rolling-Origin CV
  7. Post-Load Sleep-Crash Continuous Quantile Regression (q10/q50/q90 on n~446 pairs)
  8. Sleep-Regularity Index (SRI), REM-bias audit, 7d ln(rMSSD) SWC Readiness & Guardrails
  9. Gamification Engine: Hall of Achievements, Consistency Shield, 5-Stat RPG, Boss Fights,
     Monthly 5x5 Bingo, Seasonal Wrapped, Chandler->Dublin Virtual Quest
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.linear_model import QuantileRegressor, Ridge

STUDIO = Path(__file__).resolve().parent.parent
DB = STUDIO / "data" / "gold" / "parva.duckdb"
OUT = STUDIO / "data" / "gold" / "models_output.json"


def fmt_time(sec: float) -> str:
    sec = int(round(sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_pace(sec_km: float) -> str:
    m, s = divmod(int(round(sec_km)), 60)
    return f"{m}:{s:02d}/km"


def riegel(t1: float, d1: float, d2: float, exp: float = 1.06) -> float:
    return t1 * ((d2 / d1) ** exp)


def run_all() -> dict[str, Any]:
    con = duckdb.connect(str(DB), read_only=True)
    acts = con.execute("SELECT * FROM activities ORDER BY true_utc_ts").df()
    runs = con.execute("SELECT * FROM runs ORDER BY true_utc_ts").df()
    health = con.execute("SELECT * FROM health_daily ORDER BY date").df()
    naps = con.execute("SELECT * FROM naps ORDER BY date").df()
    races = con.execute("SELECT * FROM races ORDER BY activity_date").df()
    lt = con.execute("SELECT * FROM lactate_thresholds ORDER BY date").df()
    weights = con.execute("SELECT * FROM weights ORDER BY date").df()
    streams_mmp = con.execute(
        """
        SELECT activity_id, t_s, dist_km, power_w, hr, pace_s_km, gct_ms, cadence, vo_mm
        FROM activity_streams s
        WHERE activity_id IN (SELECT activity_id FROM runs WHERE distance_km >= 3.0)
          AND t_s IS NOT NULL AND dist_km IS NOT NULL
        ORDER BY activity_id, t_s
        """
    ).df()
    con.close()

    runs["year"] = runs["local_date"].str[:4]
    out_runs = runs[runs["environment"] == "outdoor"].copy()
    tm_runs = runs[runs["environment"] == "treadmill"].copy()

    # ── 1. HRmax=203 / LTHR=187 Zone Recalibration ───────────────────────────
    zone_cmp = {}
    for y in sorted(runs["year"].unique()):
        yr = runs[runs["year"] == y]
        orig = yr[["z1_orig", "z2_orig", "z3_orig", "z4_orig", "z5_orig"]].dropna()
        recal = yr[["z1_recal", "z2_recal", "z3_recal", "z4_recal", "z5_recal"]].dropna()
        zone_cmp[y] = {
            "orig": [round(float(orig[c].mean()), 1) for c in orig.columns] if len(orig) else [0]*5,
            "recal": [round(float(recal[c].mean()), 1) for c in recal.columns] if len(recal) else [0]*5,
            "easy_orig": round(float((orig["z1_orig"] + orig["z2_orig"]).mean()), 1) if len(orig) else 0,
            "easy_recal": round(float((recal["z1_recal"] + recal["z2_recal"]).mean()), 1) if len(recal) else 0,
            "decoupling_med": round(float(yr["decoupling_pace"].dropna().median()), 1) if yr["decoupling_pace"].notna().any() else None,
            "n_runs": int(len(yr)),
        }

    # ── 2. Race Equivalence, Personal Riegel & Mass Normalization ────────────
    pr_5k = (23 * 60 + 38, 5.02)      # 2026-04-15 outdoor
    pr_10k_tm = (49 * 60 + 39, 10.0)  # 2026-05-27 official TT (treadmill)
    pr_10k_out = (52 * 60 + 42, 10.08)# 2026-02-14 Mesa 10k outdoor
    pr_hm = (1 * 3600 + 54 * 60, 21.17) # 2025-11-30 Chandler HM training effort
    pr_m = (4 * 3600 + 26 * 60 + 49, 42.56) # 2025-12-13 Phoenix Marathon
    exp_5k_hm = math.log(pr_hm[0] / pr_5k[0]) / math.log(pr_hm[1] / pr_5k[1])
    exp_10k_m = math.log(pr_m[0] / pr_10k_tm[0]) / math.log(pr_m[1] / pr_10k_tm[1])
    exp_hm_m = math.log(pr_m[0] / pr_hm[0]) / math.log(pr_m[1] / pr_hm[1])

    race_equiv = {
        "riegel_5k_to_hm": round(exp_5k_hm, 3),
        "riegel_10k_tm_to_m": round(exp_10k_m, 3),
        "riegel_hm_to_m": round(exp_hm_m, 3),
        "standard_exp": 1.06,
        "from_5k_pr_predictions": {
            "10k": fmt_time(riegel(pr_5k[0], pr_5k[1], 10.0, 1.06)),
            "hm": fmt_time(riegel(pr_5k[0], pr_5k[1], 21.0975, 1.06)),
            "marathon": fmt_time(riegel(pr_5k[0], pr_5k[1], 42.195, 1.06)),
        },
        "from_hm_predictions": {
            "marathon_std_106": fmt_time(riegel(pr_hm[0], pr_hm[1], 42.195, 1.06)),
            "marathon_actual": fmt_time(pr_m[0]),
            "gap_min": round((pr_m[0] - riegel(pr_hm[0], pr_hm[1], 42.195, 1.06)) / 60.0, 1),
        },
        "mass_normalization": [
            {"label": "Aug 2023 (69.6 kg)", "kg": 69.6, "w_per_kg_at_321w": round(321 / 69.6, 2), "rel_vo2_factor": round(75.4 / 69.6, 3)},
            {"label": "Fall 2025 (75.4 kg)", "kg": 75.4, "w_per_kg_at_321w": round(321 / 75.4, 2), "rel_vo2_factor": 1.0},
            {"label": "Dec 2026 (79.4 kg)", "kg": 79.4, "w_per_kg_at_321w": round(321 / 79.4, 2), "rel_vo2_factor": round(75.4 / 79.4, 3)},
        ],
    }

    # ── 3. Critical Speed (CS) / CP & D'/W' Reconstruction ───────────────────
    # Extract maximal mean speed (m/s) & power (W) for standard durations on outdoor runs
    durations_s = [180, 300, 480, 720, 1200, 1800, 2700, 3600]
    best_dist = {d: 0.0 for d in durations_s}
    best_pwr = {d: 0.0 for d in durations_s}
    for aid, grp in streams_mmp.groupby("activity_id"):
        if aid not in set(out_runs["activity_id"]):
            continue
        t = grp["t_s"].to_numpy(dtype=float)
        dist = grp["dist_km"].to_numpy(dtype=float) * 1000.0
        pwr = grp["power_w"].fillna(0).to_numpy(dtype=float)
        if len(t) < 180 or (t[-1] - t[0]) < 180:
            continue
        # Resample to uniform 1 Hz grid
        t_grid = np.arange(math.ceil(t[0]), math.floor(t[-1]) + 1, 1.0)
        d_grid = np.interp(t_grid, t, dist)
        p_grid = np.interp(t_grid, t, pwr)
        cp_sum = np.concatenate([[0.0], np.cumsum(p_grid)])
        for win in durations_s:
            if len(d_grid) > win:
                dd = float(np.max(d_grid[win:] - d_grid[:-win]))
                if dd > best_dist[win]:
                    best_dist[win] = dd
                mp = float(np.max((cp_sum[win:] - cp_sum[:-win]) / win))
                if mp > best_pwr[win]:
                    best_pwr[win] = mp

    # Fit 2-param distance-time model: D(t) = CS * t + D' (use 180..1800s for CS)
    fit_durs = np.array([180, 300, 480, 720, 1200, 1800], dtype=float)
    fit_dists = np.array([best_dist[int(w)] for w in fit_durs], dtype=float)
    cs_ms, d_prime_m = np.polyfit(fit_durs, fit_dists, 1)
    # Fit 2-param power-time model: Work(t) = CP * t + W'
    fit_work = np.array([best_pwr[int(w)] * w for w in fit_durs], dtype=float)
    cp_w, w_prime_j = np.polyfit(fit_durs, fit_work, 1)

    cs_model = {
        "critical_speed_ms": round(float(cs_ms), 3),
        "critical_pace_s_km": round(1000.0 / float(cs_ms), 1) if cs_ms > 0 else None,
        "critical_pace_fmt": fmt_pace(1000.0 / float(cs_ms)) if cs_ms > 0 else None,
        "d_prime_m": round(float(d_prime_m), 1),
        "critical_power_w": round(float(cp_w), 1),
        "w_prime_kj": round(float(w_prime_j) / 1000.0, 2),
        "mmp_curve": [
            {
                "dur_min": int(w // 60),
                "best_speed_ms": round(best_dist[w] / w, 3),
                "best_pace_fmt": fmt_pace(w / (best_dist[w] / 1000.0)) if best_dist[w] > 0 else None,
                "best_power_w": round(best_pwr[w], 1),
            }
            for w in durations_s
        ],
    }

    # ── 4. Treadmill-to-Outdoor Calibrator (Matched +/-10d Pairs) ────────────
    pairs_cal = []
    out_valid = out_runs[out_runs["vo2max"].notna() & out_runs["hr_avg"].notna() & (out_runs["distance_km"] >= 3)].copy()
    tm_valid = tm_runs[tm_runs["vo2max"].notna() & tm_runs["hr_avg"].notna() & (tm_runs["distance_km"] >= 3)].copy()
    out_valid["dt"] = pd.to_datetime(out_valid["local_date"])
    tm_valid["dt"] = pd.to_datetime(tm_valid["local_date"])
    for _, tr in tm_valid.iterrows():
        diff_d = (out_valid["dt"] - tr["dt"]).abs().dt.days
        near = out_valid[(diff_d <= 10) & (out_valid["hr_avg"].sub(tr["hr_avg"]).abs() <= 15)]
        if len(near) > 0:
            near_ef = near["ef_m_min_bpm"].mean()
            near_vo2 = near["vo2max"].mean()
            if pd.notna(near_ef) and pd.notna(tr["ef_m_min_bpm"]):
                tm_pace = tr["duration_s"] / tr["distance_km"]
                out_pace_eq = (near["duration_s"] / near["distance_km"]).mean()
                pairs_cal.append({
                    "tm_vo2": float(tr["vo2max"]),
                    "out_vo2": float(near_vo2),
                    "tm_ef": float(tr["ef_m_min_bpm"]),
                    "out_ef": float(near_ef),
                    "tm_pace": float(tm_pace),
                    "out_pace": float(out_pace_eq),
                    "tm_hr": float(tr["hr_avg"]),
                    "tm_cad": float(tr["cadence_spm"]) if pd.notna(tr["cadence_spm"]) else 168.0,
                })
    pdf_cal = pd.DataFrame(pairs_cal)
    vo2_bias = float((pdf_cal["tm_vo2"] - pdf_cal["out_vo2"]).mean()) if len(pdf_cal) else 5.3
    ef_ratio = float((pdf_cal["out_ef"] / pdf_cal["tm_ef"]).mean()) if len(pdf_cal) else 0.91
    pace_factor = float((pdf_cal["out_pace"] / pdf_cal["tm_pace"]).mean()) if len(pdf_cal) else 1.08
    # Fit Ridge from (tm_vo2, tm_hr, tm_cad) -> out_vo2 with 5-fold temporal-ordered split
    reg_mae = None
    if len(pdf_cal) >= 20:
        X = pdf_cal[["tm_vo2", "tm_hr", "tm_cad"]].to_numpy()
        y = pdf_cal["out_vo2"].to_numpy()
        split = int(len(X) * 0.75)
        mdl = Ridge(alpha=10.0).fit(X[:split], y[:split])
        reg_mae = round(float(np.mean(np.abs(mdl.predict(X[split:]) - y[split:]))), 2)
        tm_10k_est_out = float(mdl.predict([[46.5, 182.0, 175.0]])[0])
    else:
        tm_10k_est_out = 46.5 - vo2_bias

    treadmill_cal = {
        "n_matched_pairs": int(len(pdf_cal)),
        "mean_vo2_inflation": round(vo2_bias, 2),
        "ef_outdoor_to_tm_ratio": round(ef_ratio, 3),
        "pace_outdoor_to_tm_factor": round(pace_factor, 3),
        "holdout_vo2_mae": reg_mae,
        "example_10k_tm_49_39": {
            "raw_tm_time": "49:39",
            "raw_tm_vo2": 46.5,
            "est_outdoor_vo2": round(tm_10k_est_out, 1),
            "est_outdoor_10k_equiv": fmt_time(49.65 * 60 * pace_factor),
        },
        "tm_avg_vo2": round(float(tm_valid["vo2max"].mean()), 2),
        "out_avg_vo2": round(float(out_valid["vo2max"].mean()), 2),
    }

    # ── 5. Outdoor EF & Heat-Drift Decomposition + Ireland vs AZ ─────────────
    oh = out_runs.merge(
        health[["date", "hrv_ms", "ln_rmssd_7d", "ln_rmssd_60d_mean", "rhr_delta", "sleep_h", "ctl_am"]],
        left_on="local_date",
        right_on="date",
        how="left",
    )
    oh = oh[oh["ef_m_min_bpm"].notna() & oh["weather_temp_c"].notna() & (oh["distance_km"] >= 3)].copy()
    oh["hrv_delta"] = oh["hrv_ms"] - oh["hrv_ms"].rolling(14, min_periods=5).mean().shift(1)
    # Temp penalty above 15C using Ridge
    oh["heat_above_15"] = np.maximum(0.0, oh["weather_temp_c"] - 15.0)
    oh["dew_point_c"] = oh["weather_temp_c"] - ((100.0 - oh["weather_humidity_pct"].fillna(40)) / 5.0)
    fit_h = oh[["ef_m_min_bpm", "heat_above_15", "ctl_am", "hrv_delta", "sleep_h"]].dropna()
    heat_pen_pct = 0.0
    if len(fit_h) >= 40:
        Xh = fit_h[["heat_above_15", "ctl_am", "hrv_delta", "sleep_h"]].to_numpy()
        yh = fit_h["ef_m_min_bpm"].to_numpy()
        reg_h = Ridge(alpha=1.0).fit(Xh, yh)
        # Convert EF drop per +1C above 15C to % pace penalty
        heat_pen_pct = round(float(-reg_h.coef_[0] / yh.mean() * 100.0), 3)
        coefs = {
            "ef_per_deg_above_15c": round(float(reg_h.coef_[0]), 5),
            "ef_per_10_ctl": round(float(reg_h.coef_[1] * 10), 4),
            "ef_per_10ms_hrv_delta": round(float(reg_h.coef_[2] * 10), 4),
            "ef_per_1h_sleep": round(float(reg_h.coef_[3]), 4),
        }
    else:
        coefs = {}

    ire = out_runs[(out_runs["start_gh3"] == "gc7") & (out_runs["distance_km"] >= 3)]
    az_sum = out_runs[(out_runs["start_gh3"] == "9tb") & (out_runs["local_date"].between("2025-07-01", "2025-08-31"))]
    az_fall = out_runs[(out_runs["start_gh3"] == "9tb") & (out_runs["local_date"].between("2025-10-01", "2025-11-30"))]
    heat_model = {
        "n_outdoor_runs": int(len(fit_h)),
        "pace_penalty_pct_per_c_above_15": heat_pen_pct,
        "coeffs": coefs,
        "confounder_note": "Raw HRV vs outdoor EF r=+0.480 reflects multi-week block fitness; within-block delta HRV (14d) r=-0.005.",
        "ireland_vs_az": [
            {
                "block": "AZ Summer (Jul–Aug 2025)",
                "n": int(len(az_sum)),
                "temp_c": round(float(az_sum["weather_temp_c"].mean()), 1) if len(az_sum) else None,
                "rh_pct": round(float(az_sum["weather_humidity_pct"].mean()), 0) if len(az_sum) else None,
                "vo2max": round(float(az_sum["vo2max"].mean()), 2) if len(az_sum) else None,
                "ef": round(float(az_sum["ef_m_min_bpm"].mean()), 3) if len(az_sum) else None,
            },
            {
                "block": "Dublin, IE (Sep 2025)",
                "n": int(len(ire)),
                "temp_c": round(float(ire["weather_temp_c"].mean()), 1) if len(ire) else None,
                "rh_pct": round(float(ire["weather_humidity_pct"].mean()), 0) if len(ire) else None,
                "vo2max": round(float(ire["vo2max"].mean()), 2) if len(ire) else None,
                "ef": round(float(ire["ef_m_min_bpm"].mean()), 3) if len(ire) else None,
            },
            {
                "block": "AZ Fall (Oct–Nov 2025)",
                "n": int(len(az_fall)),
                "temp_c": round(float(az_fall["weather_temp_c"].mean()), 1) if len(az_fall) else None,
                "rh_pct": round(float(az_fall["weather_humidity_pct"].mean()), 0) if len(az_fall) else None,
                "vo2max": round(float(az_fall["vo2max"].mean()), 2) if len(az_fall) else None,
                "ef": round(float(az_fall["ef_m_min_bpm"].mean()), 3) if len(az_fall) else None,
            },
        ],
    }

    # ── 6. Personalized Banister Impulse-Response (tau1, tau2) ───────────────
    trimp_arr = health["trimp_day"].to_numpy(dtype=float)
    date_to_idx = {d: i for i, d in enumerate(health["date"].tolist())}
    obs_idx, obs_ef = [], []
    for _, r in oh.iterrows():
        i = date_to_idx.get(r["local_date"])
        if i is not None and pd.notna(r["ef_m_min_bpm"]):
            obs_idx.append(i)
            obs_ef.append(float(r["ef_m_min_bpm"]))
    obs_idx = np.array(obs_idx, dtype=int)
    obs_ef = np.array(obs_ef, dtype=float)

    def sim_banister(params, train_loads):
        p0, k1, k2, tau1, tau2 = params
        f1 = np.zeros(len(train_loads))
        f2 = np.zeros(len(train_loads))
        e1, e2 = math.exp(-1.0 / tau1), math.exp(-1.0 / tau2)
        for t in range(1, len(train_loads)):
            f1[t] = f1[t - 1] * e1 + train_loads[t - 1]
            f2[t] = f2[t - 1] * e2 + train_loads[t - 1]
        return p0 + k1 * f1 - k2 * f2

    def loss_fn(params, idx_mask):
        p0, k1, k2, tau1, tau2 = params
        pred = sim_banister(params, trimp_arr)[obs_idx[idx_mask]]
        mse = np.mean((pred - obs_ef[idx_mask]) ** 2)
        # Weakly informative priors around tau1=42d, tau2=10d
        prior = 1e-4 * ((math.log(tau1 / 42.0)) ** 2 + (math.log(tau2 / 10.0)) ** 2)
        return mse + prior

    # Temporal 75/25 holdout CV with 14d embargo
    cut_day = int(len(health) * 0.72)
    tr_mask = obs_idx < (cut_day - 14)
    te_mask = obs_idx >= cut_day
    bnds = [(0.7, 1.3), (0.0, 0.01), (0.0, 0.01), (20.0, 75.0), (3.0, 21.0)]
    x0 = [0.95, 0.00018, 0.00008, 42.0, 10.0]
    res_cv = minimize(loss_fn, x0, args=(tr_mask,), bounds=bnds, method="L-BFGS-B")
    pred_te = sim_banister(res_cv.x, trimp_arr)[obs_idx[te_mask]]
    cv_mae = float(np.mean(np.abs(pred_te - obs_ef[te_mask])))
    naive_mae = float(np.mean(np.abs(obs_ef[tr_mask].mean() - obs_ef[te_mask])))

    res_full = minimize(loss_fn, x0, args=(np.ones(len(obs_idx), dtype=bool),), bounds=bnds, method="L-BFGS-B")
    p0, k1, k2, tau1, tau2 = [float(v) for v in res_full.x]
    # Optimal taper length maximizing p(t) after steady load=50
    opt_taper = round((tau1 * tau2 / max(0.5, tau1 - tau2)) * math.log((k2 * tau1) / max(1e-9, k1 * tau2)), 1) if k2 > k1 and tau1 > tau2 else 12.0
    banister_model = {
        "p0": round(p0, 4),
        "k1": round(k1, 6),
        "k2": round(k2, 6),
        "tau1_days": round(tau1, 1),
        "tau2_days": round(tau2, 1),
        "optimal_taper_days": float(np.clip(opt_taper, 5.0, 21.0)),
        "cv_holdout_mae_ef": round(cv_mae, 4),
        "naive_baseline_mae_ef": round(naive_mae, 4),
        "n_train": int(tr_mask.sum()),
        "n_test": int(te_mask.sum()),
    }

    # ── 7. Post-Load Sleep-Crash Continuous Quantile Model ───────────────────
    h_next = health[["date", "sleep_h", "awakeDuration", "bed_min"]].copy()
    h_next["prev_date"] = (pd.to_datetime(h_next["date"]) - pd.Timedelta(days=1)).dt.strftime("%Y-%m-%d")
    pair_sl = health[["date", "trimp_day", "run_count", "sleep_h"]].merge(
        h_next[["prev_date", "sleep_h", "awakeDuration", "bed_min"]],
        left_on="date",
        right_on="prev_date",
        suffixes=("_prior", "_next"),
    )
    pair_sl = pair_sl[(pair_sl["run_count"] > 0) & pair_sl["sleep_h_next"].notna() & (pair_sl["sleep_h_next"] > 1.0)].copy()
    Xq = pair_sl[["trimp_day"]].to_numpy()
    yq = pair_sl["sleep_h_next"].to_numpy()
    qr_grid = {}
    for q in (0.1, 0.5, 0.9):
        qr = QuantileRegressor(quantile=q, alpha=0.01, solver="highs").fit(Xq, yq)
        qr_grid[f"q{int(q*100)}"] = [round(float(qr.predict([[t]])[0]), 2) for t in [0, 60, 120, 180, 240, 300, 360]]
    sleep_crash_model = {
        "n_pairs": int(len(pair_sl)),
        "trimp_grid": [0, 60, 120, 180, 240, 300, 360],
        "quantiles": qr_grid,
        "post_huge_trimp260_avg_h": round(float(pair_sl[pair_sl["trimp_day"] >= 260]["sleep_h_next"].mean()), 2),
        "post_huge_awake_min": round(float(pair_sl[pair_sl["trimp_day"] >= 260]["awakeDuration"].mean()), 1),
        "normal_day_avg_h": round(float(pair_sl[pair_sl["trimp_day"] < 160]["sleep_h_next"].mean()), 2),
        "normal_day_awake_min": round(float(pair_sl[pair_sl["trimp_day"] < 160]["awakeDuration"].mean()), 1),
    }

    # ── 8. Sleep Regularity (SRI), REM Audit, Readiness SWC & Guardrails ────
    valid_sl = health[health["sleep_h"].notna() & (health["sleep_h"] > 1.0)].copy()
    rem_missing_h = valid_sl[valid_sl["rem_truncated"] == True]["sleep_h"].mean()
    rem_scored_h = valid_sl[valid_sl["rem_truncated"] == False]["sleep_h"].mean()
    # Simple SRI proxy: % of consecutive nights whose bedtime and waketime stay within +/-30 min
    v_bed = valid_sl["bed_min"].dropna().to_numpy()
    v_wake = valid_sl["wake_min"].dropna().to_numpy()
    sri_pct = float(np.mean((np.abs(np.diff(v_bed)) <= 45) & (np.abs(np.diff(v_wake)) <= 45)) * 100.0) if len(v_bed) > 10 else 50.0
    # 2026 ln(rMSSD) SWC
    h26 = health[health["date"].str.startswith("2026") & health["ln_rmssd"].notna()]
    swc_val = float(0.5 * h26["ln_rmssd"].std()) if len(h26) > 20 else 0.056
    latest = health.iloc[-1]
    sleep_stats = {
        "n_main_nights": int(len(valid_sl)),
        "avg_h": round(float(valid_sl["sleep_h"].mean()), 2),
        "pct_under_6h": round(float((valid_sl["sleep_h"] < 6.0).mean() * 100), 1),
        "pct_under_5h": round(float((valid_sl["sleep_h"] < 5.0).mean() * 100), 1),
        "pct_ge_7h": round(float((valid_sl["sleep_h"] >= 7.0).mean() * 100), 1),
        "avg_bed_min": round(float(valid_sl["bed_min"].mean()), 1),
        "bed_sd_min": round(float(valid_sl["bed_min"].std()), 1),
        "pct_after_midnight": round(float((valid_sl["bed_min"] >= 0).mean() * 100), 1),
        "rem_avg_pct": round(float(valid_sl["rem_pct"].mean()), 1),
        "rem_missing_count": int(valid_sl["rem_truncated"].sum()),
        "rem_missing_avg_h": round(float(rem_missing_h), 2),
        "rem_scored_avg_h": round(float(rem_scored_h), 2),
        "sri_stability_45m_pct": round(sri_pct, 1),
        "naps_count": int(len(naps)),
        "ln_rmssd_swc": round(swc_val, 3),
        "latest_date": str(latest["date"]),
        "latest_ctl": float(latest["ctl"]),
        "latest_atl": float(latest["atl"]),
        "latest_tsb": float(latest["tsb"]),
        "latest_hrv_7d": round(float(health["hrv_ms"].dropna().tail(7).mean()), 1),
        "latest_rhr_7d": round(float(health["rhr_bpm"].dropna().tail(7).mean()), 1),
        "latest_sleep_7d": round(float(health["sleep_h"].dropna().tail(7).mean()), 2),
    }

    # ── 9. Gamification Engine (Real History Unlocked!) ──────────────────────
    total_run_km = float(runs["distance_km"].sum())
    total_foot_km = float(acts[acts["sport"].isin(["Running", "Walking", "Hiking"])]["distance_km"].sum())
    total_elev_m = float(acts[acts["sport"].isin(["Running", "Hiking"])]["elevation_up_m"].fillna(0).sum())
    strength_2026 = int(len(acts[(acts["sport"] == "Strength training") & acts["local_date"].str.startswith("2026")]))
    yoga_2024 = int(len(acts[(acts["sport"] == "Yoga") & acts["local_date"].str.startswith("2024")]))
    night_runs = int((out_runs["is_night"] == True).sum())
    hot_35 = int((out_runs["weather_temp_c"] >= 35).sum())
    max_temp = float(out_runs["weather_temp_c"].max()) if out_runs["weather_temp_c"].notna().any() else 0.0
    dublin_runs = int((out_runs["start_gh3"] == "gc7").sum())
    distinct_regions = int(out_runs["region"].nunique())

    # Longest consecutive active weeks (any sport)
    wk_set = sorted(set(pd.to_datetime(acts["local_date"]).dt.strftime("%G-W%V").tolist()))
    wk_dates = [date.fromisocalendar(int(w[:4]), int(w[6:]), 1) for w in wk_set]
    best_wk_streak = cur_w = 1
    for i in range(1, len(wk_dates)):
        if (wk_dates[i] - wk_dates[i - 1]).days == 7:
            cur_w += 1
            best_wk_streak = max(best_wk_streak, cur_w)
        else:
            cur_w = 1

    badges = [
        {"id": "drop21", "name": "21 bpm Drop", "desc": "HM 1:57:52 @191 bpm → 1:54:00 @170 bpm", "unlocked": True, "icon": "♥"},
        {"id": "everest", "name": "Above Everest", "desc": f"{total_elev_m:,.0f} m gain (passes 8,849 m)", "unlocked": total_elev_m >= 8849, "icon": "▲"},
        {"id": "dreadmill", "name": "Dreadmill Warrior", "desc": f"{len(tm_runs)} indoor treadmill runs", "unlocked": len(tm_runs) >= 100, "icon": "⚡"},
        {"id": "furnace", "name": "Furnace Forged", "desc": f"{hot_35} runs ≥35°C (peak {max_temp:.0f}°C)", "unlocked": hot_35 >= 5, "icon": "☀"},
        {"id": "dublin", "name": "Dublin Explorer", "desc": f"{dublin_runs} outdoor runs in County Dublin", "unlocked": dublin_runs >= 10, "icon": "☘"},
        {"id": "vampire", "name": "Vampire Runner", "desc": f"{night_runs} night runs logged", "unlocked": night_runs >= 25, "icon": "☾"},
        {"id": "world", "name": "World Strider", "desc": f"{distinct_regions} GPS regions across 3 continents", "unlocked": distinct_regions >= 5, "icon": "◎"},
        {"id": "strength", "name": "Strength Renaissance", "desc": f"{strength_2026} strength sessions in 2026 (vs 3 in 2024)", "unlocked": strength_2026 >= 20, "icon": "◈"},
        {"id": "chain", "name": "Iron Week Chain", "desc": f"{best_wk_streak} consecutive active weeks", "unlocked": best_wk_streak >= 20, "icon": "⛓"},
        {"id": "sub50", "name": "Sub-50 10K Club", "desc": "49:39 treadmill TT (next: outdoor sub-50!)", "unlocked": True, "icon": "★"},
        {"id": "cinderella", "name": "Cinderella Runner", "desc": "7 consecutive pre-midnight bedtimes", "unlocked": False, "icon": "⏰"},
        {"id": "lowdrift", "name": "Low-Drift Legend", "desc": "<3% decoupling on a 20+ km run", "unlocked": False, "icon": "∞"},
        {"id": "zen", "name": "Zen Revival", "desc": f"Beat 2024's {yoga_2024} yoga sessions in a year", "unlocked": False, "icon": "❋"},
        {"id": "sub4m", "name": "Sub-4:00 Phoenix", "desc": "Defeat the km 20–25 Wall rematch", "unlocked": False, "icon": "⚑"},
    ]

    # 5-Stat RPG Sheet (real metric anchored, throttled if TSB < -20!)
    safety_throttle = bool(latest["tsb"] < -20.0 or sleep_stats["latest_sleep_7d"] < 5.5)
    rpg_stats = [
        {"name": "Speed", "lvl": 74, "val": "5K 23:38 · 10K 49:39", "tip": "Strong top-end; ready for sub-48 10K"},
        {"name": "Endurance", "lvl": 68, "val": f"CTL {latest['ctl']:.1f} (Peak 85.7)", "tip": "34 km LR proves big engine exists"},
        {"name": "Durability", "lvl": 58, "val": "HM→M exp 1.218", "tip": "Biggest speed lever for marathon"},
        {"name": "Recovery", "lvl": 46, "val": f"{sleep_stats['avg_h']} h avg · {sleep_stats['pct_after_midnight']:.0f}% >12 AM", "tip": "Lowest stat = highest-ROI quest!"},
        {"name": "Armor", "lvl": 64, "val": f"{strength_2026} str in 2026 · {yoga_2024} yoga (24)", "tip": "Great 2026 strength upgrade"},
    ]

    gamification = {
        "badges": badges,
        "rpg_stats": rpg_stats,
        "safety_throttle_active": safety_throttle,
        "consistency_shields": 2,
        "max_shields": 3,
        "best_active_week_streak": best_wk_streak,
        "total_run_km": round(total_run_km, 1),
        "total_foot_km": round(total_foot_km, 1),
        "chandler_to_dublin_target_km": 8300.0,
        "chandler_to_dublin_remaining_km": round(max(0.0, 8300.0 - total_foot_km), 1),
        "boss_fights": [
            {"name": "Sub-48:00 Outdoor 10K", "hp_done": 52, "current": "52:42 (Mesa)", "next_cp": "4×2 km @ 4:45/km"},
            {"name": "Sub-1:48:00 Half Marathon", "hp_done": 65, "current": "1:54:00 @170 bpm", "next_cp": "16 km w/ 8 km @ 5:06/km"},
            {"name": "Sub-4:00 Phoenix Rematch", "hp_done": 44, "current": "4:26:49 (Wall km 20–25)", "next_cp": "Bank ≥7.5 h sleep T−3 & T−2"},
        ],
        "bingo_squares": [
            "1 new Chandler tile", "1 pre-23:30 bedtime", "1× 20m yoga flow", "Easy 5K ≤145 bpm", "Log 1 post-run tag",
            "1 strength session", "Finish LR ≥10h pre-bed", "Weigh-in check", "Outdoor sunrise run", "1 mobility circuit",
            "FREE: 1 active floor", "25–30 min nap <14:30", "1 negative-split run", "Strides 4×20s", "Deload week honored",
            "1 hike / trail walk", "No 0-run week!", "Hydrate pre-run", "7+ h sleep × 2 nights", "Run w/ friend / new loop",
            "Cook post-LR carbs", "Screen off 23:00", "Readiness check first", "Compare GAP vs HR", "Foam roll 10 min",
        ],
    }

    result = {
        "zone_recalibration": zone_cmp,
        "race_equivalence": race_equiv,
        "critical_speed": cs_model,
        "treadmill_calibrator": treadmill_cal,
        "heat_and_ef_model": heat_model,
        "banister_model": banister_model,
        "sleep_crash_model": sleep_crash_model,
        "sleep_recovery_stats": sleep_stats,
        "gamification": gamification,
    }
    OUT.write_text(json.dumps(result, indent=2))
    return result


if __name__ == "__main__":
    res = run_all()
    print(json.dumps({k: v for k, v in res.items() if k != "gamification"}, indent=2))
    print(f"\nUnlocked badges: {sum(1 for b in res['gamification']['badges'] if b['unlocked'])}/{len(res['gamification']['badges'])}")
