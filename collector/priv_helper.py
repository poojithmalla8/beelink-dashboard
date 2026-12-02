#!/usr/bin/env python3
"""Root-only helper for the Beelink dashboard.

Runs once a minute from a systemd timer as root and writes a small,
world-readable JSON file (data/priv.json) with the readings that need root:

  * Intel RAPL energy counters (/sys/class/powercap/intel-rapl*) turned into
    average watts since the previous run (package, cores, uncore/iGPU, DRAM)
  * one 1-second intel_gpu_top sample (render / video / video-enhance engine
    busy %, GPU frequency, RC6 idle %) -> Quick Sync activity
  * SMART temperatures and power-on hours for NVMe + USB drives (cached,
    refreshed at most every 15 minutes so USB disks are not polled constantly)

Everything else is collected by collect.py as the normal user. This file
contains no secrets and makes no network calls.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

DATA = Path(os.environ["BEELINK_DASH_DIR"])  # set by the systemd unit
OUT = DATA / "priv.json"
STATE = Path(os.environ.get("BEELINK_PRIV_STATE", "/var/lib/beelink-dash/priv-state.json"))
RAPL = Path("/sys/class/powercap")
SMART_EVERY_S = 15 * 60
SMART_DEVICES = os.environ.get("BEELINK_SMART_DEVICES", "/dev/nvme0 /dev/sda /dev/sdb /dev/sdc").split()


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def atomic_write(p: Path, text: str, mode: int = 0o644):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    tmp.replace(p)


def rapl_domains() -> dict:
    out = {}
    for d in sorted(RAPL.glob("intel-rapl:*")):
        try:
            name = (d / "name").read_text().strip()
            energy = int((d / "energy_uj").read_text())
            rng = int((d / "max_energy_range_uj").read_text())
        except Exception:
            continue
        parent = d.name.count(":") == 1
        key = name if parent else f"{name}"
        if key in out:  # e.g. psys vs package collisions
            key = d.name
        out[key] = {"energy_uj": energy, "range_uj": rng, "path": d.name}
    return out


def rapl_watts(state: dict, now: float) -> dict:
    cur = rapl_domains()
    prev = state.get("rapl") or {}
    prev_t = float(state.get("rapl_t") or 0)
    dt = now - prev_t if prev_t else 0
    watts = {}
    if 0 < dt <= 900:
        for k, v in cur.items():
            p = prev.get(k)
            if not p:
                continue
            de = v["energy_uj"] - p["energy_uj"]
            if de < 0:  # counter wrapped
                de += v["range_uj"]
            watts[k] = round(de / 1e6 / dt, 2)
    state["rapl"] = cur
    state["rapl_t"] = now
    return {
        "interval_s": round(dt, 1) if dt else None,
        "package_w": watts.get("package-0"),
        "core_w": watts.get("core"),
        "uncore_w": watts.get("uncore"),
        "dram_w": watts.get("dram"),
        "domains_w": watts,
        "available": bool(cur),
    }


def gpu_sample() -> dict:
    try:
        p = subprocess.run(
            ["intel_gpu_top", "-J", "-s", "1000", "-o", "-"],
            capture_output=True, text=True, timeout=2.6,
        )
        text = p.stdout
    except subprocess.TimeoutExpired as e:
        text = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}
    # intel_gpu_top streams a JSON array; take the last complete object.
    objs, depth, start = [], 0, None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    objs.append(json.loads(text[start:i + 1]))
                except Exception:
                    pass
                start = None
    if not objs:
        return {"ok": False, "error": "no sample"}
    s = objs[-1]
    eng = s.get("engines") or {}

    def busy(name):
        for k, v in eng.items():
            if k.lower().startswith(name):
                return round(float(v.get("busy") or 0), 1)
        return None

    return {
        "ok": True,
        "render_busy": busy("render"),
        "video_busy": _video(eng),
        "video_enhance_busy": busy("videoenhance"),
        "blitter_busy": busy("blitter"),
        "freq_mhz": round(float((s.get("frequency") or {}).get("actual") or 0), 0),
        "rc6_pct": round(float((s.get("rc6") or {}).get("value") or 0), 1),
        "gpu_w": (s.get("power") or {}).get("GPU"),
        "clients": len(s.get("clients") or {}),
    }


def _video(eng: dict):
    for k, v in eng.items():
        kl = k.lower()
        if kl.startswith("video") and "enhance" not in kl:
            return round(float(v.get("busy") or 0), 1)
    return None


def smart(state: dict, now: float) -> list:
    cached = state.get("smart") or []
    if cached and now - float(state.get("smart_t") or 0) < SMART_EVERY_S:
        return cached
    rows = []
    for dev in SMART_DEVICES:
        if not Path(dev).exists():
            continue
        try:
            p = subprocess.run(["smartctl", "-A", "-i", "-H", "-j", dev],
                               capture_output=True, text=True, timeout=20)
            d = json.loads(p.stdout or "{}")
        except Exception:
            continue
        rows.append({
            "device": Path(dev).name,
            "model": (d.get("model_name") or d.get("model_family") or "")[:40],
            "protocol": (d.get("device") or {}).get("protocol"),
            "temp_c": (d.get("temperature") or {}).get("current"),
            "power_on_hours": (d.get("power_on_time") or {}).get("hours"),
            "healthy": (d.get("smart_status") or {}).get("passed"),
        })
    state["smart"] = rows
    state["smart_t"] = now
    return rows


def main():
    now = time.time()
    state = read_json(STATE, {})
    out = {
        "t": int(now),
        "rapl": rapl_watts(state, now),
        "gpu": gpu_sample(),
        "smart": smart(state, now),
        "smart_t": int(state.get("smart_t") or 0),
    }
    atomic_write(STATE, json.dumps(state), 0o600)
    atomic_write(OUT, json.dumps(out, separators=(",", ":")) + "\n", 0o644)


if __name__ == "__main__":
    main()
