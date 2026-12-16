#!/usr/bin/env bash
# install-boxc-hook.sh — Install sc-compile-incoming.py and post-receive hook onto boxC
set -euo pipefail

HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
HOST="${1:-boxC}"

echo "[install] uploading sc-compile-incoming.py and post-receive hook to $HOST..."
scp -q "$HOOK_DIR/sc-compile-incoming.py" "$HOST:/tmp/sc-compile-incoming.py"
scp -q "$HOOK_DIR/post-receive-sc-compile" "$HOST:/tmp/post-receive-sc-compile"

ssh "$HOST" bash -s <<'EOF'
set -euo pipefail
sudo install -m 0755 /tmp/sc-compile-incoming.py /usr/local/bin/sc-compile-incoming.py
sudo install -m 0755 /tmp/post-receive-sc-compile /home/kof/repos/sc.git/hooks/post-receive.d/20-compile-synthdefs
rm -f /tmp/sc-compile-incoming.py /tmp/post-receive-sc-compile

# Ensure both kof (SSH push) and gitea (Gitea push) can write to /var/www/html/kryštof/sc/
sudo touch /var/www/html/kryštof/sc/.catalog.lock
sudo chgrp -R gitea /var/www/html/kryštof/sc/synthdefs /var/www/html/kryštof/sc/sketches /var/www/html/kryštof/sc/catalog.json /var/www/html/kryštof/sc/.catalog.lock
sudo chmod 2775 /var/www/html/kryštof/sc /var/www/html/kryštof/sc/synthdefs /var/www/html/kryštof/sc/sketches
sudo chgrp gitea /var/www/html/kryštof/sc
sudo chmod 0664 /var/www/html/kryštof/sc/catalog.json /var/www/html/kryštof/sc/.catalog.lock

ls -la /usr/local/bin/sc-compile-incoming.py /home/kof/repos/sc.git/hooks/post-receive.d/20-compile-synthdefs
EOF
echo "[install] done."
