#!/usr/bin/env python3
"""Lightweight 5-second bandwidth sampler.

Runs from cron once a minute, samples the Wi-Fi (wlp3s0) and tailscale0 counters ~11 times,
pings and Wi-Fi quality less often, writes:
  ~/media-stack/requests-data/live-bandwidth.json  (for /api/live-bandwidth)
  ~/pi-temp-dashboard/bandwidth-minute.json        (for collect.py)

Designed to stay light: only sysfs reads every 5s, iw every 15s,
a 4-packet ping every 30s, and a short Jellyfin /Sessions call every 10s.
"""
from __future__ import annotations

import fcntl
import os
import sys
import time
from pathlib import Path

DIR = Path(os.environ.get("BEELINK_DASH_DIR", os.path.expanduser("~/beelink-dashboard/data")))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bandwidth_lib as bw  # noqa: E402

LOCK = DIR / "bandwidth.lock"
SAMPLES = 11
INTERVAL = 5.0
WIFI_EVERY = 3   # 15s
PING_EVERY = 6   # 30s
JF_EVERY = 2     # 10s


def acquire():
    DIR.mkdir(parents=True, exist_ok=True)
    fh = LOCK.open("a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(0)
    return fh


def main():
    lock = acquire()
    started = time.time()
    cpu_prev = None
    prev = None
    prev_t = None
    rate_samples = []
    last_rates = {"wlan0": {}, "tailscale0": {}}
    wifi = bw.wifi_link()
    gw_host = bw.default_gateway()
    gw_ping = bw.ping_host(gw_host or "", 3)
    wan_ping = bw.ping_host(bw.WAN_PING_HOST, 3)
    latency = bw.latency_public(gw_ping, wan_ping)
    streams = bw.jellyfin_streams()
    ts_info = bw.tailscale_path_info()
    cpu_util, cpu_prev = bw.read_cpu_util(None)
    speed = bw.load_speedtest()
    minute = None

    def publish(rates, now):
        nonlocal minute
        if rate_samples:
            minute = {
                "wlan0": bw.summarize_rates(rate_samples, "wlan0"),
                "tailscale0": bw.summarize_rates(rate_samples, "tailscale0"),
                "samples": len(rate_samples),
            }
        risk = bw.compute_risk(wifi, latency, streams, speed, {
            "wlan0": rates.get("wlan0") or {},
            "tailscale0": rates.get("tailscale0") or {},
            "minute": minute,
        }, cpu_util, ts_info)
        payload = bw.live_payload(
            now, rates, minute, wifi, latency, streams, speed, ts_info, cpu_util, risk,
        )
        bw.atomic_write(bw.LIVE_PATH, __import__("json").dumps(payload, separators=(",", ":")) + "\n")
        return risk

    # First reading seeds counters; no rate yet.
    prev = bw.iface_bytes()
    prev_t = time.time()
    cpu_util, cpu_prev = bw.read_cpu_util(cpu_prev)
    time.sleep(min(INTERVAL, 1.0))

    for i in range(SAMPLES):
        now_t = time.time()
        cur = bw.iface_bytes()
        dt = now_t - prev_t
        rates = bw.rates_from(prev, cur, dt)
        last_rates = rates
        rate_samples.append(rates)
        prev, prev_t = cur, now_t
        cpu_util, cpu_prev = bw.read_cpu_util(cpu_prev)

        if i % WIFI_EVERY == 0:
            wifi = bw.wifi_link()
        if i % PING_EVERY == 0 and i > 0:
            gw_host = gw_host or bw.default_gateway()
            gw_ping = bw.ping_host(gw_host or "", 4)
            wan_ping = bw.ping_host(bw.WAN_PING_HOST, 4)
            latency = bw.latency_public(gw_ping, wan_ping)
        if i % JF_EVERY == 0 and i > 0:
            streams = bw.jellyfin_streams()
            ts_info = bw.tailscale_path_info()

        publish(rates, int(now_t))
        remaining = INTERVAL - (time.time() - now_t)
        if remaining > 0.05 and i < SAMPLES - 1:
            # Don't run past ~58s so cron can start the next minute cleanly.
            if time.time() - started + remaining > 58:
                break
            time.sleep(remaining)

    now = int(time.time())
    risk = publish(last_rates, now)
    minute_out = {
        "t": now,
        "throughput": {
            "wlan0": last_rates.get("wlan0") or {},
            "tailscale0": last_rates.get("tailscale0") or {},
            "minute": minute,
        },
        "wifi": wifi,
        "latency": latency,
        "streams": streams,
        "tailscale": ts_info,
        "cpu_util_pct": cpu_util,
        "speedtest": speed,
        "risk": risk,
    }
    import json
    bw.atomic_write(bw.MINUTE_PATH, json.dumps(minute_out, separators=(",", ":")) + "\n")
    print(
        time.strftime("%F %T"),
        f"wlan_tx={(last_rates.get('wlan0') or {}).get('tx_bps')}",
        f"wlan_rx={(last_rates.get('wlan0') or {}).get('rx_bps')}",
        f"risk={(risk or {}).get('score')}",
        f"streams={(streams or {}).get('playing')}",
        f"samples={len(rate_samples)}",
        flush=True,
    )
    del lock


if __name__ == "__main__":
    main()
