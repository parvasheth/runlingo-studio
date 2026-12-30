# Runlingo Desktop App — Setup Guide ($0 / Zero Extra Cost)

Your desktop instance runs locally on **`http://127.0.0.1:8765`** inside a standalone frameless app window (Chrome/Edge/Brave `--app` mode — full sound, zero Electron bloat, zero hosting costs, and Garmin API calls originate from your **home IP** so you avoid Garmin's Dec 2026 cloud-IP HTTP 500 blocks!).

## 1. Prerequisites
- **Python 3.12+** (free)
- **Google Chrome, Microsoft Edge, or Brave** (optional — falls back to your default browser)
- **Free Garmin Connect Personal API Key** (no Runalyze Premium needed!)

## 2. Install (one time, ~30 seconds)
```bash
cd runalyze_studio
python3 -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -r desktop/requirements-desktop.txt
```

## 3. Launch the Desktop App
- **macOS:** double-click `desktop/launch_macos.command` (or run `bash desktop/launch_linux.sh`)
- **Windows:** double-click `desktop/launch_windows.bat`
- **Linux / terminal:** `.venv/bin/python desktop/app.py`

A standalone **Runlingo** window opens with:
- ✅ **Last Updated & Data Thru** badge at the top of the dashboard
- ✅ **🔄 Sync Now** 3D button (pulls new Garmin data from where you last left off — 2-day safety overlap — merges into DuckDB/Parquet, re-runs all models, rebuilds the HTML, and hot-reloads every chart & tab live!)
- ✅ **Full audio** (taps, chimes, cheers, countdowns) working natively outside the sandboxed preview pane!
- ✅ **Auto-expanding Year dropdown** (`2023–2026`, automatically adds `2027+` as new runs arrive)

## 4. Connect Your Free Garmin Personal API Key
1. Sign in to **Garmin Connect Web** → `Settings → Personal API` (`https://connect.garmin.com/app/settings/personalApiToken`)
2. Click **Create Key**, pick an expiry (max 1 year), and copy the key (shown once).
3. In **Runlingo Desktop**, click the **⚙️ Sync Settings** pill at the top → paste your key → click **Save**.
   - It is stored **strictly on your computer** at `~/.config/garmin/connect-personal-api-key` with owner-only `0600` permissions.
   - Never sent anywhere except `personal.connectapi.garmin.com`.
4. Click **🔑 Test Key**, then click **🔄 Sync Now**.

> **Note:** On the first run, the app seamlessly keeps all your May 2023 – Dec 27, 2026 Runalyze GDPR archive history and only appends new activities, sleep, HRV, RHR, and weight data from Garmin forward! All outdoor GPS tracks still enforce your 500 m home privacy mask (`data/gold/privacy_centers.json`).

## 5. Enable Automatic Weekly Sync (Sundays 9:00 PM Arizona / MST)
- **macOS (`launchd`):**
  ```bash
  bash desktop/install_schedule_macos.sh
  ```
- **Windows (Task Scheduler):**
  ```powershell
  powershell -ExecutionPolicy Bypass -File desktop\install_schedule_windows.ps1
  ```
- **Linux (`crontab` with `CRON_TZ=America/Phoenix`):**
  ```bash
  bash desktop/install_schedule_linux.sh
  ```
*(Note: your computer needs to be awake/online, or on Windows `StartWhenAvailable` catches up on next wake!)*

## 6. Optional: Offline Manual Refresh
If you ever run the refresh script headless (without launching the UI):
```bash
.venv/bin/python desktop/refresh_all.py             # pull Garmin + rebuild everything
.venv/bin/python desktop/refresh_all.py --skip-api  # rebuild HTML from local DuckDB only
```
Or click **⚙️ → 📂 Load JSON** inside the dashboard to load a fresh `studio_bundle.json` directly in any browser!

## 7. Security Checklist
- Keep `~/.config/garmin/` and `data/` private (already excluded by `.gitignore`).
- Server binds strictly to `127.0.0.1` — never exposed to your LAN or internet.
- Zero paid APIs, zero subscriptions, zero third-party cloud tracking.
