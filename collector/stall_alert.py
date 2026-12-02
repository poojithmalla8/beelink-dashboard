#!/usr/bin/env python3
"""Alert when a qBittorrent 'manual' or 'archive' torrent has sat for 12+
hours with 0 bytes downloaded (stalled / never started).

Runs every 30 minutes from the beelink-dash-stall systemd timer (as the normal user). Sends one ntfy push and
(when configured) one email per newly stalled torrent hash, pointing at
the Add torrent page. Hashes already notified are remembered in
stall-alert-state.json so the same torrent is not repeated.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# Reuse the same ntfy helpers and config.env as the temperature alerts.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect  # noqa: E402

DIR = collect.DIR
STATE_PATH = DIR / "stall-alert-state.json"
REQUESTS_ENV = Path(os.path.expanduser("~/media-stack/requests.env"))
CATEGORIES = {"manual", "archive"}
MIN_AGE_S = 12 * 3600
ADD_PAGE = os.environ.get("BEELINK_ADD_PAGE", "https://raspberrypi.tail4fa5fd.ts.net:10000/add")
PT = ZoneInfo("America/Los_Angeles")

# Downloaded==0 after 12 hours in any of these states counts as "never started".
STALL_STATES = {
    "stalleddl",
    "metadl",
    "queueddl",
    "pauseddl",
    "stoppeddl",
    "allocating",
    "checkingresumedata",
    "checkingdl",
    "unknown",
    "error",
    "missingfiles",
}


def load_dotenv(path: Path) -> dict:
    env = {}
    if not path.is_file():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def qb_session(url: str, user: str, password: str):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    data = urllib.parse.urlencode({"username": user, "password": password}).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/api/v2/auth/login",
        data=data,
        headers={"Referer": url, "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with opener.open(req, timeout=15) as resp:
        body = resp.read().decode("utf-8", "replace").strip()
        status = getattr(resp, "status", 200)
    # qBittorrent 5 may return an empty body with a SID cookie instead of "Ok."
    if status not in (200, 204) or body == "Fails.":
        raise RuntimeError("qBittorrent login failed: %s %s" % (status, body[:80]))
    return opener


def qb_get(opener, url: str, path: str, params=None):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/v2/" + path.lstrip("/") + q,
        headers={"Referer": url},
        method="GET",
    )
    with opener.open(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else []


def fmt_added(ts: int) -> str:
    if not ts:
        return "unknown time"
    return datetime.fromtimestamp(ts, PT).strftime("%A, %b %-d, %Y, %-I:%M %p PT")


def is_stalled(t: dict, now: int) -> bool:
    cat = (t.get("category") or "").strip().lower()
    if cat not in CATEGORIES:
        return False
    added = int(t.get("added_on") or 0)
    if not added or now - added < MIN_AGE_S:
        return False
    downloaded = int(t.get("downloaded") or 0)
    if downloaded > 0:
        return False
    state = (t.get("state") or "").lower()
    return state in STALL_STATES or downloaded == 0


def describe(t: dict) -> str:
    name = t.get("name") or t.get("hash") or "unnamed torrent"
    cat = t.get("category") or "uncategorized"
    added = fmt_added(int(t.get("added_on") or 0))
    state = t.get("state") or "unknown"
    return (
        f"• {name}\n"
        f"  Category: {cat}\n"
        f"  Added: {added}\n"
        f"  State: {state} · downloaded 0 bytes"
    )


def load_state() -> dict:
    data = collect.read_json(STATE_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("notified", {})  # hash -> {ts, name}
    return data


def notify(cfg: dict, torrents: list[dict]) -> dict:
    if len(torrents) == 1:
        name = torrents[0].get("name") or "a torrent"
        title = f"Torrent has not started: {name}"
    else:
        title = f"{len(torrents)} torrents have not started"
    body = (
        "This download has been on the Beelink for 12 hours or more and still "
        "has not downloaded any data. It is probably a dead link.\n\n"
        + "\n\n".join(describe(t) for t in torrents)
        + f"\n\nCancel it on the Add torrent page and try another link:\n{ADD_PAGE}"
    )
    return collect.ntfy_post(
        cfg, title, body, "high", "warning,hourglass", email=True
    )


def main():
    collect.DIR.mkdir(parents=True, exist_ok=True)
    cfg = collect.load_env(collect.CONFIG_PATH)
    for k in ("NTFY_TOPIC", "NTFY_EMAIL", "NTFY_TOKEN", "NTFY_URL"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]

    env = load_dotenv(REQUESTS_ENV)
    url = (env.get("QBIT_URL") or "http://127.0.0.1:8082").rstrip("/")
    user = env.get("QBIT_USER") or "admin"
    password = env.get("QBIT_PASS") or ""
    if not password:
        print("stall-alert: QBIT_PASS is missing in requests.env", file=sys.stderr)
        sys.exit(1)
    # requests.env uses the Docker service name, which does not resolve on the host.
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        url = "http://127.0.0.1:8082"

    now = int(time.time())
    opener = qb_session(url, user, password)
    torrents = qb_get(opener, url, "torrents/info") or []
    stalled = [t for t in torrents if is_stalled(t, now)]

    state = load_state()
    notified = state["notified"]
    new = []
    for t in stalled:
        h = (t.get("hash") or "").lower()
        if not h or h in notified:
            continue
        new.append(t)

    if "--dry-run" in sys.argv:
        print(json.dumps({
            "stalled": len(stalled),
            "new": [
                {"name": t.get("name"), "hash": (t.get("hash") or "")[:8],
                 "category": t.get("category"), "state": t.get("state"),
                 "added_on": t.get("added_on")}
                for t in new
            ],
        }, indent=2))
        return

    if not new:
        print(f"{time.strftime('%F %T')} stall-alert: {len(stalled)} stalled, 0 new")
        return

    result = notify(cfg, new)
    if result.get("ok"):
        for t in new:
            h = (t.get("hash") or "").lower()
            notified[h] = {
                "ts": now,
                "name": t.get("name") or "",
                "category": t.get("category") or "",
            }
        state["last_ok"] = now
        state["last_result"] = {k: v for k, v in result.items() if k != "response"}
        collect.atomic_write(STATE_PATH, json.dumps(state, indent=2) + "\n", mode=0o600)
        print(
            f"{time.strftime('%F %T')} stall-alert: notified {len(new)} "
            f"(emailed={result.get('emailed')})"
        )
    else:
        print(
            f"{time.strftime('%F %T')} stall-alert: notify failed: {result.get('error')}",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
