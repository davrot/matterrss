# rss2mm

Checks RSS/Atom feeds and posts **new** items to a Mattermost channel.
Intended to be called from cron.

chat.uni-bremen.de only allows **SAML SSO** (username/password login is
disabled), so authenticating requires the university SSO flow including the
ZFN 2FA step. That is handled headlessly with Playwright; the 2FA code is
computed locally from the TOTP secret (no interactive step). The resulting
Mattermost session token is cached, so routine cron runs normally don't need
to re-login at all.

## Setup

```sh
./install.sh          # venv + deps + headless Chromium (works unprivileged)
cp config.example.json config.json   # then fill in your credentials
./run.sh --check    # verify the cached Mattermost token
./run.sh -c config.json -v           # one manual run
```

### config.json (gitignored)

```json
{
  "mattermost": {
    "base_url": "https://chat.uni-bremen.de",
    "username": "YOUR-USERNAME",
    "password": "YOUR-PASSWORD",
    "totp_secret": "YOUR-2FA-TOTP-SECRET",
    "team": "uni-bremen",
    "channel": "security_rss",
    "channel_id": null
  },
  "token_file": "~/.local/state/rss2mm/mattermost_token.json",
  "feeds": [
    { "name": "heise security", "url": "https://www.heise.de/security/feed.xml" }
  ],
  "state_file": "~/.local/state/rss2mm/state.json",
  "timeout": 30,
  "max_items_per_run": 20,
  "include_summary": false
}
```

| Key | Meaning |
|---|---|
| `mattermost.base_url` | Mattermost server URL |
| `mattermost.username` / `password` | SSO (edu) credentials |
| `mattermost.totp_secret` | 2FA TOTP secret used to compute the ZFN code |
| `mattermost.team` / `channel` | team + channel name (resolved on first run) |
| `mattermost.channel_id` | optional — pin the channel id to skip resolution |
| `token_file` | where the cached Mattermost session token is stored |
| `feeds` | list of `{name, url}`; RSS 2.0 and Atom supported |
| `state_file` | where seen item IDs are stored |
| `timeout` | HTTP timeout in seconds (default 30) |
| `max_items_per_run` | cap on items posted per feed per run (default 20) |
| `include_summary` | append the item description/summary (default false) |

The config path can also be set via the `RSS2MM_CONFIG` environment variable.

> **Note:** the SSO account must be a member of the target team to post. If the
> account is not yet in the team, join it once (the `uni-bremen` team allows
> open invite), otherwise channel resolution will 404.

## Files

- `rss2mm.py` — the feed checker + poster (stdlib only for the feed/API part).
- `mm_sso.py` — headless SSO login (Shibboleth + ZFN 2FA) and token cache.
- `install.sh` — environment setup (venv, deps, Chromium, system libs).
- `run.sh` — cron entry point (sets browser/sysroot env, forwards args).
- `fetch_syslibs.py` — pulls Chromium runtime `.deb`s into `.sysroot/` when
  running unprivileged (no root needed). Resolves the host's suite/mirror from
  `/etc/os-release` + apt sources; override with `RSS2MM_SUITE` / `RSS2MM_MIRROR`.

## Cron

Example — check every 15 minutes, logs to `~/.local/state/rss2mm/cron.log`:

```cron
*/15 * * * * /path/to/matterrss/run.sh >> ~/.local/state/rss2mm/cron.log 2>&1
```

## How login works

1. `GET /login/sso/saml` → Shibboleth IdP (idp.uni-bremen.de).
2. Submit the "Loading Session Information" intermediate form.
3. Fill `#username` / `#password`, submit.
4. ZFN 2FA: compute the TOTP code from `totp_secret` (pyotp) and submit
   `#fudis_otp_input`. If rejected, restart the challenge once.
5. Accept the Shibboleth consent page, land back in Mattermost logged in.
6. Read the session token (cookie `MMAUTHTOKEN` on newer servers,
   `MmatmToken` on older ones) and cache it in `token_file`.

Routine runs reuse the cached token. If it has expired (HTTP 401), a fresh
browser login is triggered automatically.

## Behavior & exit codes

- Items are identified by RSS `guid` (or Atom `id`), falling back to link/title.
- Seen IDs are kept per feed (bounded to the newest 2000).
- If posting fails, the items are **not** marked as seen and are retried next run.
- A feed that fails to fetch/parse is reported to stderr; the other feeds
  are still processed.
- Exit 0 = at least one feed checked successfully; exit 1 = no feed could be
  checked (e.g. bad config / network down).

## Message format

```
### New from heise security

[**Android 18 soll kontaktloses Bezahlen sicherer machen**](https://www.heise.de/news/...)
```

The item title is the link text (no separate URL line). Multiple new items
are grouped into one message per feed.
