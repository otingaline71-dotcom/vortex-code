#!/usr/bin/env bash
# Deploy only the two-page prize coupon service + Cloudflare Tunnel to the remote laptop.
# Secrets are transferred over SSH stdin and never printed to logs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

REMOTE="${VORTEX_REMOTE_SSH:-ronimakaroni@192.168.8.75}"
REMOTE_USER="${REMOTE%@*}"
REMOTE_HOST="${REMOTE#*@}"
REMOTE_DIR="${VORTEX_REMOTE_DIR:-vortexcode-prizes}"
PRIZE_PORT="${VORTEX_PRIZES_PORT:-8788}"
KEY_FILE="${VORTEX_PRIZE_KEY_FILE:-${AARON_KEY_FILE:-}}"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=12 -o StrictHostKeyChecking=accept-new)

echo "[deploy] $PROJECT_ROOT → $REMOTE:$REMOTE_DIR"
tar -C "$PROJECT_ROOT" -czf - \
  --exclude='.venv' \
  --exclude='.vortex_memory' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='trajectories' \
  --exclude='.git' \
  --exclude='*.pyc' \
  . | ssh "${SSH_OPTS[@]}" "$REMOTE" "mkdir -p \"\$HOME/$REMOTE_DIR\" && tar -xzf - -C \"\$HOME/$REMOTE_DIR\""

echo "[deploy] Python venv and dependencies"
ssh "${SSH_OPTS[@]}" "$REMOTE" bash -s -- "$REMOTE_DIR" "$PRIZE_PORT" <<'REMOTE_SETUP'
set -euo pipefail
REMOTE_DIR="$1"; PRIZE_PORT="$2"
DIR="$HOME/$REMOTE_DIR"
cd "$DIR"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt
mkdir -p .vortex_memory/secrets
chmod 700 .vortex_memory .vortex_memory/secrets || true
REMOTE_SETUP

echo "[deploy] transfer prize key source (stdin, mode 600)"
if [ -n "$KEY_FILE" ] && [ -f "$KEY_FILE" ]; then
  ssh "${SSH_OPTS[@]}" "$REMOTE" "umask 077; cat > \"\$HOME/$REMOTE_DIR/.vortex_memory/secrets/prize_key.txt\"" < "$KEY_FILE"
else
  python3 - <<'PY' | ssh "${SSH_OPTS[@]}" "$REMOTE" "umask 077; cat > \"\$HOME/$REMOTE_DIR/.vortex_memory/secrets/prize_key.txt\""
import json, sqlite3, sys
from pathlib import Path
db = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
row = None
if db.is_file():
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    row = con.execute("SELECT value FROM credential WHERE integration_id = 'opencode' LIMIT 1").fetchone()
    con.close()
if not row or not row[0]:
    sys.exit("local credential source not found; set VORTEX_PRIZE_KEY_FILE")
payload = json.loads(str(row[0]))
key = str(payload.get("key") or "").strip()
if len(key) < 8:
    sys.exit("local credential is empty")
sys.stdout.write(key + "\n")
PY
fi
ssh "${SSH_OPTS[@]}" "$REMOTE" "chmod 600 \"\$HOME/$REMOTE_DIR/.vortex_memory/secrets/prize_key.txt\""

echo "[deploy] systemd user services and verification"
ssh "${SSH_OPTS[@]}" "$REMOTE" bash -s -- "$REMOTE_DIR" "$PRIZE_PORT" <<'REMOTE_UNITS'
set -euo pipefail
REMOTE_DIR="$1"; PRIZE_PORT="$2"
DIR="$HOME/$REMOTE_DIR"
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"

cat > "$UNIT_DIR/vortexcode-prizes.service" <<EOF
[Unit]
Description=Prize coupon/win web service
After=network.target

[Service]
Type=simple
WorkingDirectory=$DIR
Environment=PYTHONPATH=$DIR/src
Environment=VORTEX_PRIZE_DB=$DIR/.vortex_memory/prizes.sqlite3
Environment=VORTEX_PRIZE_KEY_FILE=$DIR/.vortex_memory/secrets/prize_key.txt
Environment=VORTEX_PRIZE_TUNNEL_FILE=$DIR/.vortex_memory/prize_tunnel_url.txt
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/.venv/bin/python -m vortexcode.prizes.webapp --host 127.0.0.1 --port $PRIZE_PORT
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

cat > "$UNIT_DIR/vortexcode-prizes-tunnel.service" <<EOF
[Unit]
Description=Cloudflare Tunnel for prize coupon pages
After=network.target vortexcode-prizes.service

[Service]
Type=simple
WorkingDirectory=$DIR
Environment=PYTHONPATH=$DIR/src
Environment=VORTEX_PRIZE_DB=$DIR/.vortex_memory/prizes.sqlite3
Environment=VORTEX_PRIZE_TUNNEL_FILE=$DIR/.vortex_memory/prize_tunnel_url.txt
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/.venv/bin/python -m vortexcode.prizes.tunnel --port $PRIZE_PORT
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable vortexcode-prizes.service vortexcode-prizes-tunnel.service >/dev/null
systemctl --user restart vortexcode-prizes.service
if ! systemctl --user is-active --quiet vortexcode-prizes-tunnel.service || [ ! -s "$DIR/.vortex_memory/prize_tunnel_url.txt" ]; then
  rm -f "$DIR/.vortex_memory/prize_tunnel_url.txt"
  systemctl --user restart vortexcode-prizes-tunnel.service
fi

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PRIZE_PORT/healthz" >/dev/null 2>&1 && [ -s "$DIR/.vortex_memory/prize_tunnel_url.txt" ]; then
    break
  fi
  sleep 1
done
if ! curl -fsS "http://127.0.0.1:$PRIZE_PORT/healthz" >/dev/null; then
  echo "Prize web service failed"; journalctl --user -u vortexcode-prizes.service -n 40 --no-pager; exit 1
fi
if [ ! -s "$DIR/.vortex_memory/prize_tunnel_url.txt" ]; then
  echo "Tunnel URL is not ready yet"; journalctl --user -u vortexcode-prizes-tunnel.service -n 30 --no-pager; exit 1
fi

cd "$DIR"
DIR="$DIR" PRIZE_PORT="$PRIZE_PORT" .venv/bin/python - <<'PY'
import json, os, urllib.request
port = os.environ["PRIZE_PORT"]
dir_path = os.environ["DIR"]
with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=10) as r:
    health = json.load(r)
url = open(os.path.join(dir_path, ".vortex_memory", "prize_tunnel_url.txt"), encoding="utf-8").read().strip()
print(json.dumps({"host": os.uname().nodename, "health": health, "coupon_url": url}, ensure_ascii=False, indent=2))
PY
systemctl --user is-active vortexcode-prizes.service vortexcode-prizes-tunnel.service
REMOTE_UNITS

echo "[deploy] sync coupon URL into local project (.vortex_memory/prize_tunnel_url.txt)"
REMOTE_COUPON_URL="$(ssh "${SSH_OPTS[@]}" "$REMOTE" "cat \"\$HOME/$REMOTE_DIR/.vortex_memory/prize_tunnel_url.txt\"")"
if [ -n "$REMOTE_COUPON_URL" ]; then
  mkdir -p "$PROJECT_ROOT/.vortex_memory"
  chmod 700 "$PROJECT_ROOT/.vortex_memory" || true
  printf '%s\n' "$REMOTE_COUPON_URL" > "$PROJECT_ROOT/.vortex_memory/prize_tunnel_url.txt"
  echo "[deploy] coupon_url=$REMOTE_COUPON_URL"
fi

echo "[deploy] done"
