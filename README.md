# python-automation-toolkit

[![ci](https://github.com/riccardocosta-dev/python-automation-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/riccardocosta-dev/python-automation-toolkit/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
![mypy strict](https://img.shields.io/badge/types-mypy%20strict-2A6DB2)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

**Three small, production-minded Python scripts that solve everyday business problems: messy spreadsheets, websites going down unnoticed, and backups nobody checks.**

Each script is a single file with a clear command-line interface (`argparse`), logging, type hints, error handling and tests. Use them as they are, schedule them with cron, or adapt them to your workflow.

| Script | Problem it solves |
|--------|-------------------|
| [`csv_merge.py`](#1-csv_mergepy--merge-and-clean-csvexcel-files) | "I have 12 exports with different columns, duplicates and empty rows" |
| [`site_monitor.py`](#2-site_monitorpy--uptime-monitor-with-telegram-alerts) | "I want a Telegram message the minute my site goes down" |
| [`folder_backup.py`](#3-folder_backuppy--folder-backup-to-s3--sftp) | "I need automatic off-site backups of this folder" |

---

## Requirements

- Python **3.10+** (tested on 3.10, 3.12, 3.13)
- Dependencies in [`requirements.txt`](requirements.txt): `pandas`, `openpyxl`, `requests`, and `boto3` / `paramiko` only if you back up to S3 / SFTP

```bash
git clone https://github.com/riccardocosta-dev/python-automation-toolkit.git
cd python-automation-toolkit
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                   # only for Telegram / S3 credentials
```

---

## 1. `csv_merge.py`: merge and clean CSV/Excel files

Combines any number of `.csv`, `.tsv`, `.xlsx`, `.xls` files (files, folders or globs) into one clean dataset and writes a report of everything it changed.

**What it handles automatically**
- Different delimiters (`,` `;` tab) and encodings (UTF-8, UTF-8 with BOM, Windows-1252)
- Inconsistent headers: `"Customer E-mail "`, `"customer e-mail"` → `customer_e_mail` (accents removed too)
- Leading/trailing spaces, fully empty rows
- Duplicates on all columns or on chosen key columns (case-insensitive, e.g. e-mails)
- Columns that exist only in some files (reported, filled with blanks)
- Excel output with frozen header row and auto-sized columns

```bash
python scripts/csv_merge.py examples/data -o customers.xlsx --dedupe-on e-mail --add-source -r report.md
```

```text
11:52:59 [INFO] Read customers_newsletter.csv                      4 rows, 4 columns
11:52:59 [INFO] Read customers_shop.csv                            5 rows, 4 columns
11:52:59 [INFO] Done: 9 rows in, 1 empty + 2 duplicates removed, 6 rows written to customers.xlsx
11:52:59 [INFO] Report written to report.md
```

<details>
<summary>Generated <code>report.md</code> (excerpt)</summary>

| Metric | Value |
|---|---:|
| Input files | 2 |
| Rows read | 9 |
| Empty rows removed | 1 |
| Duplicate rows removed | 2 |
| **Rows written** | **6** |
| Columns | 6 |

**Columns not present in every file**
- `signup_date` missing in: `customers_shop.csv`
- `total_spent` missing in: `customers_newsletter.csv`

| Column | Empty | % |
|---|---:|---:|
| customer_name | 0 | 0.0% |
| e_mail | 0 | 0.0% |
| signup_date | 2 | 33.3% |
| total_spent | 4 | 66.7% |

</details>

| Option | Description |
|--------|-------------|
| `-o, --output` | Output file, `.csv` or `.xlsx` (required) |
| `-r, --report` | Report file, `.md` or `.json` |
| `--dedupe-on COL ...` | Columns that identify a duplicate (default: all columns) |
| `--no-dedupe` / `--no-strip` / `--keep-headers` | Disable individual cleaning steps |
| `--add-source` | Add a `source_file` column with the origin of each row |
| `--all-sheets` | Read every sheet of Excel files, not only the first |

![csv_merge output in Excel](docs/screenshots/csv-merge.svg)

---

## 2. `site_monitor.py`: uptime monitor with Telegram alerts

Checks a list of websites concurrently and sends a Telegram message when one goes **down** and when it **recovers** (with the downtime duration).

**Features**
- Status code, optional **keyword check** (catches "200 OK" maintenance pages or broken deploys), response time
- Alerts only after *N* consecutive failures (default 2) to avoid false alarms
- One alert per incident, no spam while the site stays down
- Runs as a **service** (`--interval 60`) or from **cron** (`--once`, state saved in a JSON file)
- `--dry-run` prints alerts instead of sending, `--test-telegram` checks your bot setup
- The bot token is never written to logs

**Setup (2 minutes)**
1. In Telegram, talk to [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`
3. Put both in `.env` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) and run `python scripts/site_monitor.py --test-telegram`

```bash
# sites.txt: one per line, optionally followed by a keyword that must appear in the page
python scripts/site_monitor.py -f examples/sites.txt --interval 60
```

```text
2026-11-27 11:53:01 [INFO] UP    https://example.com                           200   243 ms
2026-11-27 11:53:01 [INFO] UP    https://www.python.org                        200    76 ms
2026-11-27 11:53:01 [WARNING] FAIL  https://httpbin.org/status/503                HTTP 503
```

Telegram messages look like this:

```text
🔴 DOWN                                   🟢 RECOVERED
https://shop.example.com                  https://shop.example.com
Error: HTTP 503                           Status: HTTP 200 in 182 ms
Failing since: 2026-11-27 10:53 UTC       Downtime: 4m 12s
```

![Telegram alert](docs/screenshots/telegram-alert.svg)

**Run it permanently**, either with cron (every 5 minutes):

```cron
*/5 * * * * cd /opt/python-automation-toolkit && .venv/bin/python scripts/site_monitor.py -f sites.txt --once --log-file /var/log/site_monitor.log
```

or as a systemd service:

```ini
# /etc/systemd/system/site-monitor.service
[Unit]
Description=Website uptime monitor
After=network-online.target

[Service]
WorkingDirectory=/opt/python-automation-toolkit
ExecStart=/opt/python-automation-toolkit/.venv/bin/python scripts/site_monitor.py -f sites.txt --interval 60
Restart=always
User=monitor

[Install]
WantedBy=multi-user.target
```

---

## 3. `folder_backup.py`: folder backup to S3 / SFTP

Creates a timestamped archive of a folder, uploads it with a SHA-256 checksum, verifies the upload and deletes the oldest backups beyond `--keep`.

**Destinations**

| Destination | Example |
|-------------|---------|
| Local folder / mounted NAS | `-d /mnt/nas/backups` |
| AWS S3 | `-d s3://my-bucket/website` |
| S3-compatible (Backblaze B2, Wasabi, MinIO, Hetzner Object Storage...) | `-d s3://bucket/prefix --endpoint-url https://s3.eu-central-003.backblazeb2.com` |
| SFTP (any SSH server) | `-d sftp://backup@nas.example.com:22/backups --ssh-key ~/.ssh/id_ed25519` |

**Safety details**
- Uploads go to a temporary name and are renamed when complete: no half-written backups
- SFTP refuses unknown host keys by default (MITM protection); `--trust-new-host` is explicit opt-in
- Exclusion patterns prune whole directories (`node_modules`, `.git`, `cache`) without walking them
- Non-zero exit code on failure, so cron/monitoring can catch it

```bash
python scripts/folder_backup.py /var/www/shop -d s3://acme-backups/shop --keep 14 -x "*.log" cache node_modules
```

```text
2026-11-27 03:00:02 [INFO] Archiving /var/www/shop ...
2026-11-27 03:00:04 [INFO] Created shop-20261127-030002.tar.gz: 1843 files, 212.6 MB -> 61.3 MB (sha256 2f40e4733cf0...)
2026-11-27 03:00:04 [INFO] Uploading to s3://acme-backups/shop ...
2026-11-27 03:00:11 [INFO] Uploaded shop-20261127-030002.tar.gz
2026-11-27 03:00:11 [INFO] Rotated out shop-20261113-030001.tar.gz
2026-11-27 03:00:11 [INFO] Backup OK in 9.2s (1 old backup(s) removed, keeping 14)
```

| Option | Description |
|--------|-------------|
| `-d, --dest` | Destination path or URI (required) |
| `-k, --keep` | Backups to keep at the destination (default 7) |
| `-x, --exclude` | Glob patterns to skip |
| `--format` | `tar.gz` (default) or `zip` |
| `--endpoint-url`, `--region` | S3-compatible provider settings |
| `--ssh-key`, `--trust-new-host` | SFTP settings |
| `--dry-run` | List what would be archived, upload nothing |
| `--log-file` | Also log to a file |

Nightly cron example:

```cron
30 2 * * * /opt/python-automation-toolkit/.venv/bin/python /opt/python-automation-toolkit/scripts/folder_backup.py /var/backups/webstack -d s3://acme-backups/vps1 --keep 30 --log-file /var/log/folder_backup.log
```

**Restore** is standard tooling: `sha256sum -c file.tar.gz.sha256 && tar -xzf file.tar.gz`.

---

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .   # lint + formatting
mypy                                    # strict type checking
pytest                                  # 31 tests, no network needed
```

```text
$ pytest
...............................                                          [100%]
31 passed in 2.25s
```

Tests cover header normalisation, encodings/delimiters, deduplication, Excel output, alert state machine (no false alarms, no duplicate alerts, recovery with downtime), HTTP error mapping, archive creation, exclusions, rotation and checksum integrity. GitHub Actions runs everything on Python 3.10, 3.12 and 3.13.

## Project structure

```text
python-automation-toolkit/
├── scripts/
│   ├── csv_merge.py
│   ├── site_monitor.py
│   └── folder_backup.py
├── tests/                 # pytest suite
├── examples/              # sample CSVs and sites.txt
├── requirements.txt
├── requirements-dev.txt
└── pyproject.toml         # ruff, mypy, pytest config
```

## Related projects

- [vps-setup-checklist](https://github.com/riccardocosta-dev/vps-setup-checklist): where these scripts fit in a complete VPS setup
- [docker-nginx-ssl-stack](https://github.com/riccardocosta-dev/docker-nginx-ssl-stack): its volume backups pair well with `folder_backup.py` for off-site copies
- [linux-server-hardening](https://github.com/riccardocosta-dev/linux-server-hardening): secure the server these scripts run on

## Need a custom automation?

I write Python scripts that save hours of manual work: data cleaning, reports, monitoring, backups, API integrations.
Contact me on [Fiverr](https://www.fiverr.com/matrix0393) or [Upwork](https://www.upwork.com/freelancers/~01a4c7bf7079392d3d).

## License

[MIT](LICENSE)
