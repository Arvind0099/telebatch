#!/bin/sh
# Sites change often and old yt-dlp versions stop working, so the newest one is
# fetched on every start, next to the one in the image (which stays as the
# fallback; nothing needs to be writable). UPDATE_YTDLP=false skips this.
if [ "${UPDATE_YTDLP:-true}" = "true" ]; then
  fresh="${TMPDIR:-/tmp}/yt-dlp"
  rm -rf "$fresh"
  if timeout 40 pip install --quiet --no-cache-dir --disable-pip-version-check --target "$fresh" "yt-dlp[default]"; then
    export PYTHONPATH="$fresh${PYTHONPATH:+:$PYTHONPATH}"
  else
    rm -rf "$fresh"
    echo "yt-dlp was not updated; using the version of the image" >&2
  fi
fi
exec "$@"
