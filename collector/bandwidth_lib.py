#!/usr/bin/env python3
"""Shared bandwidth measurement and buffering-risk analysis for the Beelink.

JSON key note: throughput is reported under the logical key "wlan0" (the
Wi-Fi uplink) for compatibility with the original Raspberry Pi pages; on the
Beelink the physical interface is WIFI_IFACE (default wlp3s0).

Used by bandwidth_sampler.py (5s throughput samples) and collect.py (minute
stats.json + optional 6-hourly speed test). No secrets are written into the
public JSON files.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import statistics
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

DIR = Path(os.environ.get("BEELINK_DASH_DIR", os.path.expanduser("~/beelink-dashboard/data")))
REQUESTS_ENV = Path(os.environ.get("REQUESTS_ENV", os.path.expanduser("~/media-stack/requests.env")))
LIVE_PATH = Path(os.environ.get(
    "BANDWIDTH_LIVE_PATH",
    os.path.expanduser("~/media-stack/requests-data/live-bandwidth.json"),
))
MINUTE_PATH = DIR / "bandwidth-minute.json"
SPEEDTEST_PATH = DIR / "speedtest-state.json"
WIFI_IFACE = os.environ.get("BEELINK_WIFI_IFACE", "wlp3s0")
# logical name -> physical interface
IFACES = {"wlan0": WIFI_IFACE, "tailscale0": "tailscale0"}
SPEEDTEST_EVERY_S = 6 * 3600
SPEEDTEST_MAX_BYTES = 12_000_000  # per direction
SPEEDTEST_MAX_S = 6.0
WIFI_EFFICIENCY_5G = 0.70
WIFI_EFFICIENCY_24G = 0.60
FUNNEL_EFFICIENCY = 0.70
BPS_1080P = 8_000_000
BPS_4K = 25_000_000
HEADROOM_LAN_CUSHION = 50_000_000
HEADROOM_REMOTE_CUSHION = 15_000_000
WAN_PING_HOST = "1.1.1.1"
FUNNEL_HOST = os.environ.get("BEELINK_FUNNEL_HOST", "raspberrypi.tail4fa5fd.ts.net")

_ENV_CACHE = None
_JF_BASE_CACHE = None
_TS_CACHE = (0, None)


def _path_env():
    env = os.environ.copy()
    env["PATH"] = "/usr/sbin:/sbin:/usr/bin:/bin:" + env.get("PATH", "")
    return env


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default


def load_requests_env() -> dict:
    global _ENV_CACHE
    if _ENV_CACHE is not None:
        return _ENV_CACHE
    out = {}
    try:
        for line in REQUESTS_ENV.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip("'").strip('"')
    except OSError:
        pass
    _ENV_CACHE = out
    return out


def percentile(vals, p=95):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    i = (p / 100.0) * (len(vals) - 1)
    lo = int(i)
    hi = min(lo + 1, len(vals) - 1)
    frac = i - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def avg(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return sum(vals) / len(vals)


def iface_bytes() -> dict:
    out = {}
    for name, phys in IFACES.items():
        try:
            rx = int(Path(f"/sys/class/net/{phys}/statistics/rx_bytes").read_text())
            tx = int(Path(f"/sys/class/net/{phys}/statistics/tx_bytes").read_text())
            out[name] = {"rx": rx, "tx": tx}
        except (OSError, ValueError):
            continue
    return out


def rates_from(prev: dict | None, cur: dict, dt: float) -> dict:
    out = {}
    if dt <= 0 or not prev:
        return {n: {"rx_bps": None, "tx_bps": None} for n in cur}
    for name, c in cur.items():
        p = prev.get(name) or {}
        rx = max(0, c["rx"] - int(p.get("rx") or 0))
        tx = max(0, c["tx"] - int(p.get("tx") or 0))
        out[name] = {"rx_bps": int(rx * 8 / dt), "tx_bps": int(tx * 8 / dt)}
    return out


def read_cpu_util(prev=None):
    """Return (util_pct, snapshot) from a /proc/stat delta."""
    try:
        line = Path("/proc/stat").read_text().splitlines()[0]
        parts = [int(x) for x in line.split()[1:]]
    except (OSError, ValueError):
        return None, prev
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    if not prev:
        return None, (idle, total)
    di = idle - prev[0]
    dt = total - prev[1]
    util = None if dt <= 0 else round(max(0.0, min(100.0, 100.0 * (1 - di / dt))), 1)
    return util, (idle, total)


def default_gateway() -> str | None:
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 3 and cols[1] == "00000000" and cols[0] in (WIFI_IFACE, "enp1s0", "eth0", "wlan0"):
                raw = int(cols[2], 16)
                return socket.inet_ntoa(raw.to_bytes(4, "little"))
    except (OSError, ValueError):
        pass
    try:
        p = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True, text=True, timeout=2, env=_path_env(),
        )
        m = re.search(r"via\s+(\d+\.\d+\.\d+\.\d+)", p.stdout or "")
        if m:
            return m.group(1)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def ping_host(host: str, count: int = 4) -> dict:
    out = {"host": host, "avg_ms": None, "jitter_ms": None, "min_ms": None,
           "max_ms": None, "loss_pct": None, "ok": False}
    if not host:
        return out
    try:
        p = subprocess.run(
            ["ping", "-c", str(count), "-i", "0.25", "-W", "1", "-n", host],
            capture_output=True, text=True, timeout=8, env=_path_env(),
        )
        text = (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        out["loss_pct"] = 100.0
        return out
    lm = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received, ([0-9.]+)% packet loss", text)
    if lm:
        out["loss_pct"] = float(lm.group(3))
    rm = re.search(r"rtt min/avg/max/(?:mdev|stddev) = ([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+) ms", text)
    if rm:
        out["min_ms"] = float(rm.group(1))
        out["avg_ms"] = float(rm.group(2))
        out["max_ms"] = float(rm.group(3))
        out["jitter_ms"] = float(rm.group(4))
        out["ok"] = True
    return out


def _float_token(s: str) -> float | None:
    m = re.search(r"(-?[0-9]+(?:\.[0-9]+)?)", s)
    return float(m.group(1)) if m else None


def wifi_link(iface: str = WIFI_IFACE) -> dict:
    info = {
        "iface": iface,
        "ssid": None,
        "freq_mhz": None,
        "signal_dbm": None,
        "rx_mbps": None,
        "tx_mbps": None,
        "quality": None,
        "connected": False,
    }
    try:
        p = subprocess.run(
            ["/sbin/iw", "dev", iface, "link"],
            capture_output=True, text=True, timeout=2, env=_path_env(),
        )
        text = p.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        text = ""
    if "Not connected" in text or not text.strip():
        pass
    else:
        info["connected"] = "Connected" in text or "signal:" in text
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("SSID:"):
                info["ssid"] = s.split(":", 1)[1].strip()[:64]
            elif s.startswith("freq:"):
                info["freq_mhz"] = _float_token(s)
            elif s.startswith("signal:"):
                info["signal_dbm"] = _float_token(s)
            elif s.lower().startswith("rx bitrate:"):
                info["rx_mbps"] = _float_token(s)
            elif s.lower().startswith("tx bitrate:"):
                info["tx_mbps"] = _float_token(s)
    try:
        for line in Path("/proc/net/wireless").read_text().splitlines():
            if not line.strip().startswith(iface):
                continue
            # "wlan0: 0000  59.  -51.  -256  ..."
            parts = line.replace(":", " ").split()
            if len(parts) >= 4:
                try:
                    info["quality"] = float(parts[2])
                except ValueError:
                    pass
                if info["signal_dbm"] is None:
                    try:
                        info["signal_dbm"] = float(parts[3])
                    except ValueError:
                        pass
    except OSError:
        pass
    return info


def wifi_efficiency(wifi: dict) -> float:
    freq = wifi.get("freq_mhz") or 0
    return WIFI_EFFICIENCY_5G if freq >= 4000 else WIFI_EFFICIENCY_24G


def wifi_goodput_bps(wifi: dict) -> int | None:
    tx = wifi.get("tx_mbps")
    if not tx:
        return None
    return int(tx * 1_000_000 * wifi_efficiency(wifi))


def _parse_endpoint(ep: str) -> str:
    ep = (ep or "").strip()
    if not ep:
        return ""
    if ep.startswith("["):
        return ep[1:].split("]")[0]
    # IPv4 with optional port
    if ep.count(".") == 3 and ep.count(":") <= 1:
        return ep.split(":")[0]
    # bare IPv6
    return ep


def classify_path(ip: str) -> str:
    ip = _parse_endpoint(ip)
    if not ip:
        return "unknown"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if addr.is_loopback:
        return "lan"
    if isinstance(addr, ipaddress.IPv4Address):
        n = int(addr)
        # 100.64.0.0/10 CGNAT / Tailscale
        if (n & 0xFFC00000) == 0x64400000:
            return "tailscale"
        if addr.is_private:
            return "lan"
    elif addr.is_private or addr.is_link_local:
        return "lan"
    return "remote"


def jellyfin_base() -> str:
    global _JF_BASE_CACHE
    if _JF_BASE_CACHE is not None:
        return _JF_BASE_CACHE
    env = load_requests_env()
    raw = (env.get("JELLYFIN_URL") or "http://127.0.0.1:8096").rstrip("/")
    try:
        from urllib.parse import urlparse, urlunparse
        u = urlparse(raw)
        host = u.hostname or ""
        if host in ("jellyfin", "qbittorrent") or host.endswith(".internal"):
            port = u.port or 8096
            raw = urlunparse((u.scheme or "http", f"127.0.0.1:{port}", "", "", "", ""))
    except Exception:
        raw = "http://127.0.0.1:8096"
    _JF_BASE_CACHE = raw.rstrip("/")
    return _JF_BASE_CACHE


def _jf_get(path: str, timeout: float = 3.0):
    key = load_requests_env().get("JELLYFIN_API_KEY") or ""
    if not key:
        return None
    url = jellyfin_base() + path
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"MediaBrowser Token={key}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None


def jellyfin_streams() -> dict:
    raw = _jf_get("/Sessions")
    items = []
    if not isinstance(raw, list):
        return {"ok": raw is not None, "count": 0, "playing": 0, "items": [],
                "bitrate_total": 0, "transcoding": 0, "local": 0, "remote": 0, "tailscale": 0}
    for s in raw:
        now = s.get("NowPlayingItem") or {}
        if not now:
            continue
        play = s.get("PlayState") or {}
        tc = s.get("TranscodingInfo") or {}
        reasons = tc.get("TranscodeReasons") or []
        if isinstance(reasons, str):
            reasons = [r for r in reasons.split(",") if r]
        method = play.get("PlayMethod") or ("Transcode" if tc else "DirectPlay")
        bitrate = tc.get("Bitrate") or now.get("Bitrate") or now.get("BitRate")
        try:
            bitrate = int(bitrate) if bitrate else None
        except (TypeError, ValueError):
            bitrate = None
        path = classify_path(s.get("RemoteEndPoint") or "")
        height = tc.get("Height") or now.get("Height")
        try:
            height = int(height) if height else None
        except (TypeError, ValueError):
            height = None
        paused = bool(play.get("IsPaused"))
        transcoding = bool(tc) or str(method).lower() == "transcode"
        title = (now.get("Name") or now.get("SeriesName") or "")[:80]
        items.append({
            "user": (s.get("UserName") or "unknown")[:40],
            "client": (s.get("Client") or s.get("DeviceName") or "unknown")[:40],
            "title": title,
            "method": method,
            "transcode": transcoding,
            "reasons": [str(r)[:40] for r in reasons][:8],
            "bitrate": bitrate,
            "path": path,
            "height": height,
            "paused": paused,
        })
    playing = [x for x in items if not x["paused"]]
    def _sum_path(kind):
        return sum(int(x["bitrate"] or 0) for x in playing if x["path"] == kind)

    return {
        "ok": True,
        "count": len(items),
        "playing": len(playing),
        "items": items,
        "bitrate_total": sum(int(x["bitrate"] or 0) for x in playing),
        "bitrate_lan": _sum_path("lan"),
        "bitrate_remote": _sum_path("remote"),
        "bitrate_tailscale": _sum_path("tailscale"),
        "transcoding": sum(1 for x in playing if x["transcode"]),
        "local": sum(1 for x in playing if x["path"] == "lan"),
        "remote": sum(1 for x in playing if x["path"] == "remote"),
        "tailscale": sum(1 for x in playing if x["path"] == "tailscale"),
    }


def streams_public(streams: dict, include_identity: bool) -> list[dict]:
    out = []
    for x in streams.get("items") or []:
        row = {
            "method": x.get("method"),
            "transcode": bool(x.get("transcode")),
            "reasons": x.get("reasons") or [],
            "bitrate": x.get("bitrate"),
            "path": x.get("path"),
            "height": x.get("height"),
            "paused": bool(x.get("paused")),
        }
        if include_identity:
            # Public site: device/app name only (no usernames or titles).
            row["client"] = x.get("client")
        out.append(row)
    return out


def tailscale_path_info() -> dict:
    global _TS_CACHE
    now = time.time()
    if _TS_CACHE[1] is not None and now - _TS_CACHE[0] < 30:
        return _TS_CACHE[1]
    info = {
        "backend": None,
        "relay": None,
        "path": "unknown",
        "direct": None,
        "funnel_host": FUNNEL_HOST,
        "peer_count": None,
    }
    try:
        p = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, timeout=4, env=_path_env(),
        )
        d = json.loads(p.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        _TS_CACHE = (now, info)
        return info
    self = d.get("Self") or {}
    relay = self.get("Relay") or None
    cur = self.get("CurAddr") or ""
    info["backend"] = d.get("BackendState")
    info["relay"] = relay
    info["direct"] = bool(cur)
    if cur:
        info["path"] = "direct"
    elif relay:
        info["path"] = f"derp:{relay}"
    else:
        info["path"] = "unknown"
    peers = d.get("Peer") or {}
    info["peer_count"] = len(peers) if isinstance(peers, dict) else None
    _TS_CACHE = (now, info)
    return info


def _speedtest_valid(st: dict | None) -> bool:
    if not st or not st.get("ok"):
        return False
    if st.get("error") and int(st.get("bytes_up") or 0) < 1_000_000:
        return False
    # Need a real upload sample: at least ~200 KB over 2+ seconds, or 1 MB total.
    up_n = int(st.get("bytes_up") or 0)
    up = int(st.get("up_bps") or 0)
    if up_n >= 1_000_000 and up > 0:
        return True
    if up_n >= 200_000 and float(st.get("duration_s") or 0) >= 2 and up > 0 and not st.get("error"):
        return True
    return False


def _link_busy(threshold_bps: int = 8_000_000) -> bool:
    try:
        a = iface_bytes()
        t0 = time.time()
        time.sleep(1.0)
        b = iface_bytes()
        rates = rates_from(a, b, time.time() - t0)
        w = rates.get("wlan0") or {}
        return int(w.get("rx_bps") or 0) >= threshold_bps or int(w.get("tx_bps") or 0) >= threshold_bps
    except Exception:
        return False


def should_speedtest(streams: dict | None = None, now: int | None = None) -> tuple[bool, str]:
    now = int(now or time.time())
    st = read_json(SPEEDTEST_PATH, {}) or {}
    last = int(st.get("ts") or 0)
    valid = _speedtest_valid(st)
    retry_after = SPEEDTEST_EVERY_S if valid else 15 * 60
    if last and now - last < retry_after:
        if valid:
            return False, "last test was recent (at most every 6 hours)"
        return False, "last attempt was recent; retrying after 15 minutes"
    streams = streams or {}
    if int(streams.get("playing") or 0) > 0:
        return False, "a stream is active"
    if _link_busy():
        return False, "the Wi-Fi link is already busy (skipped so a download or upload is not skewed)"
    return True, "due"


def run_speedtest() -> dict:
    """Short Cloudflare speed test. Caps bytes and time in each direction."""
    down_n, down_s, up_n, up_s = 0, 0.0, 0, 0.0
    err = None
    try:
        req = urllib.request.Request(
            f"https://speed.cloudflare.com/__down?bytes={SPEEDTEST_MAX_BYTES}",
            headers={"User-Agent": "Mozilla/5.0 (compatible; pi-bandwidth-dashboard/1.0)", "Referer": "https://speed.cloudflare.com/"},
        )
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=20) as resp:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                down_n += len(chunk)
                if time.time() - t0 >= SPEEDTEST_MAX_S or down_n >= SPEEDTEST_MAX_BYTES:
                    break
        down_s = max(0.001, time.time() - t0)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        err = f"download failed: {type(e).__name__}"
        down_s = max(0.001, time.time() - t0) if "t0" in locals() else 0.0

    try:
        payload = os.urandom(min(256 * 1024, SPEEDTEST_MAX_BYTES))
        # Repeat a mid-size POST until the time cap, so we don't hold a huge buffer.
        t0 = time.time()
        while time.time() - t0 < SPEEDTEST_MAX_S and up_n < SPEEDTEST_MAX_BYTES:
            left = SPEEDTEST_MAX_BYTES - up_n
            body = payload if len(payload) <= left else payload[:left]
            req = urllib.request.Request(
                "https://speed.cloudflare.com/__up",
                data=body,
                method="POST",
                headers={"User-Agent": "Mozilla/5.0 (compatible; pi-bandwidth-dashboard/1.0)",
                         "Referer": "https://speed.cloudflare.com/",
                         "Content-Type": "application/octet-stream"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
            up_n += len(body)
        up_s = max(0.001, time.time() - t0)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if not err:
            err = f"upload failed: {type(e).__name__}"
        up_s = max(0.001, time.time() - t0) if "t0" in locals() else 0.0

    down_bps = int(down_n * 8 / down_s) if down_s and down_n else None
    up_bps = int(up_n * 8 / up_s) if up_s and up_n else None
    ok = (up_n >= 1_000_000 and bool(up_bps)) or (
        up_n >= 200_000 and (up_s or 0) >= 2 and bool(up_bps) and not err
    )
    result = {
        "ts": int(time.time()),
        "provider": "cloudflare",
        "down_bps": down_bps,
        "up_bps": up_bps,
        "bytes_down": down_n,
        "bytes_up": up_n,
        "duration_s": round((down_s or 0) + (up_s or 0), 2),
        "ok": ok,
        "error": err if not ok else None,
        "note": "A short Cloudflare test, at most every 6 hours, capped at about 12 MB each way. Skipped while someone is streaming. Remote streaming is upload-bound from the Beelink.",
    }
    atomic_write(SPEEDTEST_PATH, json.dumps(result, indent=2) + "\n")
    return result


def maybe_speedtest(streams: dict | None = None) -> dict | None:
    ok, reason = should_speedtest(streams)
    if not ok:
        return None
    return run_speedtest()


def load_speedtest() -> dict | None:
    st = read_json(SPEEDTEST_PATH, None)
    if not isinstance(st, dict) or not st.get("ts"):
        return None
    if not _speedtest_valid(st):
        return None
    return st


def summarize_rates(samples: list[dict], iface: str) -> dict:
    rx = [s.get(iface, {}).get("rx_bps") for s in samples]
    tx = [s.get(iface, {}).get("tx_bps") for s in samples]
    def pack(vals):
        a, p, p95 = avg(vals), (max(vals) if any(v is not None for v in vals) else None), percentile(vals, 95)
        return {
            "avg": None if a is None else int(a),
            "peak": None if p is None else int(p),
            "p95": None if p95 is None else int(p95),
        }
    return {"rx": pack(rx), "tx": pack(tx), "n": sum(1 for v in rx if v is not None)}


def _scale(x, lo, hi):
    if x is None:
        return 0.0
    if hi == lo:
        return 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def compute_risk(wifi: dict, latency: dict, streams: dict, speed: dict | None,
                 throughput: dict | None, cpu_util: float | None,
                 ts_info: dict | None) -> dict:
    wifi = wifi or {}
    latency = latency or {}
    streams = streams or {}
    ts_info = ts_info or {}
    goodput = wifi_goodput_bps(wifi)
    up = (speed or {}).get("up_bps")
    path = (ts_info.get("path") or "")
    derp = bool(path.startswith("derp") or not ts_info.get("direct"))
    funnel_up = int(up * FUNNEL_EFFICIENCY) if up else None
    # Remote (Funnel) uses the derated upload; Tailscale peers over DERP too.
    remote_avail = funnel_up if (derp or True) else up
    # Always derate Funnel/remote slightly; direct Tailscale on LAN uses Wi-Fi goodput.
    lan_avail = goodput
    tailscale_avail = goodput  # same Wi-Fi hop for local-tailnet peers on this LAN
    # If a remote/funnel stream is up, available is the measured (derated) upload.

    bps_lan = int(streams.get("bitrate_lan") or 0)
    bps_ts = int(streams.get("bitrate_tailscale") or 0)
    bps_remote = int(streams.get("bitrate_remote") or 0)
    # Current uplink use on wlan0 (everything leaves through Wi-Fi).
    wlan_tx = None
    if throughput:
        wlan_tx = (throughput.get("wlan0") or {}).get("tx_bps")
        if wlan_tx is None:
            wlan_tx = (throughput.get("minute") or {}).get("wlan0", {}).get("tx", {}).get("avg")

    headroom_lan = None if lan_avail is None else int(lan_avail - bps_lan - bps_ts)
    headroom_remote = None if remote_avail is None else int(remote_avail - bps_remote - bps_ts)

    util_lan = None
    if lan_avail:
        used = max(bps_lan + bps_ts, int(wlan_tx or 0))
        util_lan = used / lan_avail
    util_remote = None
    if remote_avail:
        used_r = bps_remote + bps_ts
        # Also compare actual tailscale0 tx if remote/funnel is likely on that iface.
        ts_tx = None
        if throughput:
            ts_tx = (throughput.get("tailscale0") or {}).get("tx_bps")
        used_r = max(used_r, int(ts_tx or 0) if (bps_remote or bps_ts) else used_r)
        util_remote = used_r / remote_avail

    utils = [u for u in (util_lan, util_remote) if u is not None]
    util = max(utils) if utils else 0.0
    util_c = min(1.0, util ** 1.15)

    def headroom_c(headroom, cushion):
        if headroom is None:
            return 0.3  # unknown capacity, slight uncertainty
        if headroom <= 0:
            return 1.0
        return 1.0 - min(1.0, headroom / cushion)

    # Weight the tighter of the two contexts that actually have streams, else both.
    has_lan = (bps_lan + bps_ts) > 0 or not (bps_remote > 0)
    has_rem = bps_remote > 0 or bps_ts > 0
    hc_parts = []
    if has_lan:
        hc_parts.append(headroom_c(headroom_lan, HEADROOM_LAN_CUSHION))
    if has_rem:
        hc_parts.append(headroom_c(headroom_remote, HEADROOM_REMOTE_CUSHION))
    hc = max(hc_parts) if hc_parts else 0.0

    wan = latency.get("wan") or {}
    gw = latency.get("gateway") or {}
    loss = max(float(wan.get("loss_pct") or 0), float(gw.get("loss_pct") or 0))
    jitter = wan.get("jitter_ms")
    rtt = wan.get("avg_ms")
    signal = wifi.get("signal_dbm")
    path_c = max(
        _scale(loss, 0.5, 5.0),
        0.5 * _scale(jitter, 8, 40) + 0.3 * _scale(rtt, 40, 120) + 0.2 * _scale(
            -(signal if signal is not None else -50), 55, 80
        ),
    )
    # Invert signal: more negative = worse. _scale(-signal, 55, 80) => -50 -> 0, -80 -> 1.
    if signal is not None:
        path_c = max(path_c, 0.4 * _scale(-signal, 55, 80))

    transcode_n = int(streams.get("transcoding") or 0)
    cpu_c = 0.0
    if transcode_n:
        cpu_c = _scale(cpu_util if cpu_util is not None else 50, 40, 95)

    var_c = 0.0
    minute = (throughput or {}).get("minute") or {}
    wlan_tx_m = (minute.get("wlan0") or {}).get("tx") or {}
    if wlan_tx_m.get("avg") and wlan_tx_m.get("peak"):
        ratio = wlan_tx_m["peak"] / max(1, wlan_tx_m["avg"])
        var_c = _scale(ratio, 1.6, 4.0)
    # Weak PHY also bumps variance/quality bucket.
    if signal is not None and signal <= -72:
        var_c = max(var_c, 0.5)

    score = int(round(max(0, min(100,
        40 * util_c + 20 * hc + 20 * path_c + 10 * cpu_c + 10 * var_c
    ))))
    if score < 34:
        level = "Low"
    elif score < 67:
        level = "Medium"
    else:
        level = "High"

    why = _risk_why(
        score, level, util, util_lan, util_remote, headroom_lan, headroom_remote,
        loss, jitter, rtt, signal, transcode_n, cpu_util, remote_avail, lan_avail,
        streams, derp,
    )

    def est(avail):
        if not avail or avail <= 0:
            return {"n1080p": None, "n4k": None}
        return {"n1080p": int(avail // BPS_1080P), "n4k": int(avail // BPS_4K)}

    return {
        "score": score,
        "level": level,
        "why": why,
        "util_lan": None if util_lan is None else round(util_lan, 3),
        "util_remote": None if util_remote is None else round(util_remote, 3),
        "headroom_lan_bps": headroom_lan,
        "headroom_remote_bps": headroom_remote,
        "available_lan_bps": lan_avail,
        "available_remote_bps": remote_avail,
        "upload_bps": up,
        "upload_funnel_bps": funnel_up,
        "wifi_goodput_bps": goodput,
        "efficiency_wifi": wifi_efficiency(wifi) if wifi else None,
        "efficiency_funnel": FUNNEL_EFFICIENCY,
        "derp": derp,
        "path": path or None,
        "estimate": {
            "lan": est(lan_avail),
            "remote": est(remote_avail),
        },
        "typical_bitrates": {"1080p_bps": BPS_1080P, "uhd_bps": BPS_4K},
        "components": {
            "utilization": round(40 * util_c, 1),
            "headroom": round(20 * hc, 1),
            "path": round(20 * path_c, 1),
            "transcode_cpu": round(10 * cpu_c, 1),
            "variance": round(10 * var_c, 1),
        },
    }


def _risk_why(score, level, util, util_lan, util_remote, headroom_lan, headroom_remote,
              loss, jitter, rtt, signal, transcode_n, cpu_util, remote_avail, lan_avail,
              streams, derp):
    bits = []
    playing = int(streams.get("playing") or 0)
    if playing == 0:
        bits.append("No active streams right now")
    else:
        bits.append(f"{playing} active stream{'s' if playing != 1 else ''}")
    u = util_remote if (streams.get("remote") or streams.get("tailscale")) else util_lan
    if u is not None:
        bits.append(f"link is about {int(round(u * 100))}% used vs available capacity")
    if headroom_remote is not None and (streams.get("remote") or 0) > 0:
        if headroom_remote <= 0:
            bits.append("no upload headroom for remote streams")
        else:
            bits.append(f"{headroom_remote/1e6:.1f} Mbps upload headroom")
    elif headroom_lan is not None and playing:
        bits.append(f"{headroom_lan/1e6:.0f} Mbps LAN headroom")
    if remote_avail is None and (streams.get("remote") or streams.get("tailscale")):
        bits.append("upload capacity has not been measured yet")
    if derp and (streams.get("remote") or 0) > 0:
        bits.append("remote path is going through a DERP/Funnel relay")
    if loss and loss >= 1:
        bits.append(f"{loss:.0f}% ping loss")
    if jitter and jitter >= 20:
        bits.append(f"{jitter:.0f} ms jitter")
    elif rtt and rtt >= 80:
        bits.append(f"{rtt:.0f} ms WAN latency")
    if signal is not None and signal <= -70:
        bits.append(f"Wi-Fi signal is weak ({signal:.0f} dBm)")
    if transcode_n:
        cpu = f", CPU {cpu_util:.0f}%" if cpu_util is not None else ""
        bits.append(f"{transcode_n} transcode{'s' if transcode_n != 1 else ''} running{cpu}")
    if not bits:
        bits.append("path looks healthy")
    return f"{level} buffering risk: " + "; ".join(bits) + "."


def latency_public(gw_ping: dict, wan_ping: dict) -> dict:
    def slim(p, label):
        p = p or {}
        return {
            "label": label,
            "avg_ms": p.get("avg_ms"),
            "jitter_ms": p.get("jitter_ms"),
            "loss_pct": p.get("loss_pct"),
            "ok": bool(p.get("ok")),
        }
    return {
        "gateway": slim(gw_ping, "lan-router"),
        "wan": slim(wan_ping, "1.1.1.1"),
    }


def wifi_public(wifi: dict, include_ssid: bool) -> dict:
    out = {
        "connected": bool(wifi.get("connected")),
        "freq_mhz": wifi.get("freq_mhz"),
        "signal_dbm": wifi.get("signal_dbm"),
        "rx_mbps": wifi.get("rx_mbps"),
        "tx_mbps": wifi.get("tx_mbps"),
        "quality": wifi.get("quality"),
        "efficiency": wifi_efficiency(wifi) if wifi else None,
    }
    if include_ssid:
        out["ssid"] = wifi.get("ssid")
    return out


def live_payload(now: int, rates: dict, minute: dict | None, wifi: dict,
                 latency: dict, streams: dict, speed: dict | None,
                 ts_info: dict, cpu_util: float | None, risk: dict) -> dict:
    """Stripped public live snapshot: no usernames, titles, IPs, SSID or keys."""
    return {
        "ok": True,
        "generated": now,
        "throughput": {
            "wlan0": rates.get("wlan0") or {},
            "tailscale0": rates.get("tailscale0") or {},
            "minute": minute or {},
        },
        "wifi": wifi_public(wifi, include_ssid=False),
        "latency": latency,
        "streams": {
            "count": streams.get("count") or 0,
            "playing": streams.get("playing") or 0,
            "bitrate_total": streams.get("bitrate_total") or 0,
            "transcoding": streams.get("transcoding") or 0,
            "local": streams.get("local") or 0,
            "remote": streams.get("remote") or 0,
            "tailscale": streams.get("tailscale") or 0,
            "items": streams_public(streams, include_identity=False),
        },
        "capacity": {
            "upload_bps": (speed or {}).get("up_bps"),
            "download_bps": (speed or {}).get("down_bps"),
            "upload_measured_at": (speed or {}).get("ts"),
            "provider": (speed or {}).get("provider"),
            "funnel_adjusted_bps": risk.get("upload_funnel_bps"),
            "wifi_goodput_bps": risk.get("wifi_goodput_bps"),
        },
        "tailscale": {
            "backend": ts_info.get("backend"),
            "path": ts_info.get("path"),
            "relay": ts_info.get("relay"),
            "direct": ts_info.get("direct"),
            "funnel_host": FUNNEL_HOST,
        },
        "cpu_util_pct": cpu_util,
        "risk": {
            "score": risk.get("score"),
            "level": risk.get("level"),
            "why": risk.get("why"),
            "headroom_lan_bps": risk.get("headroom_lan_bps"),
            "headroom_remote_bps": risk.get("headroom_remote_bps"),
            "util_lan": risk.get("util_lan"),
            "util_remote": risk.get("util_remote"),
            "estimate": risk.get("estimate"),
        },
    }


def page_payload(now: int, rates: dict, minute: dict | None, wifi: dict,
                 latency: dict, streams: dict, speed: dict | None,
                 ts_info: dict, cpu_util: float | None, risk: dict) -> dict:
    """Richer snapshot for the 10-minute Pages publish. Still no IPs, BSSID or keys."""
    live = live_payload(now, rates, minute, wifi, latency, streams, speed, ts_info, cpu_util, risk)
    live["wifi"] = wifi_public(wifi, include_ssid=False)
    live["wifi_iface"] = WIFI_IFACE
    live["streams"]["items"] = streams_public(streams, include_identity=True)
    live["speedtest"] = None
    if speed:
        live["speedtest"] = {
            "ts": speed.get("ts"),
            "provider": speed.get("provider"),
            "down_bps": speed.get("down_bps"),
            "up_bps": speed.get("up_bps"),
            "bytes_down": speed.get("bytes_down"),
            "bytes_up": speed.get("bytes_up"),
            "duration_s": speed.get("duration_s"),
            "ok": speed.get("ok"),
            "note": speed.get("note"),
        }
    live["risk"]["components"] = risk.get("components")
    live["risk"]["available_lan_bps"] = risk.get("available_lan_bps")
    live["risk"]["available_remote_bps"] = risk.get("available_remote_bps")
    live["risk"]["typical_bitrates"] = risk.get("typical_bitrates")
    live["notes"] = {
        "sampling": "Interface counters are sampled every 5 seconds and summarized each minute (avg / peak / p95). Wi-Fi quality is read from iw and /proc/net/wireless. Latency is a short ping to the LAN gateway and 1.1.1.1.",
        "speedtest": "A capped Cloudflare speed test runs at most every 6 hours (~up to 12 MB each way, skipped while a stream is playing) so we know the upload available for remote viewing.",
        "headroom": "LAN available ≈ Wi-Fi tx bitrate × efficiency (0.70 on 5 GHz, 0.60 on 2.4 GHz). Remote available ≈ last measured upload × 0.70 when Funnel/DERP is in use.",
        "live": "This file is published every 10 minutes. The dashboard also polls GET /api/live-bandwidth on the request app (Funnel port 10000) every 5 seconds when reachable; that endpoint is read-only, unauthenticated, and limited to non-sensitive numbers.",
        "funnel": "Tailscale does not expose a Funnel-only byte counter. Remote vs LAN is classified from each Jellyfin session path (LAN / Tailscale / other = Funnel or the public internet). The Pi's current Tailscale path is reported when available.",
    }
    return live


def hist_fields(bw: dict) -> dict:
    minute = (bw.get("throughput") or {}).get("minute") or {}
    wlan = minute.get("wlan0") or {}
    ts = minute.get("tailscale0") or {}
    risk = bw.get("risk") or {}
    wifi = bw.get("wifi") or {}
    lat = bw.get("latency") or {}
    cap = bw.get("capacity") or {}
    streams = bw.get("streams") or {}
    cur = bw.get("throughput") or {}
    return {
        "wlan_rx_avg": (wlan.get("rx") or {}).get("avg"),
        "wlan_rx_peak": (wlan.get("rx") or {}).get("peak"),
        "wlan_rx_p95": (wlan.get("rx") or {}).get("p95"),
        "wlan_tx_avg": (wlan.get("tx") or {}).get("avg"),
        "wlan_tx_peak": (wlan.get("tx") or {}).get("peak"),
        "wlan_tx_p95": (wlan.get("tx") or {}).get("p95"),
        "ts_rx_avg": (ts.get("rx") or {}).get("avg"),
        "ts_tx_avg": (ts.get("tx") or {}).get("avg"),
        "ts_rx_peak": (ts.get("rx") or {}).get("peak"),
        "ts_tx_peak": (ts.get("tx") or {}).get("peak"),
        "rx_bps": ((cur.get("wlan0") or {}).get("rx_bps") or (wlan.get("rx") or {}).get("avg")),
        "tx_bps": ((cur.get("wlan0") or {}).get("tx_bps") or (wlan.get("tx") or {}).get("avg")),
        "signal_dbm": wifi.get("signal_dbm"),
        "wifi_tx_mbps": wifi.get("tx_mbps"),
        "gw_ms": (lat.get("gateway") or {}).get("avg_ms"),
        "gw_jitter": (lat.get("gateway") or {}).get("jitter_ms"),
        "wan_ms": (lat.get("wan") or {}).get("avg_ms"),
        "wan_jitter": (lat.get("wan") or {}).get("jitter_ms"),
        "wan_loss": (lat.get("wan") or {}).get("loss_pct"),
        "risk_score": risk.get("score"),
        "stream_n": streams.get("playing"),
        "stream_bps": streams.get("bitrate_total"),
        "up_bps": cap.get("upload_bps"),
    }


HIST_KEYS = (
    "wlan_rx_avg", "wlan_rx_peak", "wlan_rx_p95",
    "wlan_tx_avg", "wlan_tx_peak", "wlan_tx_p95",
    "ts_rx_avg", "ts_tx_avg", "ts_rx_peak", "ts_tx_peak",
    "rx_bps", "tx_bps", "signal_dbm", "wifi_tx_mbps",
    "gw_ms", "gw_jitter", "wan_ms", "wan_jitter", "wan_loss",
    "risk_score", "stream_n", "stream_bps", "up_bps",
)


def oneshot_context() -> dict:
    """Cheap one-off readings when the sampler's minute file is stale."""
    wifi = wifi_link()
    gw = ping_host(default_gateway() or "", 3)
    wan = ping_host(WAN_PING_HOST, 3)
    streams = jellyfin_streams()
    ts_info = tailscale_path_info()
    cpu, _ = read_cpu_util()
    return {
        "wifi": wifi,
        "latency": latency_public(gw, wan),
        "streams": streams,
        "tailscale": ts_info,
        "cpu_util_pct": cpu,
    }


def collect_for_stats(sample: dict, net: dict, now: int) -> dict:
    """Build the bandwidth section for stats.json, using the sampler's
    minute file when fresh, otherwise a cheap oneshot."""
    minute_doc = read_json(MINUTE_PATH, {}) or {}
    minute_t = int(minute_doc.get("t") or 0)
    stale = (now - minute_t) > 180 if minute_t else True
    if not stale:
        wifi = minute_doc.get("wifi") or wifi_link()
        latency = minute_doc.get("latency") or {}
        streams = jellyfin_streams() or minute_doc.get("streams") or {}
        ts_info = tailscale_path_info()
        tp = minute_doc.get("throughput") or {}
        rates = {
            "wlan0": tp.get("wlan0") or {},
            "tailscale0": tp.get("tailscale0") or {},
        }
        minute = tp.get("minute")
        cpu = sample.get("util_pct")
        if cpu is None:
            cpu = minute_doc.get("cpu_util_pct")
    else:
        ctx = oneshot_context()
        wifi, latency, streams, ts_info = ctx["wifi"], ctx["latency"], ctx["streams"], ctx["tailscale"]
        interval = int((net or {}).get("interval_s") or 0)
        # Fall back to this collector's 1-minute physical rates for wlan0.
        rx = (net or {}).get("physical_rx")
        tx = (net or {}).get("physical_tx")
        wlan = {}
        if interval > 0 and rx is not None:
            wlan = {"rx_bps": int(rx * 8 / interval), "tx_bps": int(tx * 8 / interval)}
        rates = {"wlan0": wlan, "tailscale0": {}}
        minute = None
        cpu = sample.get("util_pct")

    maybe_speedtest(streams)
    speed = load_speedtest()
    risk = compute_risk(wifi, latency, streams, speed, {
        "wlan0": rates.get("wlan0") or {},
        "tailscale0": rates.get("tailscale0") or {},
        "minute": minute,
    }, cpu, ts_info)
    payload = page_payload(now, rates, minute, wifi, latency, streams, speed, ts_info, cpu, risk)
    payload["sampler_fresh"] = not stale
    return payload
