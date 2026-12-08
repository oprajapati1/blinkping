#!/usr/bin/env bash
# Copy the watcher to a Linux server and install it as a systemd service (not started).
#
#   deploy/deploy.sh user@host               # first install, or update code/config
#   deploy/deploy.sh user@host --push-token  # also overwrite the server's token.json
#
# token.json is only copied when the server has none: the server rotates its refresh
# token, so the Mac's copy goes stale once the server has been running.
set -euo pipefail

TARGET="${1:?usage: deploy.sh user@host [--push-token]}"
PUSH_TOKEN="${2:-}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/blinkwatch

for f in blink_watch.py config.json request.curl token.json deploy/blinkwatch.service; do
  [ -f "$HERE/$f" ] || { echo "missing $f" >&2; exit 1; }
done

STAGE=$(ssh "$TARGET" 'mktemp -d')
scp -q "$HERE/blink_watch.py" "$HERE/config.json" "$HERE/request.curl" \
       "$HERE/token.json" "$HERE/deploy/blinkwatch.service" "$TARGET:$STAGE/"

ssh "$TARGET" "STAGE=$STAGE DEST=$DEST PUSH_TOKEN='$PUSH_TOKEN' bash -s" <<'REMOTE'
set -euo pipefail
command -v python3 >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq python3; }
id blinkwatch >/dev/null 2>&1 || sudo useradd --system --home-dir "$DEST" --shell /usr/sbin/nologin blinkwatch
sudo install -d -o blinkwatch -g blinkwatch -m 700 "$DEST"
sudo install -o blinkwatch -g blinkwatch -m 644 "$STAGE/blink_watch.py" "$DEST/"
for f in config.json request.curl; do
  sudo install -o blinkwatch -g blinkwatch -m 600 "$STAGE/$f" "$DEST/"
done
if [ "$PUSH_TOKEN" = "--push-token" ] || ! sudo test -f "$DEST/token.json"; then
  sudo install -o blinkwatch -g blinkwatch -m 600 "$STAGE/token.json" "$DEST/"
  echo "token.json installed"
else
  echo "token.json kept (server copy is newer; use --push-token to overwrite)"
fi
sudo install -m 644 "$STAGE/blinkwatch.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable blinkwatch >/dev/null 2>&1
rm -rf "$STAGE"
python3 --version
echo "installed to $DEST (service enabled, not started)"
REMOTE
