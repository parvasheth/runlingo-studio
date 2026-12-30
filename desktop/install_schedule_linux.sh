#!/bin/bash
# Installs a crontab entry running Runlingo Garmin sync every Sunday at 9:00 PM Arizona (America/Phoenix).
set -e
STUDIO="$(cd "$(dirname "$0")/.." && pwd)"
PY="$STUDIO/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
LOG="$STUDIO/data/gold/weekly_sync.log"
LINE="0 21 * * 0 CRON_TZ=America/Phoenix $PY $STUDIO/desktop/refresh_all.py --trigger weekly_cron >> $LOG 2>&1"

(crontab -l 2>/dev/null | grep -v "runlingo/desktop/refresh_all.py" | grep -v "$STUDIO/desktop/refresh_all.py"; echo "$LINE") | crontab -
echo "[OK] Installed crontab entry:"
echo "  $LINE"
