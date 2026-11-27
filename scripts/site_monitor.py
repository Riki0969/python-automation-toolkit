#!/usr/bin/env python3
"""Website uptime monitor with Telegram alerts.

Checks a list of URLs (status code, optional keyword, response time) and sends
a Telegram message when a site goes DOWN and when it RECOVERS, including the
downtime duration. A site is only reported down after N consecutive failures,
to avoid false alarms caused by a single network hiccup.

Two ways to run it:
  * as a long-running service:   python site_monitor.py -f sites.txt --interval 60
  * from cron (one pass per run): python site_monitor.py -f sites.txt --once

Telegram credentials are read from the environment (or a .env file):
  TELEGRAM_BOT_TOKEN=123456:ABC...   TELEGRAM_CHAT_ID=123456789
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import requests

log = logging.getLogger("site_monitor")

USER_AGENT = "python-automation-toolkit/site-monitor 1.0"
TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Site:
    url: str
    keyword: str | None = None


@dataclass(frozen=True)
class CheckResult:
    url: str
    ok: bool
    status_code: int | None
    response_ms: int | None
    error: str | None = None


@dataclass
class SiteState:
    consecutive_failures: int = 0
    is_down: bool = False
    down_since: float | None = None
    last_error: str | None = None


# --------------------------------------------------------------------------- #
# Checking
# --------------------------------------------------------------------------- #
def check_site(session: requests.Session, site: Site, timeout: float) -> CheckResult:
    """Perform one HTTP check. Never raises: failures are returned as results."""
    start = time.monotonic()
    try:
        resp = session.get(site.url, timeout=timeout, allow_redirects=True)
    except requests.exceptions.SSLError:
        return CheckResult(site.url, False, None, None, "SSL certificate error")
    except requests.exceptions.Timeout:
        return CheckResult(site.url, False, None, None, f"Timeout after {timeout:g}s")
    except requests.exceptions.ConnectionError:
        return CheckResult(site.url, False, None, None, "Connection failed (DNS/refused)")
    except requests.exceptions.RequestException as exc:
        return CheckResult(site.url, False, None, None, type(exc).__name__)

    elapsed = int((time.monotonic() - start) * 1000)
    if resp.status_code >= 400:
        return CheckResult(site.url, False, resp.status_code, elapsed, f"HTTP {resp.status_code}")
    if site.keyword and site.keyword not in resp.text:
        return CheckResult(site.url, False, resp.status_code, elapsed, f"Keyword not found: {site.keyword!r}")
    return CheckResult(site.url, True, resp.status_code, elapsed)


def format_duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [f"{v}{unit}" for v, unit in ((days, "d"), (hours, "h"), (minutes, "m")) if v]
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


class Monitor:
    """Tracks state per site and decides when an alert must be sent.

    Pure logic (no network), so it can be unit-tested with fake results.
    """

    def __init__(self, failures_before_alert: int = 2) -> None:
        self.failures_before_alert = failures_before_alert
        self.states: dict[str, SiteState] = {}

    def process(self, result: CheckResult, now: float | None = None) -> str | None:
        """Update the state for one result; return an alert message or None."""
        now = time.time() if now is None else now
        state = self.states.setdefault(result.url, SiteState())
        url = html.escape(result.url)

        if result.ok:
            message = None
            if state.is_down:
                downtime = format_duration(now - (state.down_since or now))
                message = (
                    f"\U0001f7e2 <b>RECOVERED</b>\n{url}\n"
                    f"Status: HTTP {result.status_code} in {result.response_ms} ms\n"
                    f"Downtime: {downtime}"
                )
            self.states[result.url] = SiteState()
            return message

        state.consecutive_failures += 1
        state.last_error = result.error
        if state.down_since is None:
            state.down_since = now
        if not state.is_down and state.consecutive_failures >= self.failures_before_alert:
            state.is_down = True
            since = datetime.fromtimestamp(state.down_since, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            return (
                f"\U0001f534 <b>DOWN</b>\n{url}\n"
                f"Error: {html.escape(result.error or 'unknown')}\n"
                f"Failing since: {since} ({state.consecutive_failures} checks)"
            )
        return None

    # Persistence for --once mode (cron), so state survives between runs.
    def load(self, path: Path) -> None:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.states = {url: SiteState(**data) for url, data in raw.items()}

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({u: asdict(s) for u, s in self.states.items()}, indent=2), encoding="utf-8")
        tmp.replace(path)


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #
class Notifier(Protocol):
    def send(self, text: str) -> bool: ...


class ConsoleNotifier:
    """Prints alerts instead of sending them (--dry-run)."""

    def send(self, text: str) -> bool:
        log.warning("ALERT (dry-run):\n%s", text)
        return True


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, timeout: float = 10.0) -> None:
        self.url = TELEGRAM_API.format(token=token)
        self.chat_id = chat_id
        self.timeout = timeout

    def send(self, text: str) -> bool:
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(1, 4):
            try:
                resp = requests.post(self.url, json=payload, timeout=self.timeout)
                if resp.ok:
                    return True
                # Never log self.url: it contains the bot token.
                log.error("Telegram API error %s: %s", resp.status_code, resp.text[:200])
                if resp.status_code < 500 and resp.status_code != 429:
                    return False
            except requests.RequestException as exc:
                log.error("Telegram request failed (attempt %d): %s", attempt, type(exc).__name__)
            time.sleep(2 * attempt)
        return False


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def load_dotenv(path: Path = Path(".env")) -> None:
    """Tiny .env loader (KEY=VALUE lines) so python-dotenv is not required."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def read_sites(urls: list[str], urls_file: Path | None) -> list[Site]:
    """Sites from --url and from a file: one per line, 'URL [keyword text]'."""
    sites = [Site(u) for u in urls]
    if urls_file:
        for raw in urls_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            url, _, keyword = line.partition(" ")
            sites.append(Site(url, keyword.strip() or None))
    for site in sites:
        if not site.url.startswith(("http://", "https://")):
            raise ValueError(f"Invalid URL (must start with http:// or https://): {site.url}")
    return list(dict.fromkeys(sites))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Monitor websites and alert on Telegram when they go down or recover.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-u", "--url", action="append", default=[], help="URL to check (repeatable)")
    p.add_argument("-f", "--urls-file", type=Path, help="file with one 'URL [keyword]' per line")
    p.add_argument("-i", "--interval", type=int, default=60, help="seconds between checks")
    p.add_argument("-t", "--timeout", type=float, default=10.0, help="HTTP timeout in seconds")
    p.add_argument("--failures", type=int, default=2, help="consecutive failures before alerting")
    p.add_argument("--once", action="store_true", help="run a single pass (for cron)")
    p.add_argument(
        "--state-file",
        type=Path,
        default=Path(".site_monitor_state.json"),
        help="state file used with --once",
    )
    p.add_argument("--dry-run", action="store_true", help="print alerts instead of sending them")
    p.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    p.add_argument("--log-file", type=Path, help="also log to this file")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def setup_logging(verbose: bool, log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    # urllib3 would log full URLs, including the Telegram bot token, at DEBUG level.
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def run_pass(
    sites: list[Site], monitor: Monitor, notifier: Notifier, session: requests.Session, timeout: float
) -> int:
    """Check all sites concurrently; return the number of sites currently failing."""
    with ThreadPoolExecutor(max_workers=min(16, len(sites))) as pool:
        results = list(pool.map(lambda s: check_site(session, s, timeout), sites))
    failing = 0
    for r in results:
        if r.ok:
            log.info("UP    %-45s %s %5d ms", r.url, r.status_code, r.response_ms or 0)
        else:
            failing += 1
            log.warning("FAIL  %-45s %s", r.url, r.error)
        alert = monitor.process(r)
        if alert and not notifier.send(alert):
            log.error("Could not deliver alert for %s", r.url)
    return failing


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose, args.log_file)
    load_dotenv()

    notifier: Notifier
    if args.dry_run:
        notifier = ConsoleNotifier()
    else:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            log.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (env or .env), or use --dry-run")
            return 2
        notifier = TelegramNotifier(token, chat_id)

    if args.test_telegram:
        ok = notifier.send("✅ <b>site_monitor</b>: test message, Telegram alerts are working.")
        log.info("Test message %s", "sent" if ok else "FAILED")
        return 0 if ok else 1

    try:
        sites = read_sites(args.url, args.urls_file)
    except (OSError, ValueError) as exc:
        log.error("%s", exc)
        return 2
    if not sites:
        log.error("No sites to monitor: use --url or --urls-file")
        return 2

    monitor = Monitor(failures_before_alert=max(1, args.failures))
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    if args.once:
        monitor.load(args.state_file)
        failing = run_pass(sites, monitor, notifier, session, args.timeout)
        monitor.save(args.state_file)
        return 1 if failing else 0

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    log.info(
        "Monitoring %d site(s) every %ds (alert after %d failures). Ctrl+C to stop.",
        len(sites),
        args.interval,
        monitor.failures_before_alert,
    )
    while not stop.is_set():
        run_pass(sites, monitor, notifier, session, args.timeout)
        stop.wait(args.interval)
    log.info("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
