#!/usr/bin/env bash
# Sets up the rss2mm environment (venv + deps + headless Chromium).
# Usage: ./install.sh
#
# Works unprivileged: system libraries are extracted from .deb packages
# into .sysroot/ (consumed via LD_LIBRARY_PATH, no root needed).
#
# NOTE: do NOT copy .venv between machines — recreate it here with this script.
set -euo pipefail
cd "$(dirname "$0")"

ROOT="$(pwd)"
# uv's default cache (~/.cache/uv) may be root-owned/unwritable
export UV_CACHE_DIR="${UV_CACHE_DIR:-$ROOT/.uv-cache}"
UV="${UV:-$HOME/.local/bin/uv}"
if [ ! -x "$UV" ]; then UV="$(command -v uv || true)"; fi
if [ -z "${UV:-}" ] || [ ! -x "$UV" ]; then
    echo "error: uv not found (looked in \$HOME/.local/bin and PATH)" >&2
    echo "  install: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
fi

# Browsers + sysroot live inside the repo (home dir may be unwritable)
export PLAYWRIGHT_BROWSERS_PATH="${ROOT}/.pwbrowsers"
SYSROOT="${ROOT}/.sysroot"

echo "==> uv: $("$UV" --version)"

# 1. Virtual environment (detect copied/broken venv)
if [ -d .venv ] && ! .venv/bin/python -c "import sys" >/dev/null 2>&1; then
    echo "==> .venv looks broken (copied between machines?) — recreating"
    rm -rf .venv
fi
[ -d .venv ] || { echo "==> creating .venv"; "$UV" venv .venv --python "${PYTHON_VERSION:-3.12}"; }

# 2. Python dependencies
echo "==> installing requirements.txt"
"$UV" pip install -p .venv/bin/python -r requirements.txt

# 3. Playwright Chromium (no-op if already present)
echo "==> checking Playwright Chromium"
.venv/bin/playwright install chromium || {
    echo "error: playwright install chromium failed" >&2
    exit 1
}

# 4. System libraries for headless Chromium.
#    root/sudo: prefer playwright install-deps. Unprivileged: fetch .debs.
if [ "$(id -u)" = "0" ] || command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    echo "==> installing system deps via playwright install-deps"
    .venv/bin/playwright install-deps chromium || true
else
    echo "==> no root: fetching Chromium runtime libs into ${SYSROOT}"
    .venv/bin/python fetch_syslibs.py
fi

# 5. Smoke test: imports + headless launch
#    (lib dir comes from fetch_syslibs so install/run agree on the arch)
LIBDIR="$(PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c 'import fetch_syslibs; print(fetch_syslibs.LIBDIR)' 2>/dev/null || echo x86_64-linux-gnu)"
echo "==> smoke test"
if LD_LIBRARY_PATH="${SYSROOT}/usr/lib/${LIBDIR}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
   .venv/bin/python - <<'EOF'
import pyotp
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto("https://example.com", timeout=30000)
    assert "Example" in page.title(), page.title()
    browser.close()
print("pyotp + chromium launch OK, can reach the network")
EOF
then
    :
else
    cat >&2 <<HINT

hint: Chromium failed to launch — a runtime library is still missing.
  Re-run ./install.sh and check the "missing:" / "STILL MISSING" lines above.
HINT
    exit 1
fi

echo
echo "Done. Run the tool with:"
echo "  ./run.sh            # check feeds once (cron entry point)"
echo "  .venv/bin/python rss2mm.py -c config.json -v"
