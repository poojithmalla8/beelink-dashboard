#!/usr/bin/env bash
# Publish the static dashboard (pages + current stats.json) to a GitHub Pages branch.
#
# Settings come from data/config.env:
#   PUBLISH_REMOTE=git@github-beelink-dash:<owner>/<repo>.git   (SSH alias using a repo-scoped deploy key)
#   PUBLISH_BRANCH=gh-pages                                     (optional, default gh-pages)
# Each run force-pushes ONE fresh commit, so the branch never accumulates history.
# A gitleaks scan and a private-address check run before every push; any finding aborts.
set -euo pipefail
APP="${BEELINK_APP:-$HOME/beelink-dashboard}"
DATA="$APP/data"
OUT="$DATA/publish"
exec 9>"$DATA/publish.lock"
flock -n 9 || { echo "publish already running"; exit 0; }

cfg() { grep -E "^$1=" "$DATA/config.env" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' || true; }
REMOTE="$(cfg PUBLISH_REMOTE)"; BRANCH="$(cfg PUBLISH_BRANCH)"; BRANCH="${BRANCH:-gh-pages}"
[ -n "$REMOTE" ] || { echo "PUBLISH_REMOTE not set in config.env; nothing to publish"; exit 0; }
[ -s "$DATA/stats.json" ] || { echo "no stats.json yet"; exit 1; }

rm -rf "$OUT"; mkdir -p "$OUT"
rsync -aL --exclude '*.bak*' "$APP/www/" "$OUT/"   # -L copies the stats.json symlink targets
touch "$OUT/.nojekyll"
# temp/stats.json is a second copy of analytics/stats.json, but every page tries
# ../analytics/stats.json first, so publish only one copy (saves ~0.8 MB per publish).
if [ -f "$OUT/analytics/stats.json" ] && cmp -s "$OUT/analytics/stats.json" "$OUT/temp/stats.json"; then
  rm -f "$OUT/temp/stats.json"
fi

# 1) Secret scan (gitleaks) of exactly what will be published.
GITLEAKS="$(command -v gitleaks || echo /usr/local/bin/gitleaks)"
"$GITLEAKS" dir "$OUT" --no-banner --redact --exit-code 1 --log-level warn \
  || { echo "gitleaks found something; NOT publishing"; exit 2; }
# 2) No private LAN addresses in public files.
if grep -rEnI '(^|[^0-9.])(192\.168\.[0-9]{1,3}\.[0-9]{1,3}|10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|$)' "$OUT" >/dev/null; then
  echo "private IP address found in publish tree; NOT publishing"; exit 3
fi

cd "$OUT"
git init -q -b "$BRANCH"
git config user.name "beelink-dashboard publisher"
git config user.email "noreply@users.noreply.github.com"
git add -A
git commit -q -m "Publish dashboard $(date -u +%Y-%m-%dT%H:%MZ)"
git push -q -f "$REMOTE" "$BRANCH:$BRANCH"
echo "published to $BRANCH"
