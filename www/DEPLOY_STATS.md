# Cookieless visitor stats with GoAccess

> **Maintainers only — needs SSH access to the server.** Runbook for lightweight, **cookieless,
> no-consent-banner** visitor statistics on the server. Companion to
> [DEPLOY_NGINX.md](DEPLOY_NGINX.md).

> **Placeholders.** `<SERVER_IP>`, `<SSH_USER>`, `<STATS_PATH>` and `<STATS_USER>` stand in for
> values kept out of this repository; substitute your own. The maintainers (listed in
> [.github/CODEOWNERS](../.github/CODEOWNERS)) hold the real values.

## Why this approach

The site is a fully static build (`adapter-static`, no server runtime) served by nginx. A
client-side analytics script would mean a device-side store or a third-party request, and
therefore a GDPR consent banner. Instead, the server **analyses the nginx access logs it already
writes**. [GoAccess](https://goaccess.io) turns those logs into a static HTML report.

- **No client JavaScript, no cookies, nothing stored on the visitor's device.** Nothing to consent
  to, so no banner. This is log analysis of data the site already lawfully processes for operation
  and security, **not** new client-side tracking.
- **No external runtime service, no npm dependency.** A single Ubuntu package on the server the
  site already runs on, which fits the goal of running for years with no external runtime.
- IP addresses are personal data, so **nginx truncates them before writing the log line** (the
  `anonymized` log format in [DEPLOY_NGINX.md](DEPLOY_NGINX.md) § 2). GoAccess therefore never
  sees a full address; `--anonymize-ip` below stays on as a belt-and-braces no-op. The processing
  is disclosed at `/legal#privacy`. Legal basis: legitimate interest in aggregate usage statistics.
- **Referral tracking comes free.** The `anonymized` format keeps `$http_referer`, so GoAccess's
  "Referring Sites" panel answers "who links to us" without any extra field or client-side hop.

**Trade-offs (by design):**

- GoAccess counts server requests, so **client-side in-app navigations are not counted**. Moving
  between prerendered pages via SvelteKit's client router issues no new page request unless the
  visitor hard-loads or `data-sveltekit-preload-data="hover"` prefetches the next page's HTML.
  Hard loads, direct links and prefetches are counted; soft in-app route changes are not.
- **Only the site's page views are counted.** The preview, tiles and data vhosts log to their own
  files (`preview.access.log`, `tiles.access.log`, `data.access.log`) and write no
  `pageviews.log` line, so map tile range requests and staging traffic never reach the report.
- **Only page views a browser rendered are counted.** A page load counts when the same visitor
  also fetched the app's JavaScript and an image, icon or map tile ([§ 2](#2-generator-script)).
  A reader who blocks images and never opens a map, or uses a text-only browser, is not counted.
- **The report runs up to 90 minutes behind.** A page view is held back for 30 minutes, until the
  requests that confirm it have had time to arrive, and the report is regenerated hourly.

## Paths

The report and its database live in sibling directories of the website directory, never inside it
([OPERATIONS.md](../OPERATIONS.md) § Server layout explains why):

- Report HTML: `~/bikenetkit/stats/index.html`
- Persistent aggregate DB: `~/bikenetkit/stats-db/`
- Generator script: `~/bikenetkit/gen-stats.sh`
- Page-view filter: `~/bikenetkit/filter-pageviews.py`, a copy of
  [scripts/server/filter-pageviews.py](scripts/server/filter-pageviews.py)

## 1. Install GoAccess

```bash
ssh <SSH_USER>@<SERVER_IP>
sudo apt-get update && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y goaccess
```

## 2. Generator script

GoAccess writes a **static HTML file**: no long-running WebSocket daemon, no extra open port,
nothing to keep alive for years. The persistent on-disk DB (`--persist`/`--restore`) means totals
survive log rotation: each run folds the current log into what's already stored.

**GoAccess reads a page-view log, not the access log.** Browsers send `Sec-Fetch-Mode: navigate`
when a person loads a page; vulnerability scanners and scripts almost never do. A scanner that
fetches `/` with a current-looking browser user agent is otherwise indistinguishable from a person
in a single log line. So nginx writes navigations to `pageviews.log`, next to the full
`access.log`, and that file is the only thing GoAccess reads. The `$is_navigation` map and the
second `access_log` line are part of the nginx setup in [DEPLOY_NGINX.md](DEPLOY_NGINX.md) § 2.
The page-view log has the same format and the same truncated addresses as `access.log`, and
`/etc/logrotate.d/nginx` globs `*.log`, so it inherits the 14-day retention. The cost is browsers
too old to send `Sec-Fetch-*` (Safari before 16.4, 2023), which are not counted.

**And of those, only the page views a browser rendered.** The navigation header stops scripts, but
not a crawler that sends it. Two kinds have shown up, each from thousands of addresses with one
page per address, so neither an address nor a user agent identifies them: one fetches the HTML and
nothing else, under the user agents of current browsers; the other drives a headless browser that
runs the page's JavaScript but loads no images. What a reader's browser does and theirs do not is
in the other logs:

| Visitor                  | `/_app/env.js` | image or icon | map tiles |
| ------------------------ | -------------- | ------------- | --------- |
| Reader                   | 100%           | about 80%     | 52–59%    |
| Headless-browser crawler | 78%            | 2%            | 2%        |
| HTML-only crawler        | 0%             | 2%            | 0%        |

(Share of visitors with at least one such request, 16–30 Nov 2026.)

[scripts/server/filter-pageviews.py](scripts/server/filter-pageviews.py) applies that. It reads
`pageviews.log`, and passes a line on to GoAccess only when the same visitor (truncated address
plus user agent) also made, within 30 minutes before or after:

- a request for `/_app/env.js`, which SvelteKit loads on every page and nginx serves `no-cache`, so
  a browser asks for it on every hard load; **and**
- a request for an image or icon on the site or data host, or any request to the tiles host.

Two smaller rules sit on top. A user agent that names itself (`bot`, `crawl`, `spider`,
`headless`, `curl`, …) is dropped even with that evidence, because some declared crawlers do render
pages. And one visitor counts for at most 40 page views a day, which caps what a single machine
reloading pages can add. The filter writes nothing to disk and keeps no state: every run reads the
live logs and yesterday's (`.1`), and GoAccess skips the lines it has already counted. If the
build ever stops shipping `/_app/env.js`, the filter notices that the file is requested by nobody,
drops that condition and says so in its output, so the report gets noisier, not empty.

It prints one summary line per run, which ends up in the journal:

```bash
journalctl -u bikenetkit-stats -n 5 --no-pager
```

Install it from a checkout, and again whenever the script changes:

```bash
scp www/scripts/server/filter-pageviews.py <SSH_USER>@<SERVER_IP>:bikenetkit/
```

`pnpm check:stats-filter` runs the script's self-test locally; it needs only `python3`.

```bash
mkdir -p ~/bikenetkit/stats ~/bikenetkit/stats-db
tee ~/bikenetkit/gen-stats.sh > /dev/null <<'SH'
#!/usr/bin/env bash
set -euo pipefail
python3 /home/<SSH_USER>/bikenetkit/filter-pageviews.py | goaccess - \
  --log-format=COMBINED \
  --anonymize-ip \
  --persist --restore --db-path /home/<SSH_USER>/bikenetkit/stats-db \
  --ignore-crawlers \
  --ignore-panel=HOSTS \
  --browsers-file=/home/<SSH_USER>/bikenetkit/goaccess-bots.list \
  --unknowns-as-crawlers \
  --ignore-status=400 --ignore-status=404 --ignore-status=405 \
  --exclude-ip=127.0.0.1 \
  -o /home/<SSH_USER>/bikenetkit/stats/index.html
SH
chmod +x ~/bikenetkit/gen-stats.sh
```

- `--anonymize-ip` zeroes the last IPv4 octet / IPv6 suffix. nginx already did this at write
  time, so this is redundant by design: it keeps the DB anonymous even if someone points GoAccess
  at an older, unmasked log file.
- `--persist` / `--restore` / `--db-path` make a cumulative store that outlives logrotate.
- `--ignore-crawlers`, `--browsers-file` and `--unknowns-as-crawlers` are the layer behind the
  filter. They work on the user agent alone, so they only catch what names itself or poses as one
  fixed, recognisable string. That is no defence against a crawler that rotates current browser
  user agents, which is why the filter above decides on behaviour first.
- `--browsers-file` lists extra user-agent substrings classed as crawlers: the scanners seen in the
  log (zgrab, Censys, Palo Alto, Infrawatch, `python-requests`, `curl`, …), Mastodon/Fediverse
  link-preview fetchers, and the few fixed "browser" strings scanners pose as (Chrome 108 on
  macOS 13.1, Safari on iOS 13.2.3, MSIE). One `<substring><TAB>Crawlers` per line; see the list
  below.
  - A crawler that names itself in a Chrome user agent (`Reflectionbot`, `meta-externalagent`) is
    counted as Chrome by GoAccess unless it is listed here. The OS panel gives it away: its
    "Crawlers" row is hits from a recognised browser with no recognisable operating system.
  - Do not pin browser versions here (`Chrome/150.0.0.0`). The list did for a while, against a
    crawler stuck on a few Chrome versions, and dropped every reader on those versions with it.
- `--unknowns-as-crawlers` counts anything GoAccess cannot identify as a browser, including
  requests with no user agent, as a crawler.
- `--ignore-status=400/404/405` drops the vulnerability probes (`/.env`, `/wp-admin/…`,
  `/.git/config`), which all end in one of these and are most of the requests a public server
  sees. A real reader following a broken link is lost too, which is an acceptable trade.
- `--ignore-panel=HOSTS` drops the "Visitor Hostnames and IPs" panel, which stores every truncated
  address with its user agent and hit counts. Kept in the persistent DB, that is a per-visitor
  record with no expiry, which is not what `/legal` means by "statistics are kept indefinitely in
  anonymous form". Unique-visitor counts still work without it.
- `--exclude-ip=127.0.0.1` drops server-local health checks.

The scanner list, `~/bikenetkit/goaccess-bots.list`:

```bash
printf "%s\tCrawlers\n" \
  "zgrab" "CensysInspect" "Palo Alto Networks" "Infrawatch" "InternetMeasurement" \
  "Go-http-client" "python-requests" "libredtail" "ForestEngine" "OAI-SearchBot" \
  "Let's Encrypt validation" \
  "Mac OS X 13_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/108.0.0.0" \
  "iPhone OS 13_2_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/13.0.3" \
  "Mastodon/" "Pleroma" "Akkoma" "Misskey" "curl/" "MSIE " \
  "Firefox/71.0" "Chrome/81.0.4044.129" "Edg/90.0.818.46" \
  "Reflectionbot" "meta-externalagent" '\x22Mozilla' \
  > ~/bikenetkit/goaccess-bots.list
```

`\x22Mozilla` is how nginx logs a user agent that was sent wrapped in double quotes, which no
browser does. Editing the list or the filter changes only what is counted from then on; for the
days already in the DB, see [Re-filtering recent days](#re-filtering-recent-days).

## 3. Schedule it (systemd timer)

```bash
sudo tee /etc/systemd/system/bikenetkit-stats.service > /dev/null <<'UNIT'
[Unit]
Description=Regenerate BikeNetKit GoAccess report
[Service]
Type=oneshot
User=<SSH_USER>
# Without this the unit fails: nginx logs are `www-data:adm 0640`, so the service user needs the
# `adm` group to read them. Pair it with `sudo usermod -aG adm <SSH_USER>` — the group has to
# exist on the account as well, or `SupplementaryGroups` has nothing to grant.
SupplementaryGroups=adm
ExecStart=/home/<SSH_USER>/bikenetkit/gen-stats.sh
UNIT

sudo tee /etc/systemd/system/bikenetkit-stats.timer > /dev/null <<'UNIT'
[Unit]
Description=Hourly BikeNetKit stats regeneration
[Timer]
OnCalendar=hourly
Persistent=true
[Install]
WantedBy=timers.target
UNIT

sudo systemctl daemon-reload
sudo systemctl enable --now bikenetkit-stats.timer
```

Cadence is a preference; hourly is plenty for a low-traffic showcase. A cron entry works equally
well (`0 * * * * /home/<SSH_USER>/bikenetkit/gen-stats.sh`).

**Rotation loses nothing.** logrotate runs at a random minute after midnight, and the lines
written since the last hourly run move to `pageviews.log.1` with it. The filter reads that file
on every run, so they are counted an hour later. The hook below predates the filter, from when
GoAccess read only the live log; it is still installed, does no harm, and a new server does not
need it. Debian's `/etc/logrotate.d/nginx` runs `/etc/logrotate.d/httpd-prerotate/*` before
rotating:

```bash
sudo mkdir -p /etc/logrotate.d/httpd-prerotate
sudo tee /etc/logrotate.d/httpd-prerotate/bikenetkit-stats > /dev/null <<'SH'
#!/bin/sh
# Never block rotation on a stats failure.
systemctl start bikenetkit-stats.service || true
SH
sudo chmod 755 /etc/logrotate.d/httpd-prerotate/bikenetkit-stats
run-parts --test /etc/logrotate.d/httpd-prerotate     # lists the hook; no dot in the name
```

`systemctl start` on a oneshot unit waits for it to finish, so rotation starts after the DB is up
to date. The hook runs as root; the unit still runs GoAccess as `<SSH_USER>`.

## 4. Serve the report behind Basic Auth

The report is **private**. The `location /<STATS_PATH>/` block that serves it, with
`auth_basic` and its own access log switched off, is already part of the site vhost in
[DEPLOY_NGINX.md](DEPLOY_NGINX.md) § 2. Create the credential file it names (the secret lives only
on the box, never in the repo):

```bash
sudo apt-get install -y apache2-utils
(umask 077; openssl rand -base64 24 | tr -d '/+=\n' > ~/bikenetkit/.stats-credentials)
sudo htpasswd -i -B -C 12 -c /etc/nginx/.htpasswd-stats <STATS_USER> < ~/bikenetkit/.stats-credentials
sudo chown root:www-data /etc/nginx/.htpasswd-stats && sudo chmod 640 /etc/nginx/.htpasswd-stats
sudo nginx -t && sudo systemctl reload nginx
```

nginx (`www-data`) must be able to traverse into `~/bikenetkit/stats/`, so the `chmod o+x`
home-dir caveat in [DEPLOY_NGINX.md](DEPLOY_NGINX.md) § 3 applies. `~/bikenetkit` is already
`0775`; make sure `~/bikenetkit/stats` is `0755`.

## 5. Verify

```bash
# On the box: report exists and is non-empty
~/bikenetkit/gen-stats.sh && test -s ~/bikenetkit/stats/index.html && echo OK

# Auth: 401 without creds, 200 with
curl -sI https://bikenetkit.org/<STATS_PATH>/ | head -1              # 401
curl -sI -u <STATS_USER>:PASS https://bikenetkit.org/<STATS_PATH>/ | head -1  # 200
```

Open `https://bikenetkit.org/<STATS_PATH>/` in a browser (credentials prompt), generate some page
hits, re-run the script, and confirm views increase and **no full IPs are shown** (last octet
zeroed). Force a rotation (`sudo logrotate -f /etc/logrotate.d/nginx`), add traffic and re-run:
totals should **grow from the prior total**, not reset, which proves the persistent DB works.

## Rebuilding the DB

Only the last 14 days of logs survive on disk, so a rebuild loses everything older. Don't empty
the DB without a reason. When there is one, the four steps are:

```bash
sudo systemctl stop bikenetkit-stats.timer                  # 1. no hourly run in the middle
rm -rf ~/bikenetkit/stats-db && mkdir ~/bikenetkit/stats-db # 2. empty the DB

# 3. fold in every log on disk, rotated and live, through the filter
python3 ~/bikenetkit/filter-pageviews.py --rotated | goaccess - \
  --log-format=COMBINED --anonymize-ip \
  --persist --restore --db-path /home/<SSH_USER>/bikenetkit/stats-db \
  --ignore-crawlers --ignore-panel=HOSTS \
  --browsers-file=/home/<SSH_USER>/bikenetkit/goaccess-bots.list --unknowns-as-crawlers \
  --ignore-status=400 --ignore-status=404 --ignore-status=405 --exclude-ip=127.0.0.1 \
  -o /home/<SSH_USER>/bikenetkit/stats/index.html

sudo systemctl start bikenetkit-stats.timer                 # 4. resume the schedule
```

## Re-filtering recent days

A crawler the filter missed stays in the totals, because the DB holds aggregates, not log lines.
The days whose lines are still on disk can be parsed again through a stricter filter or
`goaccess-bots.list`. Older days cannot, and keep the figures they have.

This works without emptying the DB because GoAccess stores every table per date. On `--restore`
with `--keep-last=N` it loads only the dates listed in `I32_DATES.db`, as long as that file lists
exactly `N` of them. Trimming that one file therefore cuts the recent days out of a copy of the
DB, and the rotated logs put them back, filtered. Checked against GoAccess 1.9.4.

Do it in one sitting, on a copy, and not across midnight UTC, when logrotate drops the oldest log.

```bash
cd ~/bikenetkit
sudo systemctl stop bikenetkit-stats.timer && ./gen-stats.sh
cp -p stats/index.html "stats/unfiltered-$(date -u +%F).html"  # the report as it was
cp -a stats-db stats-db.splice                                  # everything below works on a copy
# ...now install the changed filter-pageviews.py, or extend goaccess-bots.list...

FLAGS=(--log-format=COMBINED --anonymize-ip --ignore-crawlers --ignore-panel=HOSTS
  --browsers-file="$HOME/bikenetkit/goaccess-bots.list" --unknowns-as-crawlers
  --ignore-status=400 --ignore-status=404 --ignore-status=405 --exclude-ip=127.0.0.1
  --db-path "$HOME/bikenetkit/stats-db.splice")
goaccess /dev/null "${FLAGS[@]}" --restore -o /tmp/base.json    # baseline to compare against

# CUT is the day after the first line of the oldest rotated log: that first day is only partly
# on disk, so it stays as it is.
zcat -f "$(ls -tr /var/log/nginx/pageviews.log.* | head -1)" | head -1
CUT=20261112

# 1. Keep only the dates before CUT. The file is a 17-byte tpl header, then one uint32 per date.
N=$(python3 - "$CUT" <<'PY'
import os, struct, sys
path = os.path.expanduser("~/bikenetkit/stats-db.splice/I32_DATES.db")
raw = open(path, "rb").read()
assert raw[:4] == b"tpl\0" and raw[8:13] == b"A(u)\0"
keep = [d for d in struct.unpack("<%dI" % ((len(raw) - 17) // 4), raw[17:]) if d < int(sys.argv[1])]
head = b"tpl\0" + struct.pack("<I", 17 + 4 * len(keep)) + b"A(u)\0"
open(path, "wb").write(head + struct.pack("<I%dI" % len(keep), len(keep), *keep))
print(len(keep))
PY
)
goaccess /dev/null "${FLAGS[@]}" --restore --persist --keep-last="$N" -o /tmp/pruned.json
rm stats-db.splice/IGLP_LAST_PARSE.db   # else replayed lines are skipped as already parsed

# 2. Replay every log on disk from CUT on, rotated and live, through the filter. No --keep-last
#    here: it would evict the oldest date for every new one.
python3 filter-pageviews.py --rotated --since "$CUT" |
  goaccess - "${FLAGS[@]}" --restore --persist -o /tmp/spliced.json

# 3. Swap, regenerate the report, resume.
mv stats-db "stats-db.bak-$(date -u +%F)" && mv stats-db.splice stats-db
./gen-stats.sh && sudo systemctl start bikenetkit-stats.timer
```

`filter-pageviews.py --rotated --since "$CUT" --by-day --dry-run` prints what the replay will
count per day without touching anything, which is the quickest way to see whether a changed rule
does what was intended.

Check before step 3, in the `visitors` panel of the three JSON files: `pruned.json` has exactly
the dates before `CUT`, with the hits and visitors `base.json` has for them; `spliced.json` has
those unchanged and the later days lower. After the swap, a second `gen-stats.sh` must not change
the totals.

- **"Total Requests" in the header overcounts afterwards.** It is a run counter for the whole DB,
  not a per-date figure, so the replayed lines are in it twice. Valid requests, visitors and every
  panel are per date and come out right.
- **The old DB directory and the saved report are the undo.** Both hold the same anonymised
  aggregates as the live ones, so keeping them does not extend any retention. No raw log is
  copied anywhere.

## Retention & privacy

The published notice is [`/legal#privacy`](src/routes/legal/+page.svelte). It states these as
facts, so the server has to match them. `pnpm check:privacy` (read-only, over SSH) checks the
first one, masking and retention, against the running config.

- **Access logs carry truncated IPs only**, on every vhost (site, preview, tiles, data), because
  nginx masks at write time. Retention is pinned to **14 days** in `/etc/logrotate.d/nginx`
  ([DEPLOY_NGINX.md](DEPLOY_NGINX.md) § 5); the notice quotes that number.
- **`error_log` still contains full IPs**, because nginx cannot format it. Same 14-day rotation;
  disclosed in the notice; don't archive it anywhere longer-lived.
- The GoAccess `stats-db` holds **only anonymised aggregates** (no per-address panel, see
  `--ignore-panel=HOSTS` in § 2), so it is not a second copy of personal data and is safe to keep
  long-term.
- No consent banner is required because nothing is stored on or read from the visitor's device.
  That argument breaks the moment any client-side analytics, third-party embed or CDN font is
  added.
