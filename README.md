# Beelink dashboard

A small, read-only home-server dashboard for an Intel mini PC (built on a Beelink SEi, i5-8279U), cloned from the
Raspberry Pi dashboard and rebuilt around x86 sensors. Python collectors run from systemd timers and write a single
`stats.json`. Static pages (Chart.js) render it, served locally and optionally on GitHub Pages.

**Live site:** https://poojithmalla8.github.io/beelink-dashboard/

| Page | Shows |
|---|---|
| Analytics | Overview: CPU temp, data today, bandwidth risk, watts, kWh, storage pool, all-drives total, Quick Sync, RAM |
| Temperature | CPU package + per-core temps, NVMe / chipset / board / Wi-Fi sensors, USB-drive SMART temps, clock, thermal-throttle counters, 24 h / 7 d history |
| Data usage | Bytes per interface (Wi-Fi, Ethernet, Tailscale) today / month, Funnel/DERP traffic, 30-day totals |
| Bandwidth | Live throughput, Wi-Fi link quality, latency, Jellyfin streams and a 0–100 buffering-risk score |
| Electricity | Measured CPU package watts (Intel RAPL) + estimated rest-of-box, kWh and cost calculator |
| Storage | All-drives grand total, the mergerfs pool (DATA + BACKUP + T5 SSD + NVMe image; where media/Nextcloud/torrents save), each drive, hourly folder breakdown |
| System | iGPU engines (Quick Sync video busy %), Jellyfin transcodes, RAM / swap, Docker container health |

The site never publishes passwords, keys, IP addresses, the Wi-Fi SSID, Jellyfin usernames or media titles.

## Quick start

```bash
sudo apt install python3 lm-sensors smartmontools nvme-cli intel-gpu-tools iw rsync git
git clone https://github.com/poojithmalla8/beelink-dashboard.git && cd beelink-dashboard
bash scripts/install.sh                      # collectors + local web server on :8090
nano ~/beelink-dashboard/data/config.env     # NTFY_TOPIC for alerts (optional)
```

Then open `http://<server-ip>:8090/`. To publish to GitHub Pages as well, see [docs/SETUP.md](docs/SETUP.md) step 5.

## Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the pieces fit together
- [docs/METRICS.md](docs/METRICS.md): where every number comes from, and the thresholds
- [docs/SETUP.md](docs/SETUP.md): build your own from scratch (systemd or cron, config, Tailscale, Pages)
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): common problems

## Layout

```
collector/  collect.py (every minute) · hardware.py · priv_helper.py (root) · bandwidth_lib.py
            bandwidth_sampler.py · stall_alert.py
site/       static pages + assets (assets/site-config.js = per-install settings)
systemd/    unit/timer templates (@USER@ / @APP@ filled in by install.sh)
scripts/    install.sh · publish.sh (gitleaks-scanned GitHub Pages publish)
config.env.example
```

License: MIT.
