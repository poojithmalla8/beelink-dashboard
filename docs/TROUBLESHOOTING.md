# Troubleshooting

| Symptom | Check / fix |
|---|---|
| Stuck on "Loading…" or red "Could not load stats" | Open `analytics/stats.json` directly. If it is missing, check `journalctl -u beelink-dash-collect -n 50`. |
| "Updated … ago" keeps growing on Pages | Check `journalctl -u beelink-dash-publish -n 30`. Likely causes: the deploy key has no write access, `PUBLISH_REMOTE` is unset, or a gitleaks / private-IP check aborted (the log says which). Pages also needs 30–90 s after each push. |
| "RAPL unavailable" or empty iGPU panel | The root helper isn't running. Check `systemctl status beelink-dash-priv.timer` and `sudo journalctl -u beelink-dash-priv`. A `priv.json` older than 3 min is ignored. |
| `intel_gpu_top` errors | Install `intel-gpu-tools`. It needs root, and `/dev/dri/renderD128` must exist. |
| USB drive temps missing | Some bridges block SMART. Try `sudo smartctl -d sat -A /dev/sdX`, or drop the drive from `BEELINK_SMART_DEVICES`. |
| All temps blank | Run `sudo sensors-detect --auto`, then `sudo modprobe coretemp`. |
| Data usage stuck at zero | Wrong interface name. Check `ip -br link`, then set `BEELINK_WIFI_IFACE` or edit `PHYSICAL_IFACES`. |
| Live bandwidth never shows | The endpoint must allow the page's origin (CORS) and answer within 4 s. Otherwise the page falls back to the minute snapshot. |
| Transcodes always 0 | `JELLYFIN_URL` or `JELLYFIN_API_KEY` is missing, or Jellyfin is unreachable from the host. |
| All-drives total looks doubled | A pool member is missing `"in_pool": True` in `STORAGE_DRIVES`. |
| Too many alerts | Raise `BEELINK_ALERT_TEMP` or `BEELINK_NVME_ALERT_TEMP`. Alerts already need two hot checks in a row and have a 30 min cooldown. |
| Port 8090 already in use | Edit `systemd/beelink-dash-web.service`, then re-run `install.sh`. |
