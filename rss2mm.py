#!/usr/bin/env python3
"""rss2mm — check RSS/Atom feeds and post new items to a Mattermost channel.

Designed to be called from cron. Stdlib only (no pip dependencies).

Usage:
    rss2mm.py [-c CONFIG.json] [-v]

Config file (JSON), see config.example.json. Exit codes:
    0  success (even if a single feed failed, if at least one feed was checked)
    1  fatal error (bad config, no feeds checked at all)
"""

import argparse
import gzip
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

USER_AGENT = "rss2mm/1.0 (+https://example.invalid)"
MAX_MESSAGE_LEN = 4000  # Mattermost webhook limit is 4000 chars
MAX_SEEN_IDS = 2000


def log(msg: str, verbose: bool = False) -> None:
    if verbose:
        print(f"[rss2mm] {msg}", file=sys.stderr)


def load_config(path: Path) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    feeds = cfg.get("feeds") or []
    if not feeds:
        raise SystemExit(f"config {path}: no feeds configured")
    for f in feeds:
        if "url" not in f:
            raise SystemExit(f"config {path}: feed entry without 'url': {f!r}")
    mm = cfg.get("mattermost", {})
    if not mm.get("webhook_url") and not (mm.get("base_url") and mm.get("token_file") or (mm.get("base_url") and mm.get("username") and mm.get("totp_secret"))):
        raise SystemExit("config: mattermost.webhook_url or mattermost.base_url+username+totp_secret is required")
    return cfg


def http_get(url: str, timeout: int, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        if resp.headers.get("Content-Encoding", "") == "gzip" or data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return data


def strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def find_children(elem, name: str):
    return [c for c in elem if strip_ns(c.tag) == name]


def child_text(elem, name: str) -> str:
    for c in find_children(elem, name):
        text = (c.text or "").strip()
        if text:
            return text
    return ""


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;?", " ", s)
    s = re.sub(r"&amp;?", "&", s)
    s = re.sub(r"&lt;?", "<", s)
    s = re.sub(r"&gt;?", ">", s)
    s = re.sub(r"&quot;?", '"', s)
    s = re.sub(r"&apos;?", "'", s)
    s = re.sub(r"&#[xX]([0-9a-f]+);", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"&#\d+;", lambda m: chr(int(m.group(0)[2:-1])), s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def parse_feed(data: bytes) -> list[dict]:
    """Parse RSS 2.0 or Atom; return list of {id, title, link, summary, pubdate}."""
    # tolerate a leading BOM / whitespace, or HTML error pages
    data = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    if data[:1] != b"<":
        raise ValueError("response is not XML (feed URL broken or blocked?)")

    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"XML parse error: {e}") from e

    tag = strip_ns(root.tag)
    items = []
    if tag in ("rss", "rdf", "feed"):
        for item in root.iter():
            itag = strip_ns(item.tag)
            if tag == "feed" and itag != "entry":
                continue
            if itag not in ("item", "entry"):
                continue
            link = ""
            title = child_text(item, "title")
            if tag == "feed":  # Atom
                for c in find_children(item, "link"):
                    rel = c.attrib.get("rel", "alternate")
                    if rel == "alternate" or not rel:
                        link = c.attrib.get("href", "")
                        break
                if not link:
                    for c in find_children(item, "link"):
                        link = c.attrib.get("href", "")
                        break
                ident = child_text(item, "id")
                pubdate = child_text(item, "published") or child_text(item, "updated")
            else:  # RSS
                link = child_text(item, "link")
                ident = child_text(item, "guid") or link
                pubdate = child_text(item, "pubDate") or child_text(item, "dc:date")
                if not ident:  # dc:date is in a namespace; child_text only matches bare tags
                    for c in item:
                        if strip_ns(c.tag) == "date":
                            pubdate = pubdate or (c.text or "").strip()
                            break
            summary = child_text(item, "description") or child_text(item, "summary")
            summary = html_to_text(summary)[:280]
            ident = (ident or link or title).strip()
            if not ident:
                continue
            items.append({
                "id": ident,
                "title": html_to_text(title) or "(untitled)",
                "link": (link or "").strip(),
                "summary": summary,
                "pubdate": pubdate,
            })
    else:
        raise ValueError(f"unsupported feed root element <{root.tag}>")
    return items


def load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=0, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _http_json(url: str, timeout: int, headers: dict | None = None,
               data: dict | None = None) -> tuple[int, dict]:
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT,
                 **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        status = e.code
        raw = e.read().decode("utf-8", "replace") if e.fp else ""
    try:
        return status, (json.loads(raw) if raw else {})
    except json.JSONDecodeError:
        return status, {}


def post_webhook(webhook_url: str, message: str, timeout: int) -> None:
    body = json.dumps({"text": message[:MAX_MESSAGE_LEN]}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url, data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if not (200 <= resp.status < 300):
            raise RuntimeError(f"webhook returned HTTP {resp.status}")


class MattermostAPI:
    """Post via the Mattermost REST API using an SSO session token (mm_sso)."""

    def __init__(self, cfg: dict, timeout: int):
        self.cfg = cfg
        self.mm = cfg["mattermost"]
        self.base = self.mm["base_url"].rstrip("/")
        self.timeout = timeout
        self.token: str | None = None
        self.channel_id: str | None = None

    def _get_token(self) -> str:
        if not self.token:
            import mm_sso  # local module; does the Shibboleth+ZFN browser login
            self.token = mm_sso.get_token(self.cfg)
        return self.token

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._get_token()}"}

    def _relogin(self) -> None:
        self.token = None
        self.channel_id = None
        import mm_sso
        self.token = mm_sso.get_token(self.cfg, force=True)

    def resolve_channel(self) -> str:
        if not self.channel_id:
            if self.mm.get("channel_id"):
                self.channel_id = self.mm["channel_id"]
                return self.channel_id
            team, channel = self.mm["team"], self.mm["channel"]
            status, body = self._get(f"/api/v4/teams/name/{urllib.parse.quote(team)}")
            if status != 200 or "id" not in body:
                raise RuntimeError(f"team {team!r} not found (HTTP {status}: {body})")
            team_id = body["id"]
            status, body = self._get(f"/api/v4/teams/{team_id}/channels/name/{urllib.parse.quote(channel)}")
            if status != 200 or "id" not in body:
                raise RuntimeError(f"channel {team}/{channel} not found (HTTP {status}: {body})")
            self.channel_id = body["id"]
        return self.channel_id

    def _get(self, path: str) -> tuple[int, dict]:
        status, body = _http_json(self.base + path, self.timeout, self._headers())
        if status == 401:
            self._relogin()
            status, body = _http_json(self.base + path, self.timeout, self._headers())
        return status, body

    def post(self, message: str) -> None:
        channel_id = self.resolve_channel()
        status, body = _http_json(
            f"{self.base}/api/v4/posts", self.timeout, self._headers(),
            {"channel_id": channel_id, "message": message[:MAX_MESSAGE_LEN]},
        )
        if status == 401:
            self._relogin()
            channel_id = self.resolve_channel()
            status, body = _http_json(
                f"{self.base}/api/v4/posts", self.timeout, self._headers(),
                {"channel_id": channel_id, "message": message[:MAX_MESSAGE_LEN]},
            )
        if not (200 <= status < 300):
            raise RuntimeError(f"post failed (HTTP {status}: {body})")


def md_escape(s: str) -> str:
    """Escape markdown link-text specials so a title can't break [text](url)."""
    return re.sub(r"([\\\[\]])", r"\\\1", s)


def build_feed_message(name: str, items: list[dict], include_summary: bool) -> str:
    """One message per feed: heading, then one linked line per item.

    Each item is a markdown link whose text is the item title; items without
    a link fall back to plain bold text.
    """
    lines = [f"### New from {name}"]
    for it in items:
        title = md_escape(it["title"])
        if it["link"]:
            line = f"[**{title}]({it['link']})"
        else:
            line = f"**{title}**"
        if include_summary and it["summary"]:
            line += f"\n{it['summary']}"
        lines.append(line)
    return "\n\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Post new RSS items to a Mattermost channel")
    ap.add_argument("-c", "--config", default=os.environ.get("RSS2MM_CONFIG", "config.json"),
                    help="path to config file (default: $RSS2MM_CONFIG or ./config.json)")
    ap.add_argument("-v", "--verbose", action="store_true", help="log to stderr")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    timeout = int(cfg.get("timeout", 30))
    include_summary = bool(cfg.get("include_summary", False))
    max_per_feed = int(cfg.get("max_items_per_run", 20))
    state_path = Path(os.path.expanduser(cfg.get("state_file", "~/.local/state/rss2mm/state.json")))
    state = load_state(state_path)

    checked = 0
    posted_total = 0
    failures = 0

    for feed in cfg["feeds"]:
        name = feed.get("name") or feed["url"]
        try:
            log(f"fetching {name}", args.verbose)
            data = http_get(feed["url"], timeout)
            items = parse_feed(data)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError,
                ValueError, OSError) as e:
            failures += 1
            log(f"ERROR {name}: {e}", args.verbose)
            print(f"rss2mm: feed '{name}' failed: {e}", file=sys.stderr)
            continue
        checked += 1

        seen: list = state.setdefault(feed["url"], [])
        seen_set = set(seen)
        new_items = [it for it in items if it["id"] not in seen_set]

        # keep newest-first as returned by the feed; newest are usually first
        if len(new_items) > max_per_feed:
            new_items = new_items[:max_per_feed]

        first_run = not seen
        if first_run:
            log(f"first run for {name}: recording {len(items)} existing items, posting none",
                args.verbose)
        elif new_items:
            msg = build_feed_message(name, new_items, include_summary)
            try:
                if cfg["mattermost"].get("webhook_url"):
                    post_webhook(cfg["mattermost"]["webhook_url"], msg, timeout)
                else:
                    MattermostAPI(cfg, timeout).post(msg)
                posted_total += len(new_items)
                log(f"posted {len(new_items)} new item(s) for {name}", args.verbose)
            except Exception as e:
                failures += 1
                log(f"ERROR posting for {name}: {e}", args.verbose)
                print(f"rss2mm: posting for '{name}' failed: {e}", file=sys.stderr)
                # do not mark as seen; retry next run
                continue

        # merge seen ids (new + old), keep bounded
        state[feed["url"]] = [it["id"] for it in items] + [i for i in seen if i not in {x["id"] for x in items}]
        state[feed["url"]] = state[feed["url"]][:MAX_SEEN_IDS]

    save_state(state_path, state)
    log(f"done: {checked} feed(s) checked, {posted_total} item(s) posted, {failures} failure(s)",
        args.verbose)
    if checked == 0:
        print("rss2mm: no feeds could be checked", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
