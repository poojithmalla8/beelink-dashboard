"""Beelink (x86) hardware readings for collect.py. Runs as the normal user.

Sources
  coretemp hwmon        CPU package + per-core temperatures   (/sys/class/hwmon)
  nvme / pch / acpitz   NVMe composite, chipset, board temps  (/sys/class/hwmon)
  thermal_throttle      package/core throttle event counters (/sys/devices/system/cpu)
  cpufreq               current clock per core
  /proc/meminfo         RAM and swap
  docker ps             container status (user is in the docker group)
  data/priv.json        RAPL watts, intel_gpu_top sample, SMART temps (root helper)
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

HWMON = Path("/sys/class/hwmon")
PRIV_MAX_AGE_S = 180


def _read(p: Path):
    try:
        return p.read_text().strip()
    except Exception:
        return None


def hwmon_temps() -> dict:
    """Return {chip: [{label, temp_c, high, crit}]} from hwmon."""
    out = {}
    for h in sorted(HWMON.glob("hwmon*")):
        name = _read(h / "name") or h.name
        rows = []
        for inp in sorted(h.glob("temp*_input")):
            base = inp.name[:-len("_input")]
            raw = _read(inp)
            if raw is None:
                continue
            try:
                val = int(raw) / 1000.0
            except ValueError:
                continue
            def opt(sfx):
                r = _read(h / f"{base}_{sfx}")
                try:
                    return round(int(r) / 1000.0, 1) if r is not None else None
                except ValueError:
                    return None
            rows.append({
                "label": _read(h / f"{base}_label") or base,
                "temp_c": round(val, 1),
                "high": opt("max"),
                "crit": opt("crit"),
            })
        if rows:
            out.setdefault(name, []).extend(rows)
    return out


def cpu_package_temp(temps: dict | None = None) -> float | None:
    temps = temps if temps is not None else hwmon_temps()
    for row in temps.get("coretemp", []):
        if row["label"].lower().startswith("package"):
            return row["temp_c"]
    try:
        for z in Path("/sys/class/thermal").glob("thermal_zone*"):
            if _read(z / "type") == "x86_pkg_temp":
                return round(int(_read(z / "temp")) / 1000.0, 1)
    except Exception:
        pass
    return None


def cpu_clock_mhz() -> float | None:
    vals = []
    for f in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
        r = _read(f)
        if r and r.isdigit():
            vals.append(int(r) / 1000.0)
    if not vals:
        return None
    return round(sum(vals) / len(vals), 0)


def cpu_max_mhz() -> float | None:
    r = _read(Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq"))
    return round(int(r) / 1000.0, 0) if r and r.isdigit() else None


def throttle_counters() -> dict:
    pkg = core = 0
    seen = False
    for d in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/thermal_throttle"):
        seen = True
        try:
            core += int(_read(d / "core_throttle_count") or 0)
            pkg = max(pkg, int(_read(d / "package_throttle_count") or 0))
        except ValueError:
            pass
    return {"available": seen, "package": pkg, "core": core}


def meminfo() -> dict:
    vals = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, rest = line.partition(":")
            vals[k] = int(rest.strip().split()[0]) * 1024
    except Exception:
        return {}
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", 0)
    used = max(0, total - avail)
    return {
        "total": total,
        "available": avail,
        "used": used,
        "used_pct": round(100.0 * used / total, 1) if total else None,
        "cached": vals.get("Cached", 0) + vals.get("Buffers", 0),
        "swap_total": vals.get("SwapTotal", 0),
        "swap_used": max(0, vals.get("SwapTotal", 0) - vals.get("SwapFree", 0)),
    }


def docker_status() -> list[dict]:
    try:
        p = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{json .}}"],
            capture_output=True, text=True, timeout=8,
        )
    except Exception:
        return []
    rows = []
    for line in (p.stdout or "").splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        status = d.get("Status") or ""
        rows.append({
            "name": d.get("Names"),
            "image": (d.get("Image") or "").split("@")[0][:60],
            "state": d.get("State"),
            "status": status[:60],
            "healthy": (None if "health" not in status else ("(healthy)" in status)),
        })
    rows.sort(key=lambda r: r["name"] or "")
    return rows


def priv(data_dir: Path) -> dict:
    p = data_dir / "priv.json"
    try:
        d = json.loads(p.read_text())
    except Exception:
        return {"fresh": False}
    d["fresh"] = (time.time() - int(d.get("t") or 0)) <= PRIV_MAX_AGE_S
    return d


def collect(state: dict, data_dir: Path) -> dict:
    temps = hwmon_temps()
    cores = [r for r in temps.get("coretemp", []) if r["label"].lower().startswith("core")]
    nvme = next((r["temp_c"] for r in temps.get("nvme", []) if r["label"].lower().startswith("composite")), None)
    pch = next((r["temp_c"] for r in temps.get("pch_cannonlake", [])), None)
    board = next((r["temp_c"] for r in temps.get("acpitz", [])), None)
    wifi = next((r["temp_c"] for k, v in temps.items() if k.startswith("iwlwifi") for r in v), None)

    thr = throttle_counters()
    prev = state.get("throttle_counters") or {}
    new_pkg = max(0, thr["package"] - int(prev.get("package") or 0)) if prev else 0
    new_core = max(0, thr["core"] - int(prev.get("core") or 0)) if prev else 0
    state["throttle_counters"] = thr

    pv = priv(data_dir)
    gpu = pv.get("gpu") if pv.get("fresh") else None
    rapl = pv.get("rapl") if pv.get("fresh") else None
    return {
        "temps": {
            "package_c": cpu_package_temp(temps),
            "cores": [{"label": r["label"], "temp_c": r["temp_c"]} for r in cores],
            "nvme_c": nvme,
            "pch_c": pch,
            "board_c": board,
            "wifi_c": wifi,
            "crit_c": next((r.get("crit") for r in temps.get("coretemp", []) if r.get("crit")), None),
        },
        "throttle": {
            **thr,
            "new_package_events": new_pkg,
            "new_core_events": new_core,
            "active": bool(new_pkg or new_core),
            "occurred": bool(thr["package"] or thr["core"]),
        },
        "clock": {"avg_mhz": cpu_clock_mhz(), "max_mhz": cpu_max_mhz()},
        "memory": meminfo(),
        "docker": docker_status(),
        "gpu": gpu,
        "rapl": rapl,
        "drives": pv.get("smart") or [],
        "priv_fresh": bool(pv.get("fresh")),
    }
