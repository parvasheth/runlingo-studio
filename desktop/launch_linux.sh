#!/bin/bash
set -e
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"
if [ -x ".venv/bin/python" ]; then
  exec ".venv/bin/python" desktop/app.py
else
  exec python3 desktop/app.py
fi
