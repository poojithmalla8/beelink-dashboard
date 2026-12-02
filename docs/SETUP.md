# Build your own

Tested on Ubuntu 26.04 on a Beelink SEi (i5-8279U, UHD 655). Any Intel box with coretemp and RAPL works. On AMD,
the iGPU panel stays empty and temps come from `k10temp`.

## 1. Packages

```bash
sudo apt install python3 lm-sensors smartmontools nvme-cli intel-gpu-tools iw rsync git
sudo sensors-detect --auto
```

Optional extras:
- Docker, for the container panel
- Jellyfin, for streams and transcodes
- qBittorrent, for stall alerts
- Tailscale, for remote access
- gitleaks, for publishing

## 2. Install

```bash
git clone https://github.com/poojithmalla8/beelink-dashboard.git && cd beelink-dashboard
bash scripts/install.sh
```

`install.sh` does the following:
- Copies `collector/`, `scripts/` and `site/` to `~/beelink-dashboard/{collector,scripts,www}`.
- Creates `data/config.env` (mode 600) from the example.
- Fills in the systemd templates with your user and path.
- Enables these units:

| Unit | Runs as | When |
|---|---|---|
| `beelink-dash-priv.timer` | root | every minute (:05) |
| `beelink-dash-collect.timer` | you | every minute (:15) |
| `beelink-dash-bandwidth.timer` | you | continuously (one ~55 s run after another) |
| `beelink-dash-stall.timer` | you | :00 and :30 |
| `beelink-dash-web.service` | you | always; port 8090, read-only static files |
| `beelink-dash-publish.timer` | you | every 10 min (only with `install.sh --publish`) |

Prefer cron? Use this user crontab, plus a root crontab line that runs `priv_helper.py` with
`BEELINK_DASH_DIR` set:

```
* * * * * BEELINK_DASH_DIR=$HOME/beelink-dashboard/data python3 $HOME/beelink-dashboard/collector/collect.py
* * * * * BEELINK_DASH_DIR=$HOME/beelink-dashboard/data python3 $HOME/beelink-dashboard/collector/bandwidth_sampler.py
*/10 * * * * bash $HOME/beelink-dashboard/scripts/publish.sh
```

## 3. Configure

`~/beelink-dashboard/data/config.env` (see `config.env.example`):

| Key | Meaning |
|---|---|
| `NTFY_TOPIC` | ntfy.sh topic for phone alerts. Use a long random name, because anyone who knows it can read it. |
| `NTFY_URL`, `NTFY_TOKEN`, `NTFY_EMAIL` | self-hosted ntfy, access token, e-mail copy |
| `DASHBOARD_URL` | link included in alerts |
| `PUBLISH_REMOTE`, `PUBLISH_BRANCH` | GitHub Pages publishing (step 5) |

Environment overrides (set them in the units):

| Variable | Default / purpose |
|---|---|
| `BEELINK_WIFI_IFACE` | `wlp3s0` |
| `BEELINK_SMART_DEVICES` | `/dev/nvme0 /dev/sda /dev/sdb /dev/sdc` |
| `BEELINK_FUNNEL_HOST`, `BEELINK_ADD_PAGE` | hostname and add-download page used in notes and alerts |
| alert thresholds | see [METRICS.md](METRICS.md) |

Storage mounts are constants at the top of `collector/collect.py`:
- `STORAGE_POOL`
- `STORAGE_DRIVES`: set `in_pool` for drives that are pool members
- `STORAGE_FOLDERS`

Jellyfin and qBittorrent credentials are read from `~/media-stack/requests.env`:
- `JELLYFIN_URL`, `JELLYFIN_API_KEY`
- `QBIT_URL`, `QBIT_USER`, `QBIT_PASS`

If that file is missing, those panels just show zero.

Test alert: `BEELINK_DASH_DIR=~/beelink-dashboard/data python3 ~/beelink-dashboard/collector/collect.py --test-alert`

## 4. Remote access (free)

- **LAN:** `http://<server-ip>:8090/`
- **Tailscale (tailnet only, HTTPS):**
  1. Run `sudo tailscale serve --bg --https=8091 http://127.0.0.1:8090`.
  2. Open `https://<machine>.<tailnet>.ts.net:8091/`.

  Use a port other than 8090, because the web server already binds 0.0.0.0:8090.

## 5. Publish to GitHub Pages (free for public repos)

Only the static pages and `stats.json` are published.

1. On the server, create a repo-scoped deploy key and an SSH alias:
   ```bash
   ssh-keygen -t ed25519 -N '' -f ~/.ssh/beelink-dashboard_deploy -C beelink-dashboard-deploy
   printf 'Host github-beelink-dash\n  HostName github.com\n  User git\n  IdentityFile ~/.ssh/beelink-dashboard_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config
   ```
2. Add the `.pub` key under the repo's Settings → Deploy keys and tick **Allow write access**. Or run
   `gh repo deploy-key add ~/.ssh/beelink-dashboard_deploy.pub -R <you>/beelink-dashboard --allow-write`.
3. In `config.env`, set `PUBLISH_REMOTE=git@github-beelink-dash:<you>/beelink-dashboard.git`.
4. Run `bash ~/beelink-dashboard/scripts/publish.sh` once.
5. Enable Pages: Settings → Pages → Deploy from branch → `gh-pages` / root.
6. Run `bash scripts/install.sh --publish` to turn on the 10-minute timer.
7. If you use the live bandwidth endpoint, allow `https://<you>.github.io` in its CORS list, and list it in
   `site/assets/site-config.js`.

Before every push, `publish.sh` runs `gitleaks dir` and a private-IP check on the exact files it is about to
publish. If either one finds anything, the publish is aborted. Get gitleaks (a single binary) from
https://github.com/gitleaks/gitleaks/releases.
