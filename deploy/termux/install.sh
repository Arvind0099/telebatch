#!/usr/bin/env bash
# Sets TeleBatch up in Termux on an Android phone, or brings it up to date.
# Running it again is safe. In Termux (from F-Droid or GitHub, not Google Play):
#
#   pkg upgrade
#   pkg install git
#   git clone https://github.com/Arvind0099/telebatch ~/telebatch
#   bash ~/telebatch/deploy/termux/install.sh            # add --service to start it with Termux
#
# What it does: Termux packages (Python, ffmpeg, node for YouTube, a C
# compiler for the packages that have no ready build for Android), a virtual
# environment in .venv that also sees Termux's own psutil, the requirements
# without uvloop and deno, and .env from .env.example (first time only).
#
# Options:
#   --service    run it as a termux-services service (sv up/down telebatch)
#   --upgrade    also upgrade the Python packages
set -euo pipefail

app_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
venv=$app_dir/.venv
service=no upgrade=no

usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'; }
for arg in "$@"; do
  case $arg in
    --service) service=yes ;;
    --upgrade) upgrade=yes ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

case ${PREFIX:-} in
  *com.termux*) ;;
  *) die "this script is for Termux on Android. Elsewhere: docs/DEPLOY.md" ;;
esac
[ -f "$app_dir/telebatch/__main__.py" ] || die "$app_dir is not a TeleBatch folder"

# ── 1. Termux packages ──────────────────────────────────────────────
say "Termux packages"
# python-psutil: Termux's build. psutil's own source refuses to build on Android.
# clang, make, pkg-config, libffi, openssl: aiohttp, PyTgCrypto, brotli and
# pycryptodomex compile their C parts on the phone (once, a few minutes).
# tmux: keeps the bot running after you close the Termux window.
packages=(python python-pip python-psutil ffmpeg git clang make pkg-config libffi openssl tmux)
# yt-dlp needs JavaScript for YouTube: node 22 or newer will do (or deno).
node_ok() { command -v node >/dev/null && node -e 'process.exit(+process.versions.node.split(".")[0] < 22)'; }
if ! command -v deno >/dev/null && ! node_ok; then
  if command -v node >/dev/null; then
    echo "node $(node --version) is older than 22: install 'nodejs-lts' or 'nodejs' yourself (they replace each other)"
  else
    packages+=(nodejs-lts)
  fi
fi
[ "$service" = yes ] && packages+=(termux-services)
pkg install -y "${packages[@]}"

python=$PREFIX/bin/python
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or newer is needed: pkg upgrade"

# ── 2. Python packages ──────────────────────────────────────────────
say "Virtual environment $venv"
# --system-site-packages: the venv uses Termux's psutil instead of building one.
if [ -e "$venv" ] && ! "$venv/bin/python" -c 'import psutil' 2>/dev/null; then
  echo "unusable, made again"
  rm -rf "$venv"
fi
[ -x "$venv/bin/python" ] || "$python" -m venv --system-site-packages "$venv"
requirements=$(mktemp)
# uvloop doesn't build on Android; asyncio's own loop runs instead (the log says so).
# psutil is Termux's (above): pip --upgrade would otherwise try to build a newer one.
# deno, yt-dlp's extra, has no build for Android: node (above) runs YouTube's JavaScript.
grep -v -i -E '^(uvloop|psutil)\b' "$app_dir/requirements.txt" |
  sed -E 's/^(yt-dlp\[[^]]*),deno\]/\1]/' >"$requirements"
pip=("$venv/bin/python" -m pip --disable-pip-version-check)
flags=()
[ "$upgrade" = yes ] && flags+=(--upgrade)
if ! "${pip[@]}" install "${flags[@]}" -r "$requirements"; then
  # Without a working compiler: the pure-Python versions of aiohttp and its helpers.
  echo "Building the C parts failed; trying the pure-Python versions"
  AIOHTTP_NO_EXTENSIONS=1 MULTIDICT_NO_EXTENSIONS=1 YARL_NO_EXTENSIONS=1 FROZENLIST_NO_EXTENSIONS=1 \
    PROPCACHE_NO_EXTENSIONS=1 "${pip[@]}" install "${flags[@]}" -r "$requirements"
fi
rm -f "$requirements"
echo "yt-dlp $("$venv/bin/python" -m yt_dlp --version)"

# ── 3. settings ─────────────────────────────────────────────────────
say "Settings"
if [ ! -f "$app_dir/.env" ]; then
  cp "$app_dir/.env.example" "$app_dir/.env"
  cat >>"$app_dir/.env" <<'EOF'

# added by deploy/termux/install.sh: the dashboard only for this phone's browser,
# one video at a time (phones are small servers)
HOST=127.0.0.1
HEAVY_SLOTS=1
EOF
  echo "created $app_dir/.env: fill it in (nano $app_dir/.env)"
fi
chmod 600 "$app_dir/.env"

# ── 4. termux-services (optional) ───────────────────────────────────
if [ "$service" = yes ]; then
  say "Service 'telebatch'"
  svc=$PREFIX/var/service/telebatch
  if [ ! -d "$svc" ]; then
    # "down": the service manager leaves it stopped until sv-enable (.env isn't filled in yet)
    mkdir -p "$svc/log"
    touch "$svc/down"
  fi
  cat >"$svc/run" <<EOF
#!$PREFIX/bin/sh
# made by deploy/termux/install.sh
cd "$app_dir" || exit 1
# Android stops a sleeping phone's apps; the wake lock keeps Termux awake.
termux-wake-lock
exec 2>&1
exec "$venv/bin/python" -m telebatch
EOF
  chmod 755 "$svc/run"
  ln -sf "$PREFIX/share/termux-services/svlogger" "$svc/log/run"
  echo "Close Termux completely and open it again (the service manager starts with it), then:"
  echo "  sv-enable telebatch      # starts now and whenever Termux starts (sv-disable: no more)"
  echo "  sv down telebatch        # stops it; the queue continues at the next start"
  echo "  tail -f $PREFIX/var/log/sv/telebatch/current"
fi

say "Done"
cat <<EOF
1. Fill in $app_dir/.env (nano or any editor)
2. Test:   cd $app_dir && .venv/bin/python -m telebatch check
3. Run:    termux-wake-lock; tmux new -s bot "cd $app_dir && .venv/bin/python -m telebatch"
           (leave tmux with Ctrl+B then D; back with: tmux attach -t bot)
4. Dashboard: http://127.0.0.1:8080 in the phone's browser
Android may still stop Termux: Settings, Apps, Termux, Battery: Unrestricted. More in docs/DEPLOY.md.
EOF
