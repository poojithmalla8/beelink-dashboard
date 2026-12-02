# Architecture

```
 root timer (every min, :05)            user timers / services
 priv_helper.py                         bandwidth_sampler.py  (back-to-back runs, 5 s samples)
   RAPL energy_uj -> watts                -> data/bandwidth-minute.json, live-bandwidth.json
   intel_gpu_top 1 s sample             collect.py  (every min, :15)
   smartctl (cached 15 min)               hwmon, /proc, /sys, docker ps, Jellyfin Sessions, priv.json
   -> data/priv.json (0644) -----------> -> data/stats.json + history.jsonl, ntfy temperature alerts
                                        stall_alert.py (every 30 min) -> ntfy
                                                    |
                 +----------------------------------+--------------------------------+
                 v                                                                   v
   beelink-dash-web.service                                     publish.sh (every 10 min)
   python3 -m http.server :8090 (read-only www/,                copy www/ + stats.json -> gitleaks
   stats.json symlinked) - LAN + optional tailscale serve       -> private-IP check -> force-push one
                                                                commit to gh-pages -> GitHub Pages
```

- **Privilege split.** Only `priv_helper.py` runs as root. It needs root for the RAPL counters (`energy_uj` is
  mode 0400), `intel_gpu_top` (perf events) and SMART. It writes a small JSON file of numbers and nothing else.
  Everything else runs as a normal user.
- **Data directory** (`~/beelink-dashboard/data`, mode 700):
  - `config.env`: secrets, mode 600
  - `state.json`
  - `history.jsonl`: 7 days of 1-minute rows
  - `stats.json`: the public file
  - `priv.json`
  - speed-test and alert state
- **Pages** read `../analytics/stats.json` and re-render every minute. The Bandwidth page also polls an optional
  live endpoint (`site/assets/site-config.js`) with a 4 s timeout. If the endpoint fails, the page keeps the
  minute snapshot.
- **Publishing** keeps no history. Each run builds a fresh tree, scans it and force-pushes a single commit.
- **Push auth** uses a repo-scoped SSH deploy key with write access to that one repo. No personal token is stored
  on the server.
