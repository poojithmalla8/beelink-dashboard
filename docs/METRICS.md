# Metrics and sources

| Metric | Source | Notes |
|---|---|---|
| CPU package temp | hwmon coretemp "Package id 0" (same as `sensors`) | |
| Per-core temps | coretemp "Core N" | |
| NVMe temp | hwmon `nvme` Composite; SMART for model / hours | |
| Chipset, board, Wi-Fi temps | hwmon `pch_*`, `acpitz`, `iwlwifi_*` | |
| USB drive temps + health | `smartctl -A -i -H -j` (root helper, cached 15 min) | USB bridge must support SAT |
| CPU clock | `cpufreq/scaling_cur_freq`, averaged over all threads | |
| Thermal throttling | `cpu*/thermal_throttle/{package,core}_throttle_count` | "Active" = counters rose in the last minute |
| CPU utilization, load | `/proc/stat`, `/proc/loadavg` | |
| RAM / swap | `/proc/meminfo` (MemTotal − MemAvailable) | |
| iGPU / Quick Sync | `intel_gpu_top -J`, 1 s each minute (root): Render/3D, Video, VideoEnhance, Blitter %, freq, RC6, GPU W | Video > 0 = hardware encode/decode |
| Jellyfin playback / transcodes | Jellyfin `/Sessions` API; the key is read from a local env file and never published | public JSON keeps only client/app, method, resolution, bitrate |
| Docker | `docker ps -a --format '{{json .}}'` | name, image, state, health |
| Network | `/sys/class/net/<iface>/statistics` | physical = Wi-Fi + Ethernet; tailscale0 shown separately |
| Bandwidth / risk | 5 s counter samples, `iw dev <wifi> link`, ping, optional 6-hourly speed test | Wi-Fi quality, latency/jitter, upload headroom vs stream bitrate, CPU |
| Storage | `statvfs` on `/`, the pool, each member and `/mnt/ssd`; hourly `du` per folder | `du` without `-x` on mergerfs |
| All drives total | pool (counted once) + every drive that is not a pool member; `/` minus the pool image file (`BEELINK_POOL_IMAGES`) | pool members and the NVMe image are not counted twice |
| CPU package watts | RAPL `intel-rapl:0/energy_uj` deltas, plus core / uncore / DRAM | **measured** |
| Wall watts / kWh | (RAPL package + 3 W platform + 2.5 W per USB HDD + 0.5 W per USB SSD) ÷ 0.87 | **estimate**; without RAPL: 4 W + 22 W × CPU% |

## Thresholds (i5-8279U, TjMax 100 °C)

- Colours: green below 70 °C, amber 70–85 °C, red above 85 °C.
- An ntfy alert fires when any of these holds for two checks in a row:
  - CPU package at 90 °C or higher
  - the throttle counters increased
  - NVMe at 70 °C or higher
- A recovery notice is sent once the CPU drops below 80 °C. Alerts have a 30-minute cooldown.
- Override the thresholds with `BEELINK_ALERT_TEMP`, `BEELINK_RECOVERY_TEMP` and `BEELINK_NVME_ALERT_TEMP`.
- Stall alert: qBittorrent downloads with no progress, checked every 30 minutes.
