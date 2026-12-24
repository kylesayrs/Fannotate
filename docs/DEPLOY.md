# Putting Fannotate on the internet

The web server (8000) is what visitors reach, through a reverse proxy or tunnel on the same machine. Both servers listen on 127.0.0.1 only. Never forward port 8001.

## 1. Settings

In `.env`:

```
FANNOTATE_PUBLIC_URL=https://competitivedrawing.com/fannotate
FANNOTATE_CLIENT_IP_HEADER=cf-connecting-ip
```

* The path is where the app is mounted. The proxy must pass it on unchanged, not strip it.
* It must be `https://`: the web server refuses to start with a public `http://` address, since passwords would be readable on the way.
* The second line is right behind Cloudflare only. Behind another proxy, name a header that it always overwrites with the visitor's address.
* With these set, use the public address, also on the machine itself: logging in at `http://127.0.0.1:8000` won't work.

## 2. Users

```bash
uv run python scripts/users.py add NAME
uv run python scripts/users.py claim NAME    # give NAME the annotations made before there were users
uv run python scripts/users.py --help        # password, rename, budget, disable, delete, list…
```

Run it on the machine that hosts the servers. Changes apply at once; only `claim` needs a job server restart.

## 3. Cloudflare Tunnel

In the Cloudflare dashboard, open the tunnel that serves competitivedrawing.com and add a published application (public hostname):

* Domain `competitivedrawing.com`, path `^/fannotate(/.*)?$`, service `http://127.0.0.1:8000`.
* If the domain already has an entry with no path, that one matches everything, so this one must come before it.

Then turn on **SSL/TLS → Edge Certificates → Always Use HTTPS**, so `http://competitivedrawing.com/fannotate` redirects to https.

Cloudflare rejects uploads over 100 MB on its Free and Pro plans, which is why `FANNOTATE_MAX_UPLOAD_MB` is 95.

Other pages on competitivedrawing.com share this app's origin, so a script-injection bug in one of them could act as a logged-in Fannotate user. A subdomain (`https://fannotate.competitivedrawing.com`, with no path) avoids that; only the settings above change.

## 4. Limits

### In the app

Set in `.env`; days and months are UTC. `scripts/users.py list` shows spending.

| Setting | Default | |
|---|---|---|
| `FANNOTATE_JOB_USD` | 6 | one job; estimated before generating, and enforced while it runs |
| `FANNOTATE_USER_MONTHLY_USD` | 20 | one user; `users.py budget NAME USD` overrides it |
| `FANNOTATE_TOTAL_DAILY_USD` / `_MONTHLY_USD` | 15 / 60 | everyone together |
| `FANNOTATE_USER_DAILY_JOBS` / `_ACTIVE_JOBS` | 20 / 2 | |
| `FANNOTATE_USER_DAILY_GENERATIONS` / `FANNOTATE_TOTAL_DAILY_GENERATIONS` | 3 / 6 | Generate tab |
| `FANNOTATE_MAX_AUDIO_MINUTES`, `_MAX_TEXT_CHARS`, `_MAX_LINES`, `_MAX_UPLOAD_MB` | 40, 50000, 1000, 95 | one source |

For scale: 22 minutes of audio, translated and annotated, cost about $3.50 for Claude and $0.35 for Speech-to-Text.

Costs are worked out from the prices in `fannotate/jobserver/budget.py` (Claude) and `FANNOTATE_STT_USD_PER_MINUTE`. Update them when prices change. Parallel calls can pass a limit by a few calls' worth, and a bug or a leaked credential would bypass the app altogether, so also set the limits below.

### Claude Console

1. [Create a workspace](https://platform.claude.com/settings/workspaces) for Fannotate, so its limit doesn't affect your other use.
2. On [Spend limits](https://platform.claude.com/spending/spend-limits), under Workspace limits, set its monthly spend limit to $60.
3. Sign the job server in to that workspace, choosing it in the browser: `ant auth login --profile fannotate`. Then add `ANTHROPIC_PROFILE=fannotate` to `.env`.
4. If you pay with prepaid credits, turn auto-reload off or cap it. The balance is then the most you can lose.

### Google Cloud (project `fannotate`)

* Done: the Speech-to-Text quota "Audio seconds per day" is 14,400 (4 hours, about $4) instead of 1,728,000. Change it under **IAM & Admin → Quotas**.
* Done: a $15/month budget, "Fannotate monthly", emails billing administrators at 50, 90 and 100%. Budgets only warn; they don't stop anything.
* Uploads are deleted right after transcription. A crash can leave some behind; this deletes anything in the bucket after a day:

```bash
echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":1}}]}' > /tmp/lifecycle.json && gcloud storage buckets update gs://fannotate_sources --lifecycle-file=/tmp/lifecycle.json
```

### Gemini Notebook

It isn't billed per use, but has daily quotas per Google account, and `~/.notebooklm` holds that account's login cookies. Use a separate Google account for it (`uv run notebooklm login`), not your main one, so that neither your quota nor your account is at stake.

## 5. The server at fannotate.ksays.dev

An Amazon Linux 2023 instance (1 CPU, 1 GB of memory) that also hosts Shervbet and WorldFigures behind the same tunnel. There the web server is on **8001** and the job server on **8002**; the tunnel route is `fannotate.ksays.dev` → `http://localhost:8001`. Never route to 8002.

* Code: `/opt/fannotate` (owned by root), with `.env` beside it. Data and credentials: `/var/lib/fannotate`, the home of the `fannotate` user.
* Services: `fannotate-web` and `fannotate-jobs`, from `deploy/`. Logs: `sudo journalctl -u fannotate-jobs -f`.
* Google access: service account `fannotate-server@fannotate.iam.gserviceaccount.com`, limited to Speech-to-Text and the `fannotate_sources` bucket. Its key is `/var/lib/fannotate/google.json` and doesn't expire: if the server is ever compromised, delete the key under **IAM & Admin → Service Accounts**.
* `/tmp` there is held in memory. Unpack and build in `/var/tmp`, or the machine can run out of memory and hang.

Sign in to Claude, and manage users (over SSH):

```bash
cd / && sudo -H -u fannotate /usr/local/bin/ant auth login --no-browser
```

```bash
cd / && sudo -H -u fannotate /opt/fannotate/.venv/bin/python /opt/fannotate/scripts/users.py add NAME
```

Sign in to Gemini Notebook. The server has no browser, so sign in on your own computer, under a separate profile, and copy the result over:

```bash
uv run notebooklm -p fannotate login --browser-timeout 1800
```

```bash
ssh -i KEY ec2-user@SERVER 'sudo install -d -o fannotate -g fannotate -m 700 /var/lib/fannotate/.notebooklm/profiles /var/lib/fannotate/.notebooklm/profiles/default && sudo install -o fannotate -g fannotate -m 600 /dev/stdin /var/lib/fannotate/.notebooklm/profiles/default/storage_state.json' < ~/.notebooklm/profiles/fannotate/storage_state.json
```

Update to the latest `main`, with memory capped:

```bash
sudo git -C /opt/fannotate pull --ff-only && sudo systemd-run --wait --pipe -p MemoryMax=350M -p WorkingDirectory=/opt/fannotate -E HOME=/root -E TMPDIR=/var/tmp -E UV_NO_CACHE=1 -E UV_PYTHON=/usr/bin/python3.12 /opt/uv/bin/uv sync --frozen --no-dev && sudo install -m 644 /opt/fannotate/deploy/*.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl restart fannotate-jobs fannotate-web
```
