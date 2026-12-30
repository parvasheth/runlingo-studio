# Runlingo Studio — Zero-Cost Encrypted Running Dashboard

A playful, Duolingo-inspired running & recovery dashboard hosted free on **GitHub Pages**, updated automatically every **Sunday at 9:00 PM Arizona (MST)** via **GitHub Actions** (`workflow_dispatch` manual button included), and protected by **client-side AES-256-GCM encryption** (`PBKDF2-SHA256`, 600,000 rounds) — **$0/month**, zero plaintext health data or secrets in Git.

## Security Architecture
- **Zero plaintext data in Git:** `.gitignore` blocks all raw `.fit`, `.parquet`, `.duckdb`, `studio_bundle.json`, and GPS files.
- **Browser-side unlock (`docs/index.html`):** Uses native WebCrypto (`crypto.subtle.decrypt`) to decrypt `docs/app.enc.json` strictly inside your browser. No third-party crypto CDNs or servers.
- **Encrypted lakehouse vault (`vault/studio_vault.tar.gz.enc`):** Stores the compact Parquet history, template, and privacy mask encrypted with `RUNLINGO_PASSPHRASE` so weekly Actions runs stay incremental.
- **Encrypted secrets:** Configure these in **Settings → Secrets and variables → Actions**:
  - `RUNLINGO_PASSPHRASE` *(required)* — Strong passphrase (12+ chars) used to unlock your live dashboard and decrypt/re-encrypt the vault.
  - `GARMIN_PERSONAL_API_KEY` *(optional)* — Free self-generated key from Garmin Connect Web (`Settings → Personal API`).

## Manual Sync Button ("Run workflow")
Open **Actions → Weekly Garmin Sync & Encrypted Pages Deploy → Run workflow** to trigger an immediate incremental sync and live Pages redeploy.

## Desktop App Mode (Recommended Fallback for Garmin API)
Since Dec 2026, Garmin sometimes returns `HTTP 500` to cloud/CI IPs while succeeding from home connections. To sync directly from your home IP with full local sound:
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r desktop/requirements-desktop.txt
python desktop/app.py
```
See `desktop/DESKTOP_SETUP.md` for double-click launchers and native Sunday 9:00 PM Arizona schedulers (`launchd`, Task Scheduler, `crontab`).

## License
Personal project. Do not commit unencrypted personal health data or API keys.
