#!/usr/bin/env python3
"""Collect Beelink SEi (i5-8279U) analytics every minute: CPU package/core
temperatures, clock, thermal-throttle counters, per-core load, RAM, iGPU /
Quick Sync activity, Jellyfin transcodes, Docker status, network usage,
storage, bandwidth and electricity (real RAPL package watts + an estimate for
the rest of the box).

Writes data/stats.json for the public dashboard and sends overheating alerts
via ntfy (phone + optional email).

Runs as the normal (non-root) user from the beelink-dash-collect systemd timer.
Readings that need root (RAPL energy counters, intel_gpu_top, SMART) come from
data/priv.json, written by priv_helper.py from a separate root timer.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
import bandwidth_lib
import hardware

DIR = Path(os.environ.get("BEELINK_DASH_DIR", os.path.expanduser("~/beelink-dashboard/data")))
CONFIG_PATH = DIR / "config.env"
STATE_PATH = DIR / "state.json"
HISTORY_PATH = DIR / "history.jsonl"
DAILY_PATH = DIR / "daily.json"
STATS_PATH = DIR / "stats.json"
# Seeding from the old cloud-stats collector is disabled on the Beelink.
CLOUD_STATS = Path(os.environ.get("CLOUD_STATS", "/nonexistent/cloud-stats.json"))
HOST = os.environ.get("BEELINK_DASH_HOST", "Beelink SEi")

# Intel i5-8279U: TjMax 100 °C. It is normal for a mini PC to touch the
# 80s under a burst; sustained 90+ °C or thermal-throttle events mean the
# fan/heatsink needs attention.
ALERT_TEMP = float(os.environ.get("BEELINK_ALERT_TEMP", 90.0))
RECOVERY_TEMP = float(os.environ.get("BEELINK_RECOVERY_TEMP", 80.0))
AMBER_TEMP = 70.0
RED_TEMP = 85.0
NVME_ALERT_TEMP = float(os.environ.get("BEELINK_NVME_ALERT_TEMP", 70.0))
STREAK_NEEDED = 2
COOLDOWN_S = 30 * 60
HISTORY_DAYS = 7
SAMPLE_EVERY_S = 60


# Physical NICs carry real LAN/ISP traffic. tailscale0 is an overlay whose
# bytes also traverse wlp3s0, so it is shown separately and not added
# into the combined today/month totals going forward.
PHYSICAL_IFACES = ("wlp3s0", "enp1s0")
OVERLAY_IFACES = ("tailscale0",)
WATCH_IFACES = PHYSICAL_IFACES + OVERLAY_IFACES
# Same drive UUIDs as ~/cloud-stats/collector.sh
DISK_UUIDS = (
    "631c992e-b2ca-46b0-8323-9d860c1ef321",
    "6b12ee28-32e7-484c-b95b-346c05b377b3",
)
# Real CPU package watts come from Intel RAPL (priv.json). The rest of the
# box has no meter, so it is estimated and added on top.
POWER_PLATFORM_W = 3.0      # board, chipset, NVMe, Wi-Fi, fan
POWER_HDD_W = 2.5           # each spinning USB hard drive
POWER_USB_SSD_W = 0.5       # Samsung T5 idle-ish
POWER_PSU_EFF = 0.87        # external brick efficiency
POWER_FALLBACK_BASE_W = 4.0  # used only if RAPL is unavailable
POWER_FALLBACK_CPU_W = 22.0  # i5-8279U ~28 W TDP, scaled by utilization
DEFAULT_KWH_RATE = 0.30
POWER_MODEL = "(RAPL CPU package watts + 3.0 W platform + 2.5 W per USB hard drive + 0.5 W per USB SSD) ÷ 0.87 PSU efficiency"

STORAGE_POOL = "/mnt/storage"
STORAGE_DRIVES = (
    {"id": "data", "path": "/mnt/data", "label": "DATA drive (pool member)", "in_pool": True},
    {"id": "backup", "path": "/mnt/backup", "label": "BACKUP drive (pool member)", "in_pool": True},
    {"id": "ssd", "path": "/mnt/ssd", "label": "Samsung T5 SSD (pool member)", "in_pool": True},
    {"id": "nvme_pool", "path": "/mnt/nvme-pool", "label": "NVMe pool image (pool member)", "in_pool": True},
    {"id": "system", "path": "/", "label": "System NVMe (/)", "in_pool": False},
)
# Fixed-size ext4 image on / that backs the nvme_pool branch. Its bytes are
# already counted inside the pool, so they are subtracted from "/" in the
# all-drives total (otherwise the same NVMe space would be counted twice).
POOL_IMAGES = tuple(p for p in os.environ.get("BEELINK_POOL_IMAGES", "/srv/nvme-pool.img").split() if p)
# Folder breakdown is expensive on spinning disks; run at most hourly.
# Do not use du -x on the mergerfs pool: mergerfs reports each file's
# underlying device, so -x would silently skip the other drive.
STORAGE_FOLDER_EVERY_S = 3600
STORAGE_FOLDERS = (
    {"id": "nextcloud", "label": "Nextcloud data", "via": "docker",
     "container": "nextcloud_app", "user": "www-data", "path": "/data/nextcloud"},
    {"id": "movies", "label": "Movies", "path": "/mnt/storage/media/Movies"},
    {"id": "shows", "label": "Shows", "path": "/mnt/storage/media/Shows"},
    {"id": "home_videos", "label": "Home Videos", "path": "/mnt/storage/media/Home Videos"},
    {"id": "downloads", "label": "Downloads", "path": "/mnt/storage/media/Downloads"},
    {"id": "downloading", "label": "Downloading", "path": "/mnt/storage/media/Downloading"},
    {"id": "downloads_incomplete", "label": "Downloads (in progress)",
     "path": "/mnt/storage/media/Downloads/incomplete", "parent": "downloads"},
)
def load_env(path: Path) -> dict:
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


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def atomic_write(path: Path, text: str, mode: int | None = None):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


def sh(cmd: list[str], timeout: int = 5) -> str:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()
    except Exception:
        return ""


def measure_temp() -> float | None:
    """CPU package temperature from coretemp (lm-sensors' source)."""
    return hardware.cpu_package_temp()


def measure_clock_mhz() -> float | None:
    """Average current clock across all logical CPUs."""
    return hardware.cpu_clock_mhz()


def throttle_from(hw: dict) -> tuple[str, dict]:
    """x86 thermal throttle state from the kernel's per-CPU event counters."""
    thr = (hw or {}).get("throttle") or {}
    temps = (hw or {}).get("temps") or {}
    nvme = temps.get("nvme_c")
    raw = f"pkg {thr.get('package', '—')} · core {thr.get('core', '—')}"
    flags = {
        "active": bool(thr.get("active")),
        "throttled": bool(thr.get("active")),
        "package_events_new": int(thr.get("new_package_events") or 0),
        "core_events_new": int(thr.get("new_core_events") or 0),
        "package_count": thr.get("package"),
        "core_count": thr.get("core"),
        "throttled_occurred": bool(thr.get("occurred")),
        "nvme_hot": bool(nvme is not None and nvme >= NVME_ALERT_TEMP),
        "nvme_c": nvme,
    }
    return raw, flags


def cpu_times() -> tuple[tuple[int, int], list[tuple[int, int]]]:
    """Return ((total, idle), [(core_total, core_idle), ...]) from /proc/stat."""
    totals = []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu"):
                break
            parts = line.split()
            nums = [int(x) for x in parts[1:11]]  # user..guest_nice, pad-safe
            while len(nums) < 8:
                nums.append(0)
            idle = nums[3] + nums[4]  # idle + iowait
            total = sum(nums)
            totals.append((total, idle))
    return totals[0], totals[1:]


def util_pct(prev: tuple[int, int] | None, cur: tuple[int, int]) -> int | None:
    if not prev:
        return None
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return None
    return max(0, min(100, int(round(100.0 * (dt - di) / dt))))


def loadavg() -> tuple[float, float, float]:
    a, b, c, *_ = Path("/proc/loadavg").read_text().split()
    return float(a), float(b), float(c)


def uptime_s() -> int:
    return int(float(Path("/proc/uptime").read_text().split()[0]))


def append_history(sample: dict):
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY_PATH.open("a") as f:
        f.write(json.dumps(sample, separators=(",", ":")) + "\n")
    cutoff = int(time.time()) - HISTORY_DAYS * 86400
    # Fast path: rows are appended in time order, so if the oldest row is still
    # inside the retention window nothing needs trimming. This avoids reading and
    # JSON-parsing the whole 7-day file on every one-minute run.
    try:
        with HISTORY_PATH.open() as f:
            for first in f:
                if not first.strip():
                    continue
                try:
                    if json.loads(first).get("t", 0) >= cutoff:
                        return
                except Exception:
                    pass  # unreadable first row: fall through to the full trim
                break
    except FileNotFoundError:
        return
    try:
        lines = HISTORY_PATH.read_text().splitlines()
    except FileNotFoundError:
        return
    kept = []
    for line in lines:
        try:
            t = json.loads(line).get("t", 0)
        except Exception:
            continue
        if t >= cutoff:
            kept.append(line)
    if len(kept) < len(lines):
        atomic_write(HISTORY_PATH, "\n".join(kept) + ("\n" if kept else ""))


def load_history() -> list[dict]:
    rows = []
    if not HISTORY_PATH.is_file():
        return rows
    for line in HISTORY_PATH.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows



def compact_number(v):
    """Write whole-number floats (e.g. 45.0) as ints (45) to save bytes."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def columnar_history(rows: list[dict]) -> dict:
    """Store a history as columns instead of repeating every key name on every row.

    Output: {"format": "columns", "n": <rows>, "cols": {key: [values...]},
             "ifaces": {iface: {"rx": [...], "tx": [...]}}}
    Missing values become null. site/assets/dashboard.js expands this back into the
    usual list of row objects, so pages keep working unchanged (and still accept the
    old list format).
    """
    keys: list[str] = []
    names: list[str] = []
    has_ifaces = False
    for r in rows:
        for k in r:
            if k == "ifaces":
                has_ifaces = True
            elif k not in keys:
                keys.append(k)
        for name in (r.get("ifaces") or {}):
            if name not in names:
                names.append(name)
    out: dict = {"format": "columns", "n": len(rows),
                 "cols": {k: [compact_number(r.get(k)) for r in rows] for k in keys}}
    if has_ifaces:
        out["ifaces"] = {
            name: {d: [compact_number(((r.get("ifaces") or {}).get(name) or {}).get(d)) for r in rows]
                   for d in ("rx", "tx")}
            for name in names
        }
    return out


def downsample(rows: list[dict], bucket_s: int, start: int, now: int) -> list[dict]:
    if not rows:
        return []
    buckets: dict[int, list[dict]] = {}
    for r in rows:
        t = r.get("t")
        if t is None or t < start or t > now:
            continue
        b = t - (t % bucket_s)
        buckets.setdefault(b, []).append(r)

    def avg(vals):
        vals = [v for v in vals if v is not None]
        if not vals:
            return None
        return round(sum(vals) / len(vals), 2)

    def mx(vals):
        vals = [v for v in vals if v is not None]
        return None if not vals else round(max(vals), 1)

    def sm(vals):
        vals = [v for v in vals if v is not None]
        return 0 if not vals else int(sum(vals))

    out = []
    for b in sorted(buckets):
        g = buckets[b]
        ifaces = {}
        for x in g:
            for name, counters in (x.get("ifaces") or {}).items():
                slot = ifaces.setdefault(name, {"rx": 0, "tx": 0})
                slot["rx"] += int(counters.get("rx") or 0)
                slot["tx"] += int(counters.get("tx") or 0)
        out.append({
            "t": b,
            "temp_c": avg([x.get("temp_c") for x in g]),
            "temp_max": mx([x.get("temp_c") for x in g]),
            "util_pct": avg([x.get("util_pct") for x in g]),
            "clock_mhz": avg([x.get("clock_mhz") for x in g]),
            "throttled": any(x.get("throttled") for x in g),
            "watts": avg([x.get("watts") for x in g]),
            "rx": sm([x.get("rx") for x in g]),
            "tx": sm([x.get("tx") for x in g]),
            "ifaces": ifaces,
            "storage_used": avg([x.get("storage_used") for x in g]),
            "storage_free": avg([x.get("storage_free") for x in g]),
            "storage_total": avg([x.get("storage_total") for x in g]),
            "data_used": avg([x.get("data_used") for x in g]),
            "backup_used": avg([x.get("backup_used") for x in g]),
            "ssd_used": avg([x.get("ssd_used") for x in g]),
            "all_used": avg([x.get("all_used") for x in g]),
            "pkg_w": avg([x.get("pkg_w") for x in g]),
            "mem_pct": avg([x.get("mem_pct") for x in g]),
            "nvme_c": avg([x.get("nvme_c") for x in g]),
            "gpu_video": avg([x.get("gpu_video") for x in g]),
            "gpu_video_max": mx([x.get("gpu_video") for x in g]),
            "gpu_render": avg([x.get("gpu_render") for x in g]),
            "transcodes": avg([x.get("transcodes") for x in g]),
            "wlan_rx_avg": avg([x.get("wlan_rx_avg") for x in g]),
            "wlan_rx_peak": mx([x.get("wlan_rx_peak") for x in g]),
            "wlan_rx_p95": avg([x.get("wlan_rx_p95") for x in g]),
            "wlan_tx_avg": avg([x.get("wlan_tx_avg") for x in g]),
            "wlan_tx_peak": mx([x.get("wlan_tx_peak") for x in g]),
            "wlan_tx_p95": avg([x.get("wlan_tx_p95") for x in g]),
            "ts_rx_avg": avg([x.get("ts_rx_avg") for x in g]),
            "ts_tx_avg": avg([x.get("ts_tx_avg") for x in g]),
            "ts_rx_peak": mx([x.get("ts_rx_peak") for x in g]),
            "ts_tx_peak": mx([x.get("ts_tx_peak") for x in g]),
            "rx_bps": avg([x.get("rx_bps") for x in g]),
            "tx_bps": avg([x.get("tx_bps") for x in g]),
            "signal_dbm": avg([x.get("signal_dbm") for x in g]),
            "wifi_tx_mbps": avg([x.get("wifi_tx_mbps") for x in g]),
            "gw_ms": avg([x.get("gw_ms") for x in g]),
            "gw_jitter": avg([x.get("gw_jitter") for x in g]),
            "wan_ms": avg([x.get("wan_ms") for x in g]),
            "wan_jitter": avg([x.get("wan_jitter") for x in g]),
            "wan_loss": avg([x.get("wan_loss") for x in g]),
            "risk_score": avg([x.get("risk_score") for x in g]),
            "stream_n": avg([x.get("stream_n") for x in g]),
            "stream_bps": avg([x.get("stream_bps") for x in g]),
            "up_bps": avg([x.get("up_bps") for x in g]),
        })
    return out


def iface_counters() -> dict:
    out = {}
    for name in WATCH_IFACES:
        rx_p = Path(f"/sys/class/net/{name}/statistics/rx_bytes")
        tx_p = Path(f"/sys/class/net/{name}/statistics/tx_bytes")
        if not rx_p.is_file() or not tx_p.is_file():
            continue
        try:
            out[name] = {"rx": int(rx_p.read_text()), "tx": int(tx_p.read_text())}
        except Exception:
            continue
    return out


def list_disks() -> list[str]:
    """Parent block devices of the USB/data mounts (sdX), for activity + power."""
    names = []
    for d in STORAGE_DRIVES:
        if d["path"] == "/":
            continue
        src = (_parse_mounts().get(d["path"]) or {}).get("source") or ""
        if not src.startswith("/dev/"):
            continue
        out = sh(["lsblk", "-no", "pkname", src])
        name = (out.splitlines()[0].strip() if out else "")
        if name and name not in names:
            names.append(name)
    return names


def is_rotational(name: str) -> bool:
    try:
        return Path(f"/sys/block/{name}/queue/rotational").read_text().strip() == "1"
    except Exception:
        return True


def disk_activity(state: dict, disks: list[str]) -> list[dict]:
    rows = []
    last = state.get("disk_io") or {}
    new_last = dict(last)
    for name in disks:
        path = Path(f"/sys/block/{name}/stat")
        if not path.is_file():
            rows.append({"name": name, "io_active": None})
            continue
        try:
            parts = path.read_text().split()
            io = int(parts[2]) + int(parts[6])  # sectors read + written
        except Exception:
            rows.append({"name": name, "io_active": None})
            continue
        prev = last.get(name)
        rows.append({"name": name, "io_active": (None if prev is None else io != prev)})
        new_last[name] = io
    state["disk_io"] = new_last
    return rows


def parse_tailscale_metrics() -> dict:
    raw = sh(["tailscale", "metrics"])
    inbound, outbound = {}, {}
    serve_in = 0
    serve_out = 0
    pat = re.compile(r'^([A-Za-z0-9_]+)(?:\{([^}]*)\})?\s+([0-9.eE+-]+)\s*$')
    def labels(s):
        out = {}
        if not s:
            return out
        for part in s.split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
        return out
    for line in raw.splitlines():
        m = pat.match(line.strip())
        if not m:
            continue
        name, lab, val = m.group(1), labels(m.group(2)), float(m.group(3))
        path = lab.get("path") or "unknown"
        if name == "tailscaled_inbound_bytes_total":
            inbound[path] = inbound.get(path, 0) + int(val)
        elif name == "tailscaled_outbound_bytes_total":
            outbound[path] = outbound.get(path, 0) + int(val)
        elif name == "tailscaled_serve_inbound_bytes_total":
            serve_in += int(val)
        elif name == "tailscaled_serve_outbound_bytes_total":
            serve_out += int(val)
    return {
        "inbound_by_path": inbound,
        "outbound_by_path": outbound,
        "inbound": sum(inbound.values()),
        "outbound": sum(outbound.values()),
        "serve_in": serve_in,
        "serve_out": serve_out,
    }


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        return ""


def maybe_seed_from_cloud_stats(state: dict):
    """Copy today's/month's running totals from the existing cloud-stats collector
    so the dashboards do not start at zero mid-day. Only runs once."""
    if state.get("seeded_from_cloud_stats"):
        return
    data = read_json(CLOUD_STATS, None)
    if not isinstance(data, dict):
        return
    today = time.strftime("%Y-%m-%d")
    month = time.strftime("%Y-%m")
    net = data.get("network") or {}
    pwr = data.get("power") or {}
    if (net.get("today") or {}).get("date") == today:
        if not state.get("day_rx") and not state.get("day_tx"):
            state["day_rx"] = int((net["today"].get("rx") or 0))
            state["day_tx"] = int((net["today"].get("tx") or 0))
    if (net.get("month") or {}).get("month") == month:
        if not state.get("mon_rx") and not state.get("mon_tx"):
            state["mon_rx"] = int((net["month"].get("rx") or 0))
            state["mon_tx"] = int((net["month"].get("tx") or 0))
    if not state.get("day_wh"):
        state["day_wh"] = float(pwr.get("today_kwh") or 0) * 1000.0
    if not state.get("mon_wh"):
        state["mon_wh"] = float(pwr.get("month_kwh") or 0) * 1000.0
    state["seeded_from_cloud_stats"] = True


def save_daily_snapshot(state: dict):
    daily = read_json(DAILY_PATH, [])
    if not isinstance(daily, list):
        daily = []
    daily = [d for d in daily if d.get("date") != state.get("day")]
    daily.append({
        "date": state.get("day"),
        "rx": int(state.get("day_rx") or 0),
        "tx": int(state.get("day_tx") or 0),
        "kwh": round(float(state.get("day_wh") or 0) / 1000.0, 4),
        "temp_max": state.get("day_temp_max"),
        "temp_min": state.get("day_temp_min"),
        "interfaces": state.get("day_ifaces") or {},
        "tailscale": state.get("day_tailscale") or {},
        "storage_used": state.get("storage_used"),
        "storage_free": state.get("storage_free"),
        "storage_total": state.get("storage_total"),
    })
    daily = daily[-90:]
    atomic_write(DAILY_PATH, json.dumps(daily, separators=(",", ":")) + "\n")


def roll_period(state: dict, now: int):
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    month = time.strftime("%Y-%m", time.localtime(now))
    if state.get("day") and state["day"] != today:
        save_daily_snapshot(state)
        state["day_rx"] = 0
        state["day_tx"] = 0
        state["day_wh"] = 0.0
        state["day_pkg_wh"] = 0.0
        state["day_ifaces"] = {}
        state["day_tailscale"] = {}
        state["day_temp_max"] = None
        state["day_temp_min"] = None
    if state.get("month") and state["month"] != month:
        state["mon_rx"] = 0
        state["mon_tx"] = 0
        state["mon_wh"] = 0.0
    state["day"] = today
    state["month"] = month


def _delta(prev, cur, reset) -> int:
    if prev is None or reset:
        return 0
    if cur < prev:  # counter rolled or interface bounced
        return cur
    return cur - prev


def add_day_iface(state: dict, name: str, drx: int, dtx: int):
    ifaces = state.setdefault("day_ifaces", {})
    slot = ifaces.setdefault(name, {"rx": 0, "tx": 0})
    slot["rx"] = int(slot.get("rx") or 0) + drx
    slot["tx"] = int(slot.get("tx") or 0) + dtx
    mif = state.setdefault("mon_ifaces", {})
    mslot = mif.setdefault(name, {"rx": 0, "tx": 0})
    mslot["rx"] = int(mslot.get("rx") or 0) + drx
    mslot["tx"] = int(mslot.get("tx") or 0) + dtx


def account_network(state: dict, now: int, rebooted: bool) -> dict:
    last_ts = int(state.get("last_sample") or 0)
    interval = now - last_ts if last_ts and not rebooted else 0
    if interval < 0 or interval > 600:
        interval = 0
    cur = iface_counters()
    last = state.get("iface_last") or {}
    first = not last
    deltas = {}
    phys_rx = phys_tx = 0
    for name, ctr in cur.items():
        prev = last.get(name)
        prx = prev.get("rx") if isinstance(prev, dict) else None
        ptx = prev.get("tx") if isinstance(prev, dict) else None
        drx = _delta(prx, ctr["rx"], rebooted or first)
        dtx = _delta(ptx, ctr["tx"], rebooted or first)
        deltas[name] = {"rx": drx, "tx": dtx}
        add_day_iface(state, name, drx, dtx)
        if name in PHYSICAL_IFACES:
            phys_rx += drx
            phys_tx += dtx
    state["day_rx"] = int(state.get("day_rx") or 0) + phys_rx
    state["day_tx"] = int(state.get("day_tx") or 0) + phys_tx
    state["mon_rx"] = int(state.get("mon_rx") or 0) + phys_rx
    state["mon_tx"] = int(state.get("mon_tx") or 0) + phys_tx
    state["iface_last"] = cur

    ts = parse_tailscale_metrics()
    ts_last = state.get("ts_last") or {}
    def acc(key, cur_val):
        prev = ts_last.get(key)
        d = _delta(prev, cur_val, rebooted or (prev is None))
        bag = state.setdefault("day_tailscale", {})
        bag[key] = int(bag.get(key) or 0) + d
        mbag = state.setdefault("mon_tailscale", {})
        mbag[key] = int(mbag.get(key) or 0) + d
        return d
    ts_deltas = {
        "inbound": acc("inbound", ts["inbound"]),
        "outbound": acc("outbound", ts["outbound"]),
        "serve_in": acc("serve_in", ts["serve_in"]),
        "serve_out": acc("serve_out", ts["serve_out"]),
    }
    # Path-level day totals
    day_paths_in = state.setdefault("day_ts_in_paths", {})
    day_paths_out = state.setdefault("day_ts_out_paths", {})
    last_in = ts_last.get("inbound_by_path") or {}
    last_out = ts_last.get("outbound_by_path") or {}
    for path, val in ts["inbound_by_path"].items():
        day_paths_in[path] = int(day_paths_in.get(path) or 0) + _delta(last_in.get(path), val, rebooted or path not in last_in)
    for path, val in ts["outbound_by_path"].items():
        day_paths_out[path] = int(day_paths_out.get(path) or 0) + _delta(last_out.get(path), val, rebooted or path not in last_out)
    state["ts_last"] = ts
    return {
        "counters": cur,
        "deltas": deltas,
        "physical_rx": phys_rx,
        "physical_tx": phys_tx,
        "interval_s": interval,
        "tailscale": ts,
        "tailscale_deltas": ts_deltas,
    }


def account_power(state: dict, now: int, util_pct, rebooted: bool, hw: dict | None = None) -> dict:
    disks = list_disks()
    disk_rows = disk_activity(state, disks)
    for r in disk_rows:
        r["rotational"] = is_rotational(r["name"])
    hdds = sum(1 for r in disk_rows if r.get("rotational"))
    ssds = len(disk_rows) - hdds
    rapl = (hw or {}).get("rapl") or {}
    pkg = rapl.get("package_w")
    u = 0 if util_pct is None else util_pct
    measured = pkg is not None
    if measured:
        dc = pkg + POWER_PLATFORM_W + POWER_HDD_W * hdds + POWER_USB_SSD_W * ssds
    else:
        dc = POWER_FALLBACK_BASE_W + POWER_FALLBACK_CPU_W * u / 100.0 + POWER_PLATFORM_W + POWER_HDD_W * hdds + POWER_USB_SSD_W * ssds
    watts = round(dc / POWER_PSU_EFF, 2)
    last = int(state.get("last_sample") or 0)
    elapsed = now - last if last else 0
    if rebooted or last == 0 or elapsed < 0 or elapsed > 600:
        elapsed = 0
    wh = watts * elapsed / 3600.0
    state["day_wh"] = float(state.get("day_wh") or 0) + wh
    state["mon_wh"] = float(state.get("mon_wh") or 0) + wh
    pkg_wh = (pkg or 0) * elapsed / 3600.0
    state["day_pkg_wh"] = float(state.get("day_pkg_wh") or 0) + pkg_wh
    return {
        "estimated": True,
        "measured_cpu": measured,
        "model": POWER_MODEL,
        "assumptions": [
            "CPU package watts are measured by the processor itself (Intel RAPL energy counters), averaged over each minute.",
            "RAPL covers the CPU cores, iGPU (Quick Sync) and memory controller. It does not cover the board, NVMe, Wi-Fi, fan, USB drives or power-brick losses, so those are estimated and added on top.",
            "3.0 W is added for the board, chipset, NVMe SSD, Wi-Fi and fan.",
            "Each spinning USB hard drive is counted as 2.5 W while attached; each USB SSD as 0.5 W.",
            "The DC total is divided by 0.87 to approximate wall power through the external power brick.",
            "kWh is accumulated as watts × elapsed seconds. Gaps longer than 10 minutes (box off) are not counted.",
            "If RAPL is unavailable the CPU part falls back to 4 W + 22 W × CPU utilization.",
        ],
        "watts": watts,
        "dc_watts": round(dc, 2),
        "package_w": pkg,
        "core_w": rapl.get("core_w"),
        "uncore_w": rapl.get("uncore_w"),
        "dram_w": rapl.get("dram_w"),
        "disks": disk_rows,
        "disk_count": len(disk_rows),
        "hdd_count": hdds,
        "ssd_count": ssds,
        "today_kwh": round(float(state.get("day_wh") or 0) / 1000.0, 4),
        "month_kwh": round(float(state.get("mon_wh") or 0) / 1000.0, 4),
        "today_cpu_kwh": round(float(state.get("day_pkg_wh") or 0) / 1000.0, 4),
        "default_rate_usd_per_kwh": DEFAULT_KWH_RATE,
        "rate_label": "California default — editable on the dashboard",
    }


def update_temp_extrema(state: dict, temp):
    if temp is None:
        return
    cur_max = state.get("day_temp_max")
    cur_min = state.get("day_temp_min")
    state["day_temp_max"] = temp if cur_max is None else max(cur_max, temp)
    state["day_temp_min"] = temp if cur_min is None else min(cur_min, temp)


def daily_rows(state: dict) -> list[dict]:
    rows = read_json(DAILY_PATH, [])
    if not isinstance(rows, list):
        rows = []
    today = {
        "date": state.get("day"),
        "rx": int(state.get("day_rx") or 0),
        "tx": int(state.get("day_tx") or 0),
        "kwh": round(float(state.get("day_wh") or 0) / 1000.0, 4),
        "temp_max": state.get("day_temp_max"),
        "temp_min": state.get("day_temp_min"),
        "interfaces": state.get("day_ifaces") or {},
        "tailscale": state.get("day_tailscale") or {},
        "storage_used": state.get("storage_used"),
        "storage_free": state.get("storage_free"),
        "storage_total": state.get("storage_total"),
        "partial": True,
    }
    rows = [r for r in rows if r.get("date") != today["date"]]
    rows.append(today)
    return rows[-30:]



def _parse_mounts() -> dict:
    """path -> (source, fstype) from /proc/mounts."""
    out = {}
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 3:
                # unescape octal (e.g. spaces)
                target = parts[1].encode("utf-8").decode("unicode_escape")
                out[target] = {"source": parts[0], "fstype": parts[2]}
    except Exception:
        pass
    return out


def mount_usage(path: str, label: str | None = None) -> dict | None:
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    fr = st.f_frsize
    total = fr * st.f_blocks
    bfree = fr * st.f_bfree
    bavail = fr * st.f_bavail
    used = total - bfree
    reserved = max(0, bfree - bavail)
    usable = used + bavail  # matches df Use% denominator
    percent = (round(100.0 * used / usable, 1) if usable else None)
    info = _parse_mounts().get(path) or {}
    return {
        "path": path,
        "label": label or path,
        "source": info.get("source"),
        "fstype": info.get("fstype"),
        "total": int(total),
        "used": int(used),
        "free": int(bavail),
        "reserved": int(reserved),
        "percent": percent,
    }


def _parse_du_line(out: str) -> int | None:
    if not out:
        return None
    first = out.splitlines()[0].split()
    if not first:
        return None
    try:
        return int(first[0])
    except ValueError:
        return None


def du_sizes(path: str, timeout: int = 60) -> dict:
    """Actual allocated bytes (matches df better) and apparent file size.

    Apparent size can be much larger for sparse qBittorrent files.
    Do not pass -x on mergerfs paths.
    """
    actual = _parse_du_line(sh(["du", "-s", "-B1", path], timeout=timeout))
    apparent = _parse_du_line(sh(["du", "-sb", path], timeout=timeout))
    return {"used": actual, "apparent": apparent}


def du_sizes_docker(container: str, path: str, user: str = "www-data", timeout: int = 60) -> dict:
    """Read-only size of a path inside a container. Does not change the app."""
    actual = _parse_du_line(sh(
        ["docker", "exec", "-u", user, container, "du", "-s", "-B1", path],
        timeout=timeout,
    ))
    apparent = _parse_du_line(sh(
        ["docker", "exec", "-u", user, container, "du", "-sb", path],
        timeout=timeout,
    ))
    return {"used": actual, "apparent": apparent}


def scan_storage_folders() -> list[dict]:
    items = []
    for spec in STORAGE_FOLDERS:
        if spec.get("via") == "docker":
            sizes = du_sizes_docker(spec["container"], spec["path"], spec.get("user") or "www-data")
            display_path = "nextcloud data directory"
        else:
            sizes = du_sizes(spec["path"])
            display_path = spec["path"]
        items.append({
            "id": spec["id"],
            "label": spec["label"],
            "path": display_path,
            "used": sizes.get("used"),
            "apparent": sizes.get("apparent"),
            "parent": spec.get("parent"),
        })
    return items


def account_storage(state: dict, now: int) -> dict:
    pool = mount_usage(STORAGE_POOL, "Storage pool")
    drives = []
    for d in STORAGE_DRIVES:
        u = mount_usage(d["path"], d["label"])
        if u:
            u["id"] = d["id"]
            u["in_pool"] = bool(d.get("in_pool"))
            drives.append(u)
    last = int(state.get("storage_folders_ts") or 0)
    if (now - last) >= STORAGE_FOLDER_EVERY_S or not state.get("storage_folders"):
        try:
            state["storage_folders"] = scan_storage_folders()
            state["storage_folders_ts"] = now
        except Exception:
            # Keep the previous hourly snapshot if a scan fails.
            pass
    # Grand total across every physical drive without double counting:
    # the pool already contains DATA + BACKUP, so count the pool once, then
    # add the drives that are NOT pool members (T5 SSD, system NVMe).
    img_bytes = 0
    for ip in POOL_IMAGES:
        try:
            img_bytes += os.stat(ip).st_blocks * 512
        except OSError:
            pass
    parts = [pool] if pool else []
    for d in drives:
        if d.get("in_pool"):
            continue
        if d.get("path") == "/" and img_bytes:
            d = dict(d, total=max(0, d["total"] - img_bytes), used=max(0, d["used"] - img_bytes))
            d["pool_image_bytes"] = img_bytes
            for x in drives:
                if x.get("path") == "/":
                    x["pool_image_bytes"] = img_bytes
        parts.append(d)
    all_drives = None
    if parts:
        tot = sum(x["total"] for x in parts)
        usd = sum(x["used"] for x in parts)
        fre = sum(x["free"] for x in parts)
        res = sum(x.get("reserved") or 0 for x in parts)
        all_drives = {
            "label": "All drives",
            "total": tot, "used": usd, "free": fre, "reserved": res,
            "percent": round(100.0 * usd / (usd + fre), 1) if (usd + fre) else None,
            "members": [{"id": x.get("id") or "pool", "label": x["label"], "path": x["path"]} for x in parts],
            "note": "Storage pool (DATA + BACKUP + T5 SSD + NVMe pool image, counted once) + the rest of the system NVMe (/ minus the pool image).",
        }
        state["all_used"] = usd
    if pool:
        pool["label"] = "Storage pool — media, Nextcloud & torrents save here"
        state["storage_used"] = pool["used"]
        state["storage_free"] = pool["free"]
        state["storage_total"] = pool["total"]
    return {
        "pool": pool,
        "drives": drives,
        "all_drives": all_drives,
        "folders": state.get("storage_folders") or [],
        "folders_ts": state.get("storage_folders_ts"),
        "note": "The mergerfs pool at /mnt/storage combines four branches into one volume: the DATA (/mnt/data) and BACKUP (/mnt/backup) USB drives, the Samsung T5 SSD (/mnt/ssd) and a fixed 330 GB image on the system NVMe (/mnt/nvme-pool). BACKUP is a pool member, not a copy of DATA. New files go to the branch with the most free space (mfs). The rest of the NVMe (/) stays outside the pool for Linux. Used and available come from the filesystem every minute. The folder breakdown is a du scan at most once an hour. Figures are allocated disk space (what df reports); in-progress torrents can look much larger by file size because those files are sparse.",
    }


def hardware_public(hw: dict) -> dict:
    """Hardware block for the public JSON (no serials, IPs or secrets)."""
    hw = hw or {}
    return {
        "temps": hw.get("temps") or {},
        "throttle": hw.get("throttle") or {},
        "clock": hw.get("clock") or {},
        "memory": hw.get("memory") or {},
        "gpu": hw.get("gpu"),
        "rapl": hw.get("rapl"),
        "drives": [
            {k: d.get(k) for k in ("device", "model", "protocol", "temp_c", "power_on_hours", "healthy")}
            for d in (hw.get("drives") or [])
        ],
        "docker": hw.get("docker") or [],
        "priv_fresh": bool(hw.get("priv_fresh")),
        "cpu_model": "Intel Core i5-8279U (4C/8T, UHD 655 iGPU, Quick Sync)",
    }


def media_public(bandwidth: dict, hw: dict) -> dict:
    """Jellyfin playback / transcode summary for the System page."""
    s = (bandwidth or {}).get("streams") or {}
    gpu = (hw or {}).get("gpu") or {}
    tc = int(s.get("transcoding") or 0)
    video = gpu.get("video_busy")
    return {
        "playing": int(s.get("playing") or 0),
        "sessions": int(s.get("count") or 0),
        "transcoding": tc,
        "direct": max(0, int(s.get("playing") or 0) - tc),
        "bitrate_total": s.get("bitrate_total") or 0,
        "items": s.get("items") or [],
        "quick_sync_active": bool(video and video > 0.5),
        "hw_accel": "VAAPI (/dev/dri/renderD128) — Intel Quick Sync",
        "note": "Transcodes come from the Jellyfin Sessions API. Quick Sync activity is the iGPU Video engine busy % from intel_gpu_top (1-second sample each minute); a hardware transcode shows up there, a software one shows up as CPU load instead.",
    }


def build_stats(now: int, sample: dict, throttle: dict, raw: str | None, state: dict, net: dict, power: dict, storage: dict | None = None, bandwidth: dict | None = None) -> dict:
    rows = load_history()
    last_24h = [r for r in rows if r.get("t", 0) >= now - 86400]
    temps_24 = [r["temp_c"] for r in last_24h if r.get("temp_c") is not None]
    temps_7 = [r["temp_c"] for r in rows if r.get("temp_c") is not None]
    watts_24 = [r["watts"] for r in last_24h if r.get("watts") is not None]
    ifaces_today = state.get("day_ifaces") or {}
    ifaces_month = state.get("mon_ifaces") or {}
    ifaces_boot = {n: {"rx": c["rx"], "tx": c["tx"]} for n, c in (net.get("counters") or {}).items()}
    interval = int(net.get("interval_s") or 0)
    rx = net.get("physical_rx") or 0
    tx = net.get("physical_tx") or 0
    return {
        "schema": 2,
        "generated": now,
        "host": HOST,
        "uptime_s": uptime_s(),
        "cpu": {
            "temp_c": sample.get("temp_c"),
            "util_pct": sample.get("util_pct"),
            "load1": sample.get("load1"),
            "load5": sample.get("load5"),
            "load15": sample.get("load15"),
            "clock_mhz": sample.get("clock_mhz"),
            "cores": sample.get("cores") or [],
        },
        "throttle": {"raw": raw, **throttle},
        "thresholds": {
            "green_below": AMBER_TEMP,
            "amber_below": RED_TEMP,
            "red_above": RED_TEMP,
            "nvme_alert": NVME_ALERT_TEMP,
            "tjmax": 100.0,
            "alert": ALERT_TEMP,
            "recovery": RECOVERY_TEMP,
        },
        "extrema": {
            "temp_max_24h": (round(max(temps_24), 1) if temps_24 else sample.get("temp_c")),
            "temp_min_24h": (round(min(temps_24), 1) if temps_24 else sample.get("temp_c")),
            "temp_max_7d": (round(max(temps_7), 1) if temps_7 else sample.get("temp_c")),
            "watts_avg_24h": (round(sum(watts_24) / len(watts_24), 2) if watts_24 else power.get("watts")),
            "watts_max_24h": (round(max(watts_24), 2) if watts_24 else power.get("watts")),
        },
        "network": {
            "today": {"date": state.get("day"), "rx": int(state.get("day_rx") or 0), "tx": int(state.get("day_tx") or 0), "interfaces": ifaces_today},
            "month": {"month": state.get("month"), "rx": int(state.get("mon_rx") or 0), "tx": int(state.get("mon_tx") or 0), "interfaces": ifaces_month},
            "since_boot": {"interfaces": ifaces_boot,
                           "rx": sum(ifaces_boot.get(n, {}).get("rx", 0) for n in PHYSICAL_IFACES),
                           "tx": sum(ifaces_boot.get(n, {}).get("tx", 0) for n in PHYSICAL_IFACES)},
            "interval_s": interval,
            "rates": {
                "rx_bps": (None if interval <= 0 else int(rx * 8 / interval)),
                "tx_bps": (None if interval <= 0 else int(tx * 8 / interval)),
            },
            "physical_ifaces": list(PHYSICAL_IFACES),
            "note": "Today/month totals count physical NICs only (Wi-Fi wlp3s0 + Ethernet enp1s0, currently unplugged). tailscale0 is an overlay; those bytes also travel over Wi-Fi, so they are shown separately and not added again. Totals started when the Beelink dashboard was installed.",
            "tailscale": {
                "interface_today": (state.get("day_ifaces") or {}).get("tailscale0") or {"rx": 0, "tx": 0},
                "interface_since_boot": ifaces_boot.get("tailscale0") or {"rx": 0, "tx": 0},
                "paths_today": {"inbound": state.get("day_ts_in_paths") or {}, "outbound": state.get("day_ts_out_paths") or {}},
                "paths_since_boot": {
                    "inbound": (net.get("tailscale") or {}).get("inbound_by_path") or {},
                    "outbound": (net.get("tailscale") or {}).get("outbound_by_path") or {},
                },
                "peer_bytes_today": {"rx": (state.get("day_tailscale") or {}).get("inbound") or 0,
                                     "tx": (state.get("day_tailscale") or {}).get("outbound") or 0},
                "serve_or_funnel_today": {"rx": (state.get("day_tailscale") or {}).get("serve_in") or 0,
                                          "tx": (state.get("day_tailscale") or {}).get("serve_out") or 0},
                "funnel_host": bandwidth_lib.FUNNEL_HOST,
                "funnel_note": f"Funnel is enabled on {bandwidth_lib.FUNNEL_HOST} (ports 443, 8443 and 10000). Tailscale does not publish a Funnel-only byte counter, so public/remote traffic is shown from the tailscale0 interface and Tailscale path counters (DERP vs direct). Those bytes are also included in the Wi-Fi total.",
            },
        },
        "power": power,
        "storage": storage or {},
        "hardware": hardware_public(sample.get("hw") or {}),
        "media": media_public(bandwidth or {}, sample.get("hw") or {}),
        "bandwidth": bandwidth or {},
        "daily": daily_rows(state),
        "history_24h": columnar_history(downsample(rows, SAMPLE_EVERY_S, now - 86400, now)),
        "history_7d": columnar_history(downsample(rows, 10 * 60, now - 7 * 86400, now)),
        "alert": {
            "in_alarm": bool(state.get("alarm")),
            "hot_streak": int(state.get("hot_streak") or 0),
        },
    }


def _ntfy_request(url: str, data: bytes, headers: dict, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw}
            return {"ok": True, "status": resp.status, "response": parsed}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", "replace") if e.fp else ""
        return {"ok": False, "error": f"HTTP {e.code}: {err_body[:400]}", "status": e.code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def ntfy_post(cfg: dict, title: str, body: str, priority: str, tags: str, email: bool) -> dict:
    """Send the phone/push notification first, then optionally try email.

    Email is a second request so a slow or rejected X-Email header cannot
    block or fail the push notification.
    """
    topic = cfg.get("NTFY_TOPIC", "").strip()
    if not topic:
        return {"ok": False, "error": "NTFY_TOPIC is not set"}
    base = cfg.get("NTFY_URL", "https://ntfy.sh").rstrip("/")
    url = f"{base}/{topic}"
    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": tags,
        "Content-Type": "text/plain; charset=utf-8",
    }
    token = cfg.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = body.encode("utf-8")
    phone = _ntfy_request(url, data, headers)
    result = {
        "ok": bool(phone.get("ok")),
        "status": phone.get("status"),
        "emailed": False,
        "response": phone.get("response"),
    }
    if not phone.get("ok"):
        result["error"] = phone.get("error")
        return result
    email_to = cfg.get("NTFY_EMAIL", "").strip()
    if email and email_to:
        eh = dict(headers)
        eh["Email"] = email_to
        mail = _ntfy_request(url, data, eh, timeout=12)
        if mail.get("ok"):
            result["emailed"] = True
            result["email_response"] = mail.get("response")
        else:
            result["email_error"] = mail.get("error")
    return result


def describe_reasons(temp, throttle: dict) -> list[str]:
    reasons = []
    if temp is not None and temp >= ALERT_TEMP:
        reasons.append(f"CPU package is {temp:.1f}°C (alert threshold {ALERT_TEMP:.0f}°C, TjMax 100°C)")
    if throttle.get("throttled"):
        reasons.append(
            f"Thermal throttling happened in the last minute "
            f"({throttle.get('package_events_new', 0)} package / {throttle.get('core_events_new', 0)} core events)"
        )
    if throttle.get("nvme_hot"):
        reasons.append(f"NVMe SSD is {throttle.get('nvme_c')}°C (alert threshold {NVME_ALERT_TEMP:.0f}°C)")
    return reasons


def is_hot(temp, throttle: dict) -> bool:
    if temp is not None and temp >= ALERT_TEMP:
        return True
    return bool(throttle.get("throttled") or throttle.get("nvme_hot"))


def is_recovered(temp, throttle: dict) -> bool:
    if is_hot(temp, throttle):
        return False
    if temp is None or temp >= RECOVERY_TEMP:
        return False
    return True


def send_alert(cfg: dict, kind: str, temp, throttle: dict, clock, sample: dict) -> dict:
    dash = cfg.get("DASHBOARD_URL", "").strip()
    if kind == "test":
        title = "TEST: Beelink temperature alerts"
        body = (
            "This is a test of your Beelink overheating alerts.\n"
            f"Current CPU temp: {temp if temp is not None else 'unknown'}°C\n"
            f"Clock: {clock if clock is not None else 'unknown'} MHz\n"
            f"You will get a message here if the CPU package stays at {ALERT_TEMP:.0f}°C or above, "
            f"the CPU thermal-throttles, or the NVMe passes {NVME_ALERT_TEMP:.0f}°C, for two checks in a row, "
            f"and a recovery notice once the CPU falls below {RECOVERY_TEMP:.0f}°C."
        )
        if dash:
            body += f"\nDashboard: {dash}"
        # For the test, try email as well so we can report whether it worked.
        return ntfy_post(cfg, title, body, "default", "test,thermometer", email=True)
    if kind == "alert":
        reasons = describe_reasons(temp, throttle) or ["Overheating or throttling detected"]
        title = "Beelink is overheating"
        body = (
            "Your Beelink mini PC needs attention.\n"
            + "\n".join(f"• {r}" for r in reasons)
            + f"\nClock: {clock if clock is not None else 'unknown'} MHz"
            + f"\nLoad: {sample.get('load1')} / {sample.get('load5')} / {sample.get('load15')}"
        )
        if dash:
            body += f"\nDashboard: {dash}"
        return ntfy_post(cfg, title, body, "urgent", "warning,fire,thermometer", email=True)
    # recovery
    title = "Beelink temperature is back to normal"
    body = (
        f"CPU temperature has fallen to {temp if temp is not None else 'unknown'}°C "
        f"(below {RECOVERY_TEMP:.0f}°C) and throttling is no longer active."
    )
    if dash:
        body += f"\nDashboard: {dash}"
    return ntfy_post(cfg, title, body, "default", "white_check_mark,thermometer", email=True)


def handle_alerts(cfg: dict, state: dict, now: int, temp, throttle: dict, clock, sample: dict):
    hot_streak = int(state.get("hot_streak") or 0)
    alarm = bool(state.get("alarm"))
    last_alert_ts = int(state.get("last_alert_ts") or 0)
    result = None

    if is_hot(temp, throttle):
        hot_streak += 1
        if hot_streak >= STREAK_NEEDED:
            due = (not alarm) or (now - last_alert_ts >= COOLDOWN_S)
            if due:
                result = send_alert(cfg, "alert", temp, throttle, clock, sample)
                alarm = True
                last_alert_ts = now
                state["last_alert_ok"] = bool(result.get("ok"))
                state["last_alert_error"] = result.get("error") or result.get("email_error")
    else:
        if alarm and is_recovered(temp, throttle):
            result = send_alert(cfg, "recovery", temp, throttle, clock, sample)
            alarm = False
            hot_streak = 0
            state["last_recovery_ok"] = bool(result.get("ok"))
        elif not is_hot(temp, throttle):
            # Mid-band (e.g. 70–80 without throttle) or fully cool and not in alarm.
            if not alarm:
                hot_streak = 0

    state["hot_streak"] = hot_streak
    state["alarm"] = alarm
    state["last_alert_ts"] = last_alert_ts
    if result is not None:
        state["last_notify"] = {"ts": now, "result": {k: v for k, v in result.items() if k != "response"}}
    return result



def collect_sample(state: dict) -> tuple[dict, dict, str | None, dict, dict, dict]:
    now = int(time.time())
    maybe_seed_from_cloud_stats(state)
    roll_period(state, now)
    cur_boot = boot_id()
    rebooted = bool(state.get("boot_id") and state.get("boot_id") != cur_boot)
    state["boot_id"] = cur_boot or state.get("boot_id")

    hw = hardware.collect(state, DIR)
    temp = (hw.get("temps") or {}).get("package_c")
    clock = (hw.get("clock") or {}).get("avg_mhz")
    raw, throttle = throttle_from(hw)
    load1, load5, load15 = loadavg()
    overall, cores = cpu_times()
    prev_overall = state.get("cpu_total")
    prev_cores = state.get("cpu_cores") or []
    prev_overall_t = tuple(prev_overall) if prev_overall else None
    util = util_pct(prev_overall_t, overall)
    core_utils = []
    for i, cur in enumerate(cores):
        prev = tuple(prev_cores[i]) if i < len(prev_cores) and prev_cores[i] else None
        core_utils.append({"id": i, "util_pct": util_pct(prev, cur)})
    state["cpu_total"] = list(overall)
    state["cpu_cores"] = [list(c) for c in cores]
    update_temp_extrema(state, temp)

    net = account_network(state, now, rebooted)
    power = account_power(state, now, util, rebooted, hw)
    storage = account_storage(state, now)
    sample = {
        "t": now,
        "temp_c": temp,
        "util_pct": util,
        "clock_mhz": clock,
        "load1": load1,
        "load5": load5,
        "load15": load15,
        "throttled": bool(throttle.get("active")),
        "cores": core_utils,
        "watts": power.get("watts"),
        "rx": net.get("physical_rx") or 0,
        "tx": net.get("physical_tx") or 0,
        "ifaces": net.get("deltas") or {},
        "storage_used": (storage.get("pool") or {}).get("used"),
        "storage_free": (storage.get("pool") or {}).get("free"),
        "storage_total": (storage.get("pool") or {}).get("total"),
        "data_used": next((d.get("used") for d in storage.get("drives") or [] if d.get("id") == "data"), None),
        "backup_used": next((d.get("used") for d in storage.get("drives") or [] if d.get("id") == "backup"), None),
        "ssd_used": next((d.get("used") for d in storage.get("drives") or [] if d.get("id") == "ssd"), None),
        "all_used": ((storage.get("all_drives") or {}).get("used")),
        "pkg_w": power.get("package_w"),
        "mem_pct": (hw.get("memory") or {}).get("used_pct"),
        "nvme_c": (hw.get("temps") or {}).get("nvme_c"),
        "gpu_video": (hw.get("gpu") or {}).get("video_busy"),
        "gpu_render": (hw.get("gpu") or {}).get("render_busy"),
        "hw": hw,
    }
    return sample, throttle, raw, net, power, storage


def acquire_lock():
    import fcntl
    DIR.mkdir(parents=True, exist_ok=True)
    lockf = (DIR / ".lock").open("a+")
    try:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(0)
    return lockf


def main():
    lock = acquire_lock()
    cfg = load_env(CONFIG_PATH)
    # Environment overrides (for testing) win over the file.
    for k in ("NTFY_TOPIC", "NTFY_EMAIL", "NTFY_TOKEN", "NTFY_URL", "DASHBOARD_URL"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    state = read_json(STATE_PATH, {})
    args = sys.argv[1:]

    if "--test-alert" in args:
        sample, throttle, raw, net, power, storage = collect_sample(state)
        atomic_write(STATE_PATH, json.dumps(state, indent=2) + "\n")
        result = send_alert(
            cfg, "test", sample.get("temp_c"), throttle, sample.get("clock_mhz"), sample
        )
        print(json.dumps(result, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    now = int(time.time())
    sample, throttle, raw, net, power, storage = collect_sample(state)
    bandwidth = {}
    try:
        bandwidth = bandwidth_lib.collect_for_stats(sample, net, now)
    except Exception as e:
        bandwidth = {"ok": False, "error": type(e).__name__}
    hist = {k: sample[k] for k in ("t", "temp_c", "util_pct", "clock_mhz", "throttled", "watts", "rx", "tx", "ifaces", "storage_used", "storage_free", "storage_total", "data_used", "backup_used", "ssd_used", "all_used", "pkg_w", "mem_pct", "nvme_c", "gpu_video", "gpu_render")}
    if isinstance(bandwidth, dict):
        hist["transcodes"] = int(((bandwidth.get("streams") or {}).get("transcoding")) or 0)
    if isinstance(bandwidth, dict) and bandwidth.get("ok") is not False:
        hist.update(bandwidth_lib.hist_fields(bandwidth))
    append_history(hist)
    handle_alerts(cfg, state, now, sample.get("temp_c"), throttle, sample.get("clock_mhz"), sample)
    # last_sample is used for energy elapsed-time; set after accounting so the
    # next run can see this timestamp. account_power already read the previous value.
    state["last_sample"] = now
    atomic_write(STATE_PATH, json.dumps(state, indent=2) + "\n")
    stats = build_stats(now, sample, throttle, raw, state, net, power, storage, bandwidth)
    out = Path(args[0]) if args and not args[0].startswith("-") else STATS_PATH
    atomic_write(out, json.dumps(stats, separators=(",", ":")) + "\n")
    print(
        f"{time.strftime('%F %T')} temp={sample.get('temp_c')}C "
        f"clock={sample.get('clock_mhz')}MHz util={sample.get('util_pct')}% "
        f"watts={sample.get('watts')} rx={sample.get('rx')} tx={sample.get('tx')} "
        f"storage={sample.get('storage_used')} "
        f"risk={(bandwidth.get('risk') or {}).get('score')} "
        f"throttle={raw} alarm={int(bool(state.get('alarm')))}"
    )


if __name__ == "__main__":
    main()
