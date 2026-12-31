#!/usr/bin/env bash
# Weekly data refresh — cron, Monday 05:00 America/New_York.
# fetch_models.py (OpenRouter + LiteLLM) + fetch_plans.py (provider pages,
# z.ai glm-5.3-flash extraction with free/1min fallbacks). Commit+push
# when data changed; push = GitHub Pages deploy.
set -euo pipefail
cd "$(dirname "$0")"
exec 9>/tmp/aisite-update.lock
flock -n 9 || { echo "$(date -Is) update already running; skipping"; exit 0; }
mkdir -p logs
echo "=== update start $(date -Is) ==="
python3 fetch_models.py
python3 fetch_plans.py
if git diff --quiet -- data/ site/; then
  echo "STATUS:no-changes"
else
  git add data/ site/
  git commit -m "weekly data refresh $(date +%F)

Co-Authored-By: Claude Sonnet 4.6 (1M context) <noreply@anthropic.com>"
  git push origin main
  echo "STATUS:pushed"
fi
echo "=== update done $(date -Is) ==="
