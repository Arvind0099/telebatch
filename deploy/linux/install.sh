#!/usr/bin/env bash
# Installs TeleBatch as a systemd service on Ubuntu or Debian, or brings an
# existing install up to date. Running it again is safe: every step looks
# first and changes only what is missing or old.
#
#   sudo git clone https://github.com/Arvind0099/telebatch /opt/telebatch
#   sudo /opt/telebatch/deploy/linux/install.sh
#
# What it does: system packages (Python 3.11+, ffmpeg, git), deno for
# YouTube, a "telebatch" system account, a virtual environment in .venv with
# the requirements, .env from .env.example (first time only), the data
# folder, and the systemd unit from deploy/telebatch.service.
#
# Options:
#   --no-deno    no JavaScript runtime (YouTube then gives only some formats)
#   --upgrade    also upgrade the Python packages and deno (update.sh uses it)
#   --restart    restart the service if it runs (update.sh uses it)
#   --no-start   don't start the service
# Environment:
#   TELEBATCH_USER  the service account (default: telebatch)
set -euo pipefail

app_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
svc_user=${TELEBATCH_USER:-telebatch}
unit=/etc/systemd/system/telebatch.service
venv=$app_dir/.venv
want_deno=yes upgrade=no restart=no start=yes

usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'; }
for arg in "$@"; do
  case $arg in
    --no-deno) want_deno=no ;;
    --upgrade) upgrade=yes ;;
    --restart) restart=yes ;;
    --no-start) start=no ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run it as root: sudo $0"
command -v apt-get >/dev/null || die "this script is for Ubuntu and Debian (apt-get). Elsewhere: Docker, docs/DEPLOY.md"
command -v systemctl >/dev/null || die "systemd is needed"
[ -f "$app_dir/telebatch/__main__.py" ] || die "$app_dir is not a TeleBatch folder"
case $app_dir in
  /home/* | /root/*) die "$app_dir is inside a home folder, which the service account can't read. Clone to /opt/telebatch" ;;
esac

# ── 1. system packages ──────────────────────────────────────────────
say "System packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# unzip: deno's installer unpacks with it
apt-get install -y -qq --no-install-recommends python3 python3-venv ffmpeg git curl ca-certificates unzip >/dev/null

new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; }
pick_python() {
  local candidate
  for candidate in python3 python3.13 python3.12 python3.11; do
    if command -v "$candidate" >/dev/null && new_enough "$candidate"; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}
if ! python=$(pick_python); then
  # Ubuntu 22.04 ships 3.10 but has 3.11 as an extra package.
  apt-get install -y -qq --no-install-recommends python3.11 python3.11-venv >/dev/null 2>&1 || true
  python=$(pick_python) || die "Python 3.11 or newer is needed and apt has none. Use Docker (docs/DEPLOY.md) or a newer release"
fi
version=$("$python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
if ! "$python" -c 'import ensurepip, venv' 2>/dev/null; then
  apt-get install -y -qq --no-install-recommends "python$version-venv" >/dev/null
fi
echo "Python $version ($python), $(ffmpeg -version | head -n 1 | cut -d ' ' -f 1-3)"

# ── 2. the account the service runs as ──────────────────────────────
say "Service account '$svc_user'"
if id -u "$svc_user" >/dev/null 2>&1; then
  echo "exists"
else
  useradd --system --home-dir "$app_dir" --no-create-home --shell /usr/sbin/nologin "$svc_user"
  echo "created"
fi

# ── 3. Python packages ──────────────────────────────────────────────
say "Virtual environment $venv"
# A venv dies with the Python it was made from (after a release upgrade): start again.
if [ -e "$venv" ] && ! new_enough "$venv/bin/python"; then
  echo "unusable, made again"
  rm -rf "$venv"
fi
[ -x "$venv/bin/python" ] || "$python" -m venv "$venv"
pip=("$venv/bin/python" -m pip --disable-pip-version-check --quiet)
"${pip[@]}" install --upgrade pip
if [ "$upgrade" = yes ]; then
  "${pip[@]}" install --upgrade -r "$app_dir/requirements.txt"
else
  "${pip[@]}" install -r "$app_dir/requirements.txt"
fi
"$venv/bin/python" -m compileall -q "$app_dir/telebatch" >/dev/null || true  # the service may not write here
echo "yt-dlp $("$venv/bin/python" -m yt_dlp --version)"

# ── 4. deno: the JavaScript runtime yt-dlp uses for YouTube ─────────
# From deno's official installer (https://docs.deno.com/runtime/getting_started/installation/).
# It downloads one release zip from dl.deno.land and unpacks the single
# "deno" program into $DENO_INSTALL/bin, here /usr/local/bin. CI=true skips
# its optional step that edits your shell's profile. Node 22 or newer works
# too: JS_RUNTIMES=auto (the default) finds whichever is installed.
install_deno() {
  local script
  script=$(mktemp)
  curl -fsSL https://deno.land/install.sh -o "$script"
  CI=true DENO_INSTALL=/usr/local sh "$script" >/dev/null
  rm -f "$script"
}
if [ "$want_deno" = yes ]; then
  say "deno (JavaScript for YouTube)"
  if [ -x "$venv/bin/deno" ]; then
    echo "comes with the requirements: $("$venv/bin/deno" --version | head -n 1)"
  elif [ -x /usr/local/bin/deno ] && [ "$upgrade" = no ]; then
    /usr/local/bin/deno --version | head -n 1
  elif command -v deno >/dev/null && [ "$(command -v deno)" != /usr/local/bin/deno ]; then
    echo "found $(command -v deno): $(deno --version | head -n 1)"
  else
    case $(uname -m) in
      x86_64 | aarch64)
        install_deno
        /usr/local/bin/deno --version | head -n 1 ;;
      *) echo "deno has no build for $(uname -m): install node 22 or newer instead" ;;
    esac
  fi
fi

# ── 5. settings and data ────────────────────────────────────────────
say "Settings and data"
if [ ! -f "$app_dir/.env" ]; then
  cp "$app_dir/.env.example" "$app_dir/.env"
  cat >>"$app_dir/.env" <<'EOF'

# added by deploy/linux/install.sh: the dashboard listens on this machine only.
# Reach it through HTTPS (Caddy, docs/DEPLOY.md) or an SSH tunnel.
HOST=127.0.0.1
EOF
  echo "created $app_dir/.env from .env.example"
fi
# root owns the settings, the service may only read them
chown "root:$svc_user" "$app_dir/.env"
chmod 640 "$app_dir/.env"
install -d -o "$svc_user" -g "$svc_user" -m 750 "$app_dir/data"
chown -R "$svc_user:$svc_user" "$app_dir/data"

# ── 6. the systemd unit ─────────────────────────────────────────────
say "systemd unit $unit"
escaped=$(printf '%s' "$app_dir" | sed 's/[&#\\]/\\&/g')
rendered=$(mktemp)
sed -e "s#/opt/telebatch#$escaped#g" -e "s#^User=.*#User=$svc_user#" "$app_dir/deploy/telebatch.service" >"$rendered"
changed=no
if ! cmp -s "$rendered" "$unit"; then
  install -m 644 "$rendered" "$unit"
  systemctl daemon-reload
  changed=yes
  echo "written"
else
  echo "unchanged"
fi
rm -f "$rendered"
systemctl enable --quiet telebatch

# ── 7. start ────────────────────────────────────────────────────────
filled=yes
for key in API_ID API_HASH BOT_TOKEN OWNER_ID STORAGE_CHAT; do
  grep -Eq "^[[:space:]]*$key=[^[:space:]#]" "$app_dir/.env" || filled=no
done
if [ "$filled" = no ]; then
  say "Almost done"
  echo "Fill in $app_dir/.env (API_ID, API_HASH, BOT_TOKEN, OWNER_ID, STORAGE_CHAT), then:"
  echo "  sudo systemctl start telebatch"
elif [ "$start" = yes ]; then
  if systemctl is-active --quiet telebatch; then
    if [ "$restart" = yes ] || [ "$changed" = yes ]; then
      systemctl restart telebatch  # the queue is saved on stop and continues
      echo "restarted"
    fi
  else
    systemctl start telebatch
  fi
fi

say "Done"
cat <<EOF
Status:     systemctl status telebatch
Log:        journalctl -u telebatch -f
Test:       cd $app_dir && sudo -u $svc_user .venv/bin/python -m telebatch check
Dashboard:  only on this machine (HOST=127.0.0.1). From your computer:
              ssh -L 8080:127.0.0.1:8080 you@this-server   then open http://localhost:8080
            or HTTPS with Caddy (docs/DEPLOY.md)
Update:     sudo $app_dir/deploy/linux/update.sh
EOF
