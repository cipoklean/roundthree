#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/home/sprite/roundthree}"
PYTHON="${PYTHON:-python3.12}"
cd "$APP_DIR"

if [[ ! -f "$APP_DIR/.env" ]]; then
  echo "Create $APP_DIR/.env from .env.example before running setup."
  exit 1
fi
set -a
. "$APP_DIR/.env"
set +a
RT_ENV_FILE="${RT_ENV_FILE:-$APP_DIR/.env}"
RT_DATA_DIR="${RT_DATA_DIR:-$APP_DIR/data}"
export RT_ENV_FILE RT_DATA_DIR

"$PYTHON" -m venv .venv
.venv/bin/pip install -e .
mkdir -p "$RT_DATA_DIR"

if ! .venv/bin/python - <<'PY'
import json
import shutil
import subprocess
import sys

required = {"agentmail", "openrouter"}
failed = False
if not shutil.which("sprite-env"):
    print("sprite-env is required inside the Sprite.")
    sys.exit(1)
for name in ("agentmail", "openrouter", "assemblyai", "box"):
    result = subprocess.run(["sprite-env", "connectors", "find", name], capture_output=True, text=True)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        data = {"match": "none", "next_step": result.stderr.strip() or "Connector lookup failed"}
    print(f"{name:12} {data.get('match', 'none'):12} {data.get('next_step') or data.get('manage_url') or ''}")
    if name in required and data.get("match") != "connected":
        failed = True
sys.exit(1 if failed else 0)
PY
then
  echo "Connect the required AgentMail and OpenRouter connectors, then rerun this script."
  exit 1
fi

if ! sprite-env service list 2>/dev/null | grep -q 'http'; then
  sprite-env service register http --port 8080 --protocol http -- "$APP_DIR/.venv/bin/uvicorn" roundthree.app:app --host 0.0.0.0 --port 8080
fi

echo "Make the service public: fly sprites config update -o \"${ORG:-ORG}\" \"${SPRITE:-SPRITE}\" --url-auth public"
echo "Create the weekly automation from your machine with flyctl >= 0.5.34:"
echo "fly sprites automations create -o \"${ORG:-ORG}\" \"${SPRITE:-SPRITE}\" weekly-report --cron '0 9 * * MON' --timezone \"${RT_TIMEZONE:-UTC}\" --exec --after sleep_if_woken --timeout 10m -- $APP_DIR/.venv/bin/python -m roundthree.report --send"

curl --fail --silent --show-error http://localhost:8080/healthz
echo
RT_MODE="${RT_MODE:-sprite}" .venv/bin/python -m roundthree.setup_link
