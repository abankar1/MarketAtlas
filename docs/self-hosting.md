---
type: Guide
title: Self-hosting Market Atlas on a Linux server
description: Run the dashboard on your own server behind Caddy at marketatlas.fyi, with CPU and memory caps, per-visitor Deep research limits, request bans and deploys from the release branch.
resource: ../deploy
tags: [market-atlas, deployment, self-hosting, caddy, systemd, fail2ban, deep-research]
timestamp: 2026-12-12T13:50:00Z
status: current
audience: developers
---

# Self-hosting Market Atlas on a Linux server

The dashboard runs on a small Linux server at marketatlas.fyi. It used to
run on Streamlit Community Cloud; on its own server:

- the app never sleeps;
- it has its own domain;
- the Deep research limits can count each visitor by IP address, not by
  browser session, which a page reload resets.

The database is on Neon and the data updates run on GitHub Actions
([deployment.md](deployment.md)); only the web app runs here.

```
visitor ──https──▶ Caddy :443 ──▶ Streamlit 127.0.0.1:8501 ──▶ Neon Postgres
                   (TLS, X-Real-IP)   marketatlas.service         Anthropic, Marketaux
```

Streamlit listens on 127.0.0.1 only, so every request comes through Caddy.
Caddy puts the visitor's address in the `X-Real-IP` header, replacing
anything the visitor sent, and the app reads it because `CLIENT_IP_HEADER`
names it. The usage log records it once per visit, and the Deep research
limits count visitors by it.

## Layout on the server

| Path | Owner, mode | What |
|---|---|---|
| `/opt/marketatlas/` | root:marketatlas 750 | Everything the app runs from |
| `/opt/marketatlas/repo/` | root | Checkout of the `release` branch |
| `/opt/marketatlas/venv/` | root | Python 3.12 virtualenv |
| `/opt/marketatlas/data/` | marketatlas 700 | The app's home folder and the only place it can write (research CLI state) |
| `/opt/marketatlas/deploy.sh` | root 700 | Deploys `release` ([deploy/deploy.sh](../deploy/deploy.sh)) |
| `/etc/marketatlas/marketatlas.env` | root 600 | Settings and secrets, read by systemd |
| `/etc/marketatlas/deploy_key` | root 600 | Read-only GitHub deploy key, so a private repo still clones |
| `/etc/marketatlas/known_hosts` | root 644 | GitHub's SSH host keys, from `gh api meta` |
| `/etc/caddy/sites/marketatlas.caddy` | root | The site; `/etc/caddy/Caddyfile` imports `sites/*.caddy` |
| `/var/log/caddy/marketatlas.access.log` | caddy | Access log, watched by the two bans |

The app runs as the `marketatlas` system user, which has no password and
no login shell.

## Files in `deploy/`

| File | Installs as |
|---|---|
| [systemd/marketatlas.service](../deploy/systemd/marketatlas.service) | `/etc/systemd/system/marketatlas.service` |
| [systemd/marketatlas-deploy.service](../deploy/systemd/marketatlas-deploy.service) | `/etc/systemd/system/marketatlas-deploy.service` |
| [systemd/marketatlas-deploy.timer](../deploy/systemd/marketatlas-deploy.timer) | `/etc/systemd/system/marketatlas-deploy.timer` |
| [deploy.sh](../deploy/deploy.sh) | `/opt/marketatlas/deploy.sh` |
| [marketatlas.env.example](../deploy/marketatlas.env.example) | `/etc/marketatlas/marketatlas.env`, with real values |
| [caddy/marketatlas.caddy](../deploy/caddy/marketatlas.caddy) | `/etc/caddy/sites/marketatlas.caddy` |
| [fail2ban/jail.d/marketatlas-flood.local](../deploy/fail2ban/jail.d/marketatlas-flood.local) | `/etc/fail2ban/jail.d/` |
| [fail2ban/filter.d/marketatlas-pages.conf](../deploy/fail2ban/filter.d/marketatlas-pages.conf) | `/etc/fail2ban/filter.d/` |
| [fail2ban/filter.d/marketatlas-flood.conf](../deploy/fail2ban/filter.d/marketatlas-flood.conf) | `/etc/fail2ban/filter.d/` |

## Limits

| What | Limit | Where |
|---|---|---|
| CPU | 60% of one core, lower priority than other services | `CPUQuota`, `CPUWeight` in the service |
| Memory | Reclaimed past 1.5 GB, hard ceiling 2 GB | `MemoryHigh`, `MemoryMax` |
| Live Deep research, per visitor | 3 a day | `RESEARCH_VISITOR_LIMIT` |
| Live Deep research, whole server | 10 a day | `RESEARCH_DAILY_LIMIT` |
| Live Deep research at once | 2 | `RESEARCH_MAX_CONCURRENT` |
| Spend per research question | $1.50 | `RESEARCH_BUDGET_USD` |
| Everyday Ask AI questions | 20 an hour per session, 300 a day per server | constants in `src/dashboard/ask.py` |
| Page and API requests (all but static files and health checks) | More than 30 in a minute bans the address for 6 hours | fail2ban `marketatlas-pages` |
| All requests | More than 300 in a minute bans the address for 6 hours | fail2ban `marketatlas-flood` |

The research counts are kept in memory ([research_limits.py](../src/dashboard/research_limits.py)).
They reset at midnight Pacific time and when the app restarts, and are never
saved. An IPv6 address counts by its /64 block. Replays of recorded runs are
free and skip these limits.

## One-time setup

The commands assume Oracle Linux or another RHEL-like system with `caddy`,
`fail2ban` and `firewalld` already installed. Run them as an admin user
with sudo.

1. **Python, user and folders.**

   ```bash
   sudo dnf install -y python3.12 python3.12-pip git
   sudo useradd --system --no-create-home --home-dir /opt/marketatlas/data \
     --shell /usr/sbin/nologin marketatlas
   sudo install -d -o root -g marketatlas -m 0750 /opt/marketatlas
   sudo install -d -o marketatlas -g marketatlas -m 0700 /opt/marketatlas/data
   sudo install -d -m 0700 /etc/marketatlas
   ```

2. **Deploy key**, so the server can read the repo even while it's private.
   Make the key on the server, then add its public half to the repo from
   your own machine. It is read-only unless you pass `--allow-write`.

   ```bash
   sudo ssh-keygen -q -t ed25519 -N "" -C "marketatlas read-only deploy key" -f /etc/marketatlas/deploy_key
   sudo cat /etc/marketatlas/deploy_key.pub
   ```

   ```bash
   gh repo deploy-key add deploy_key.pub -R abankar1/MarketAtlas --title "Server (read-only)"
   gh api meta --jq '.ssh_keys[]' | sed 's/^/github.com /' > github_known_hosts
   ```

   Copy `github_known_hosts` to `/etc/marketatlas/known_hosts` on the
   server. Pinning GitHub's published keys means the first clone can't be
   pointed at an impostor.

3. **Code and packages.**

   ```bash
   SSHCMD="ssh -i /etc/marketatlas/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=/etc/marketatlas/known_hosts -o StrictHostKeyChecking=yes"
   sudo git -c core.sshCommand="$SSHCMD" clone --branch release --single-branch \
     git@github.com:abankar1/MarketAtlas.git /opt/marketatlas/repo
   sudo git -C /opt/marketatlas/repo config core.sshCommand "$SSHCMD"
   sudo python3.12 -m venv /opt/marketatlas/venv
   sudo /opt/marketatlas/venv/bin/pip install -r /opt/marketatlas/repo/requirements.txt
   ```

   The packages take about 1.1 GB, mostly the Claude Agent SDK's bundled
   CLI, pyarrow and pandas. All of them have Arm (aarch64) builds.

4. **Settings.** Copy [marketatlas.env.example](../deploy/marketatlas.env.example)
   to `/etc/marketatlas/marketatlas.env` (root, mode 600) and fill in the
   values. The example turns Deep research on (`RESEARCH_AGENTS='true'`)
   with its limits; set it to `'false'` until you're ready to pay for live
   research.

5. **Service, deploy script and timer.** Run this step and the next two
   from `/opt/marketatlas/repo`.

   ```bash
   cd /opt/marketatlas/repo
   sudo install -m 0644 deploy/systemd/marketatlas*.service deploy/systemd/marketatlas-deploy.timer /etc/systemd/system/
   sudo install -m 0700 deploy/deploy.sh /opt/marketatlas/deploy.sh
   sudo systemctl daemon-reload
   sudo systemctl enable --now marketatlas marketatlas-deploy.timer
   curl -s http://127.0.0.1:8501/_stcore/health     # ok
   ```

6. **Caddy.** Make `/etc/caddy/Caddyfile` a single line,
   `import sites/*.caddy`, with one file per site in `/etc/caddy/sites/`.
   Create the log file first, so the bans can start:

   ```bash
   sudo install -d /etc/caddy/sites
   sudo install -m 0644 deploy/caddy/marketatlas.caddy /etc/caddy/sites/
   sudo install -o caddy -g caddy -m 0600 /dev/null /var/log/caddy/marketatlas.access.log
   sudo restorecon -R /etc/caddy /var/log/caddy        # SELinux labels
   sudo caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile
   sudo systemctl reload caddy
   ```

   Caddy gets the Let's Encrypt certificate by itself once DNS points at
   the server and 443 is open (steps 8 and 9). Let's Encrypt checks from
   several places at once, so a rate limit on port 80 can fail its port-80
   check; Caddy then gets the certificate over 443.

7. **Request bans.** Two jails watch the access log:
   - `marketatlas-pages` counts page and API requests. It leaves out
     Streamlit's static files and its health checks
     (`/_stcore/health`, `/_stcore/host-config`). Every open tab repeats
     those health checks, about 15 a minute, while the app restarts, so
     counting them would ban people for having two tabs open during a
     deploy. A page load makes a few of the rest, and clicks in the app go
     over its WebSocket.
   - `marketatlas-flood` counts every request. A cold first page load is
     about 200, cached after that.

   ```bash
   sudo install -m 0644 deploy/fail2ban/filter.d/marketatlas-*.conf /etc/fail2ban/filter.d/
   sudo install -m 0644 deploy/fail2ban/jail.d/marketatlas-flood.local /etc/fail2ban/jail.d/
   sudo fail2ban-client reload
   ```

   Keep MarketAtlas out of any stricter jail that watches another site's
   log, since its first page load alone is about 200 requests.

8. **Firewall.** Open 80 and 443 to everyone, both in the cloud provider's
   security list and on the server:

   ```bash
   sudo firewall-cmd --permanent --add-service=http --add-service=https
   sudo firewall-cmd --reload
   ```

   Another site on the same server that should only take certain callers
   needs that rule in its own Caddy site (a `remote_ip` matcher), since 443
   is now open.

9. **DNS.** Add `A` records for `marketatlas.fyi` and `www` pointing at the
   server. At Cloudflare, keep both records **DNS only** (grey cloud). If
   they're proxied, Caddy sees Cloudflare's addresses instead of visitors',
   and everyone shares one Deep research allowance.

## Deploys

The timer runs `deploy.sh --if-changed` every 5 minutes, so pushing to
`release` deploys within about 5 minutes. The script:

1. fetches `release`;
2. installs the requirements;
3. precompiles the code, since the app can't write `.pyc` files;
4. restarts the app and waits for its health check.

If the new version doesn't come up, it goes back to the commit that was
running and exits with an error.

```bash
sudo /opt/marketatlas/deploy.sh                      # deploy now
sudo journalctl -u marketatlas-deploy -n 20 --no-pager # what the timer did
```

Changes to the files under `deploy/` aren't installed by the deploy. Copy
them by hand as in the setup steps.

## Everyday commands

```bash
systemctl status marketatlas
sudo journalctl -u marketatlas -f -o cat              # app log
systemctl show marketatlas -p MemoryCurrent -p CPUUsageNSec
sudo systemctl restart marketatlas
sudo fail2ban-client status marketatlas-pages        # and marketatlas-flood
sudo tail -f /var/log/caddy/marketatlas.access.log
```

After editing `/etc/marketatlas/marketatlas.env`, restart the app.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Browser shows a certificate error | DNS doesn't point here yet, or 443 isn't open to everyone in the security list and firewall. Check `sudo journalctl -u caddy -n 50` |
| Page loads, then "Connection error" | WebSocket blocked between Caddy and the app. Check that the app is running and that nothing besides Caddy fronts it |
| Every visitor shares one research allowance | DNS is proxied (orange cloud), or `CLIENT_IP_HEADER` isn't set |
| A visitor is cut off for 6 hours | One of the request bans. Unban with `sudo fail2ban-client set marketatlas-pages unbanip <address>` (or `marketatlas-flood`) |
| App restarts under load | It hit `MemoryMax`. See `journalctl -u marketatlas` for an out-of-memory kill |
| Deploy fails on `git fetch` | Deploy key removed from the repo, or GitHub's host keys changed (update `known_hosts` from `gh api meta`) |

## Related

- [deployment.md](deployment.md): Neon, GitHub Actions and day-2 operations
- [development.md](development.md): configuration keys and running locally
- [research-mode.md](research-mode.md): how Deep research works and what it costs
- [AGENTS.md](../AGENTS.md): module, schema and constraint reference
