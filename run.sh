#!/usr/bin/env bash
# Cron entry point for rss2mm. Checks all configured feeds once and posts
# new items to the Mattermost channel. Exits 0 unless no feed could be checked.
#
# cron example (every 15 min):
#   */15 * * * * /path/to/matterrss/run.sh >> ~/.local/state/rss2mm/cron.log 2>&1
#
# All arguments are forwarded to rss2mm.py (e.g. -c /etc/rss2mm/config.json -v).
set -euo pipefail
cd "$(dirname "$0")"

export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$PWD/.pwbrowsers}"
# multiarch lib dir, resolved the same way as in install.sh
LIBDIR="$(PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c 'import fetch_syslibs; print(fetch_syslibs.LIBDIR)' 2>/dev/null || echo x86_64-linux-gnu)"
if [ -d ".sysroot/usr/lib/$LIBDIR" ]; then
    export LD_LIBRARY_PATH="$PWD/.sysroot/usr/lib/$LIBDIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
[ -f .sysroot/etc/fonts/fonts.conf ] && export FONTCONFIG_FILE="$PWD/.sysroot/etc/fonts/fonts.conf"

# "run.sh --check" verifies the cached Mattermost token without a browser.
if [ "${1:-}" = "--check" ]; then
    exec .venv/bin/python mm_sso.py -c "${2:-config.json}" --check
fi

if [ "$#" -eq 0 ]; then
    exec .venv/bin/python rss2mm.py -c config.json
fi
exec .venv/bin/python rss2mm.py "$@"
