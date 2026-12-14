"""Mattermost SSO login (Shibboleth + ZFN 2FA) for chat.uni-bremen.de.

chat.uni-bremen.de only allows SAML SSO (EnableSignInWithUsername=false), so
plain username/password login is impossible. We drive the real browser login
headlessly with Playwright, exactly like the login_breaker project does for
eLearning:

  /login/sso/saml -> IdP (idp.uni-bremen.de) username/password
  -> ZFN 2FA (one_time_password, TOTP auto-filled from totp_secret)
  -> Shibboleth consent -> back to Mattermost logged in.

The Mattermost session token (MmatmToken cookie) is cached so that cron runs
don't need to re-login on every run; re-login happens automatically on 401.

Usage:
  mm_sso.py -c config.json          # force login, store token
  mm_sso.py -c config.json --check  # verify the cached token (no browser)
  mm_sso.py -c config.json --login --check
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
# keep repo-local browser path (home dir may be unwritable)
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BASE_DIR / ".pwbrowsers"))
# sysroot libs + fontconfig (created by ./install.sh when running unprivileged)
_SYSROOT_LIB = str(BASE_DIR / ".sysroot" / "usr" / "lib" / "x86_64-linux-gnu")
if os.path.isdir(_SYSROOT_LIB) and _SYSROOT_LIB not in os.environ.get("LD_LIBRARY_PATH", ""):
    os.environ["LD_LIBRARY_PATH"] = _SYSROOT_LIB + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")
_fc = BASE_DIR / ".sysroot" / "etc" / "fonts" / "fonts.conf"
if _fc.exists():
    os.environ.setdefault("FONTCONFIG_FILE", str(_fc))

DEFAULT_TOKEN_FILE = os.path.expanduser("~/.local/state/rss2mm/mattermost_token.json")


class LoginError(RuntimeError):
    pass


def _mm_cfg(cfg: dict) -> dict:
    mm = cfg.get("mattermost") or {}
    if "base_url" not in mm or not mm.get("username") or not mm.get("password"):
        raise SystemExit("config: mattermost.base_url/username/password are required")
    if not mm.get("totp_secret"):
        raise SystemExit("config: mattermost.totp_secret is required (2FA TOTP secret)")
    return mm


def _totp(secret: str) -> str:
    import pyotp
    return pyotp.TOTP(secret).now()


def _accept_consent(page, cfg) -> bool:
    """Shibboleth information-release consent page. Returns True if handled."""
    try:
        if page.locator('input[name="_shib_idp_consentOptions"]').count() > 0:
            page.locator("#_shib_idp_doNotRememberConsent").check(timeout=2000)
            page.locator('button[name="_eventId_proceed"]').click(timeout=5000)
            return True
    except Exception:
        pass
    return False


def _fill_2fa(page, code: str) -> None:
    sel = (
        "#fudis_otp_input",
        'input[name="fudis_otp_input"]',
        'input[name="one_time_password"]',
        'input[name*="one_time" i]',
        'input[name*="otp" i]',
        'input[name*="totp" i]',
        'input[type="tel"]',
        'input[inputmode="numeric"]',
    )
    for s in sel:
        loc = page.locator(s).first
        try:
            if loc.count() > 0:
                loc.wait_for(state="visible", timeout=5000)
                loc.fill(code)
                page.evaluate(
                    """() => {
                        const f = document.querySelector('form');
                        const b = f.querySelector('button[name="_eventId_proceed"], button[type=submit], input[type=submit]');
                        if (b) b.click(); else f.submit();
                    }"""
                )
                return
        except Exception:
            continue
    raise LoginError("2FA input not found on page")


def _has_form(page) -> bool:
    try:
        return page.locator("form").count() > 0
    except Exception:
        return False


def _is_loading_session_page(page) -> bool:
    """IdP 'Loading Session Information' intermediate page: a POST form whose
    only action is a hidden _eventId_proceed (the ZFN 2FA form has a *button*
    named _eventId_proceed, so this won't match it)."""
    try:
        return page.locator('form input[name="_eventId_proceed"][type="hidden"]').count() > 0
    except Exception:
        return False


def _submit_form(page) -> bool:
    """Submit the page's first form via JS (the IdP 'Loading Session Information'
    page is a plain POST form with a Continue button, not auto-submitted)."""
    try:
        return bool(page.evaluate("() => { const f = document.querySelector('form'); if (f) { f.submit(); return true; } return false; }"))
    except Exception:
        return False


def browser_login(mm: dict, timeout_s: int = 90) -> str:
    """Run the full SSO login; return the Mattermost session token."""
    from playwright.sync_api import sync_playwright

    base = mm["base_url"].rstrip("/")
    deadline = time.monotonic() + timeout_s
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        try:
            page.goto(f"{base}/login/sso/saml", wait_until="domcontentloaded", timeout=30000)

            while time.monotonic() < deadline:
                url = page.url
                if url.startswith(base):
                    # back at Mattermost — logged in?
                    try:
                        page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        pass
                    tok = _mm_token(page.context)
                    if tok:
                        browser.close()
                        return tok
                    raise LoginError("back at Mattermost but no session token (login failed?)")

                if _accept_consent(page, mm):
                    page.wait_for_timeout(500)
                    continue

                # IdP "Loading Session Information" intermediate page:
                # plain POST form, just submit it (click Continue).
                if _is_loading_session_page(page):
                    if _submit_form(page):
                        page.wait_for_timeout(1500)
                        continue

                # IdP username/password form
                try:
                    has_user = page.locator("#username").first.count() > 0 and page.locator("#username").first.is_visible()
                except Exception:
                    has_user = False
                if has_user:
                    page.fill("#username", mm["username"])
                    page.fill("#password", mm["password"])
                    page.locator('button[name="_eventId_proceed"]').click(timeout=5000)
                    page.wait_for_timeout(1000)
                    continue

                # ZFN 2FA
                if _has_2fa_input(page):
                    try:
                        code = _totp(mm["totp_secret"])
                    except Exception as exc:
                        raise LoginError(f"TOTP computation failed: {exc}") from exc
                    _fill_2fa(page, code)
                    page.wait_for_timeout(2000)
                    if _has_2fa_input(page):
                        # rejected — restart challenge once
                        restart = page.locator('button[name="_eventId_FudisCrRestart"]').first
                        if restart.count() > 0 and restart.is_visible():
                            restart.click(timeout=3000)
                            page.wait_for_timeout(1500)
                            _fill_2fa(page, _totp(mm["totp_secret"]))
                        else:
                            raise LoginError("2FA code rejected")
                    continue

                page.wait_for_timeout(500)
            raise LoginError(f"timed out after {timeout_s}s waiting for SSO login to finish")
        finally:
            browser.close()


def _has_2fa_input(page) -> bool:
    for s in ("#fudis_otp_input", 'input[name="one_time_password"]', 'input[name*="one_time" i]',
              'input[name*="totp" i]', 'input[name*="otp" i]', 'input[type="tel"]'):
        try:
            loc = page.locator(s).first
            if loc.count() > 0 and loc.is_visible():
                return True
        except Exception:
            pass
    return False


def _mm_token(context) -> str | None:
    # cookie name varies by Mattermost version: MMAUTHTOKEN (new) / MmatmToken (old)
    for c in context.cookies():
        if c["name"] in ("MMAUTHTOKEN", "MmatmToken"):
            return c["value"]
    return None


def load_token(path: str) -> dict | None:
    try:
        return json.loads(Path(os.path.expanduser(path)).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_token(path: str, token: str, base_url: str) -> None:
    p = Path(os.path.expanduser(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"token": token, "base_url": base_url, "saved_at": time.time()}))
    os.chmod(p, 0o600)


def token_valid(base_url: str, token: str, timeout: int = 15) -> bool:
    import urllib.request
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/v4/users/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def get_token(cfg: dict, force: bool = False, token_file: str | None = None) -> str:
    """Return a valid Mattermost session token, logging in if needed."""
    mm = _mm_cfg(cfg)
    base = mm["base_url"].rstrip("/")
    path = token_file or cfg.get("token_file") or DEFAULT_TOKEN_FILE
    if not force:
        cached = load_token(path)
        if cached and cached.get("token") and cached.get("base_url") == base:
            if token_valid(base, cached["token"]):
                return cached["token"]
    token = browser_login(mm)
    save_token(path, token, base)
    return token


def main() -> int:
    ap = argparse.ArgumentParser(description="Mattermost SSO login (Shibboleth + ZFN 2FA)")
    ap.add_argument("-c", "--config", default=os.environ.get("RSS2MM_CONFIG", "config.json"))
    ap.add_argument("--login", action="store_true", help="force a fresh login")
    ap.add_argument("--check", action="store_true", help="only verify the cached token")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    mm = _mm_cfg(cfg)

    if args.check and not args.login:
        cached = load_token(cfg.get("token_file") or DEFAULT_TOKEN_FILE)
        if not cached or not token_valid(mm["base_url"].rstrip("/"), cached["token"]):
            print("token: INVALID or missing")
            return 1
        print("token: valid")
        return 0

    token = get_token(cfg, force=args.login)
    print(f"logged in, token cached ({token[:8]}…)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
