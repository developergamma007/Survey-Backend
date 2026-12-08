#!/usr/bin/env bash
# Run on the production host when nginx shows 502 (backend not listening on :8000).
set -euo pipefail
cd "$(dirname "$0")/.."
echo "==> $(pwd)"
if [[ -f venv/bin/activate ]]; then
  # shellcheck disable=SC1091
  source venv/bin/activate
elif [[ -f .venv/bin/activate ]]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
else
  echo "No venv/.venv found. Create one and pip install -r requirements.txt first."
  exit 1
fi
python -c "import main; print('import main: ok')"
pm2 describe survey-backend 2>/dev/null || true
pm2 restart survey-backend || pm2 start ecosystem.config.cjs
pm2 save
sleep 2
curl -sS -o /dev/null -w "local health: %{http_code}\n" http://127.0.0.1:8000/health || true