#!/usr/bin/env bash
# Brings an install from deploy/linux/install.sh up to date: the newest code
# (git pull), the newest yt-dlp and packages, then a restart. The queue is
# saved when the service stops and continues after the restart.
#
#   sudo /opt/telebatch/deploy/linux/update.sh
#   sudo /opt/telebatch/deploy/linux/update.sh --yt-dlp   only yt-dlp (sites change often)
#
# A weekly yt-dlp update from root's crontab (sudo crontab -e):
#   0 5 * * 1  /opt/telebatch/deploy/linux/update.sh --yt-dlp >/dev/null
set -euo pipefail

app_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
[ "$(id -u)" -eq 0 ] || { echo "run it as root: sudo $0" >&2; exit 1; }

if [ "${1:-}" = "--yt-dlp" ]; then
  python=$app_dir/.venv/bin/python
  [ -x "$python" ] || { echo "no $app_dir/.venv: run deploy/linux/install.sh first" >&2; exit 1; }
  before=$("$python" -m yt_dlp --version)
  # [default] brings yt-dlp-ejs, YouTube's challenge solver, in the version this yt-dlp expects
  "$python" -m pip install --quiet --disable-pip-version-check --upgrade "yt-dlp[default]"
  after=$("$python" -m yt_dlp --version)
  if [ "$before" != "$after" ]; then
    echo "yt-dlp $before -> $after"
    if systemctl is-active --quiet telebatch; then
      systemctl restart telebatch
    fi
  fi
  exit 0
fi

if [ -d "$app_dir/.git" ]; then
  # safe.directory: the folder may belong to another account than root
  git -c safe.directory="$app_dir" -C "$app_dir" pull --ff-only
fi
# The new code may come with a new install.sh: run that one.
exec "$app_dir/deploy/linux/install.sh" --upgrade --restart "$@"
