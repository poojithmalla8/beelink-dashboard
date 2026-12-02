#!/usr/bin/env bash
# Install or update the Beelink dashboard on the server itself.
# Run from a checkout of this repo as the normal (non-root) user; uses sudo for systemd.
#   bash scripts/install.sh            # collectors + local web server
#   bash scripts/install.sh --publish  # also enable the 10-minute GitHub Pages publish timer
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP="${BEELINK_APP:-$HOME/beelink-dashboard}"
RUN_USER="$(id -un)"
PUBLISH=0; [ "${1:-}" = "--publish" ] && PUBLISH=1

mkdir -p "$APP"/{collector,scripts,data,www}
chmod 700 "$APP/data"
rsync -a --delete --exclude __pycache__ "$SRC/collector/" "$APP/collector/"
rsync -a --delete "$SRC/scripts/" "$APP/scripts/"
# Pages: copy the site, then link the live stats file into the folders that read it.
rsync -a --delete --exclude stats.json "$SRC/site/" "$APP/www/"
ln -sfn ../../data/stats.json "$APP/www/analytics/stats.json"
ln -sfn ../../data/stats.json "$APP/www/temp/stats.json"

if [ ! -f "$APP/data/config.env" ]; then
  install -m 600 "$SRC/config.env.example" "$APP/data/config.env"
  echo "Created $APP/data/config.env from the example. Edit it (NTFY_TOPIC etc.)."
fi

tmp="$(mktemp -d)"
for f in "$SRC"/systemd/*.service "$SRC"/systemd/*.timer; do
  sed -e "s#@APP@#$APP#g" -e "s#@USER@#$RUN_USER#g" "$f" > "$tmp/$(basename "$f")"
done
sudo install -m 644 "$tmp"/* /etc/systemd/system/
rm -rf "$tmp"
sudo systemctl daemon-reload
sudo systemctl enable --now beelink-dash-priv.timer beelink-dash-collect.timer \
  beelink-dash-bandwidth.timer beelink-dash-stall.timer beelink-dash-web.service
sudo systemctl restart beelink-dash-web.service
if [ "$PUBLISH" = 1 ]; then
  sudo systemctl enable --now beelink-dash-publish.timer
fi
echo "Installed. Local dashboard: http://$(hostname -I | awk '{print $1}'):8090/"
