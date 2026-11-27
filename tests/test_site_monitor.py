from __future__ import annotations

from pathlib import Path

import pytest
import requests

import site_monitor as sm

URL = "https://shop.example.com"


def ok() -> sm.CheckResult:
    return sm.CheckResult(URL, True, 200, 120)


def fail(error: str = "HTTP 503") -> sm.CheckResult:
    return sm.CheckResult(URL, False, 503, 80, error)


def test_alert_only_after_consecutive_failures() -> None:
    mon = sm.Monitor(failures_before_alert=2)
    assert mon.process(fail(), now=1000) is None  # first failure: no alert yet
    alert = mon.process(fail(), now=1060)
    assert alert is not None and "DOWN" in alert and "HTTP 503" in alert
    assert mon.process(fail(), now=1120) is None  # no repeated alerts while down


def test_single_failure_then_recovery_is_silent() -> None:
    mon = sm.Monitor(failures_before_alert=2)
    assert mon.process(fail(), now=1000) is None
    assert mon.process(ok(), now=1060) is None
    assert mon.states[URL].consecutive_failures == 0


def test_recovery_reports_downtime() -> None:
    mon = sm.Monitor(failures_before_alert=1)
    mon.process(fail(), now=1000)
    alert = mon.process(ok(), now=1000 + 3 * 60 + 5)
    assert alert is not None
    assert "RECOVERED" in alert and "Downtime: 3m 5s" in alert


def test_messages_are_html_escaped() -> None:
    mon = sm.Monitor(failures_before_alert=1)
    alert = mon.process(fail("Keyword not found: '<b>'"), now=0)
    assert alert is not None and "&lt;b&gt;" in alert


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0s"), (59, "59s"), (60, "1m"), (3725, "1h 2m 5s"), (90061, "1d 1h 1m 1s")],
)
def test_format_duration(seconds: int, expected: str) -> None:
    assert sm.format_duration(seconds) == expected


def test_state_persistence(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    mon = sm.Monitor(failures_before_alert=2)
    mon.process(fail(), now=1000)
    mon.save(state)

    restored = sm.Monitor(failures_before_alert=2)
    restored.load(state)
    alert = restored.process(fail(), now=1060)  # second failure across runs
    assert alert is not None and "DOWN" in alert


def test_read_sites(tmp_path: Path) -> None:
    f = tmp_path / "sites.txt"
    f.write_text("# comment\nhttps://a.example.com\n\nhttps://b.example.com Add to cart\n", encoding="utf-8")
    sites = sm.read_sites(["https://a.example.com"], f)
    assert sites == [sm.Site("https://a.example.com"), sm.Site("https://b.example.com", "Add to cart")]
    with pytest.raises(ValueError):
        sm.read_sites(["ftp://nope"], None)


class FakeResponse:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text


class FakeSession:
    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response

    def get(self, *_: object, **__: object) -> FakeResponse:
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.parametrize(
    ("response", "site", "is_ok", "error"),
    [
        (FakeResponse(200, "welcome"), sm.Site(URL), True, None),
        (FakeResponse(500), sm.Site(URL), False, "HTTP 500"),
        (
            FakeResponse(200, "maintenance"),
            sm.Site(URL, "Add to cart"),
            False,
            "Keyword not found: 'Add to cart'",
        ),
        (requests.exceptions.Timeout(), sm.Site(URL), False, "Timeout after 5s"),
        (requests.exceptions.ConnectionError(), sm.Site(URL), False, "Connection failed (DNS/refused)"),
    ],
)
def test_check_site(
    response: FakeResponse | Exception, site: sm.Site, is_ok: bool, error: str | None
) -> None:
    result = sm.check_site(FakeSession(response), site, timeout=5)  # type: ignore[arg-type]
    assert result.ok is is_ok
    assert result.error == error


def test_requires_telegram_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert sm.main(["-u", URL, "--once"]) == 2
