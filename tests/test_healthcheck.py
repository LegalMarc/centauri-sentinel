"""Tests for sentinel/healthcheck.py.

Covers the main() probe against /healthz: 200 → exit(0), non-200 → exit(1),
exception → exit(1).  The probe must target /healthz (liveness), NOT /readyz
(readiness), so external-device failures do not restart the container.
"""

from __future__ import annotations

import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from sentinel.healthcheck import main


def _make_response(status: int) -> MagicMock:
    resp = MagicMock()
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    resp.status = status
    return resp


# ---------------------------------------------------------------------------
# Exit 0 on HTTP 200
# ---------------------------------------------------------------------------


def test_healthcheck_exits_0_on_200() -> None:
    resp = _make_response(200)
    with (
        patch("sentinel.healthcheck.urllib.request.urlopen", return_value=resp),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 0


# ---------------------------------------------------------------------------
# Exit 1 on non-200
# ---------------------------------------------------------------------------


def test_healthcheck_exits_1_on_503() -> None:
    resp = _make_response(503)
    with (
        patch("sentinel.healthcheck.urllib.request.urlopen", return_value=resp),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Exit 1 on connection error
# ---------------------------------------------------------------------------


def test_healthcheck_exits_1_on_connection_error() -> None:
    with (
        patch(
            "sentinel.healthcheck.urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Exit 1 on timeout
# ---------------------------------------------------------------------------


def test_healthcheck_exits_1_on_timeout() -> None:
    with (
        patch(
            "sentinel.healthcheck.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# Respects BIND_PORT env var
# ---------------------------------------------------------------------------


def test_healthcheck_uses_bind_port_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BIND_PORT", "9999")
    resp = _make_response(200)
    captured_url: list[str] = []

    def _fake_urlopen(url: str, timeout: int) -> MagicMock:
        captured_url.append(url)
        return resp

    with (
        patch("sentinel.healthcheck.urllib.request.urlopen", side_effect=_fake_urlopen),
        pytest.raises(SystemExit),
    ):
        main()

    assert "9999" in captured_url[0]


# ---------------------------------------------------------------------------
# Probes /healthz, NOT /readyz
# ---------------------------------------------------------------------------


def test_healthcheck_probes_healthz_not_readyz() -> None:
    """The container probe must target /healthz (liveness) so that a
    powered-off printer does not restart the container."""
    resp = _make_response(200)
    captured_url: list[str] = []

    def _fake_urlopen(url: str, timeout: int) -> MagicMock:
        captured_url.append(url)
        return resp

    with (
        patch("sentinel.healthcheck.urllib.request.urlopen", side_effect=_fake_urlopen),
        pytest.raises(SystemExit),
    ):
        main()

    assert len(captured_url) == 1
    assert "/healthz" in captured_url[0]
    assert "/readyz" not in captured_url[0]


# ---------------------------------------------------------------------------
# Probes BIND_HOST when it is a specific address (issue #14)
# ---------------------------------------------------------------------------


def _captured_url(monkeypatch: pytest.MonkeyPatch, bind_host: str) -> str:
    monkeypatch.setenv("BIND_HOST", bind_host)
    monkeypatch.setenv("BIND_PORT", "8000")
    resp = _make_response(200)
    captured_url: list[str] = []

    def _fake_urlopen(url: str, timeout: int) -> MagicMock:
        captured_url.append(url)
        return resp

    with (
        patch("sentinel.healthcheck.urllib.request.urlopen", side_effect=_fake_urlopen),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()

    assert exc_info.value.code == 0
    assert len(captured_url) == 1
    return captured_url[0]


@pytest.mark.parametrize("bind_host", ["0.0.0.0", "::", "[::]"])
def test_healthcheck_wildcard_bind_host_probes_localhost(
    monkeypatch: pytest.MonkeyPatch, bind_host: str
) -> None:
    assert _captured_url(monkeypatch, bind_host) == "http://localhost:8000/healthz"


@pytest.mark.parametrize("bind_host", ["127.0.0.1", "::1", "[::1]", "localhost"])
def test_healthcheck_loopback_bind_host_probes_localhost(
    monkeypatch: pytest.MonkeyPatch, bind_host: str
) -> None:
    assert _captured_url(monkeypatch, bind_host) == "http://localhost:8000/healthz"


def test_healthcheck_specific_ipv4_bind_host_probes_that_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = _captured_url(monkeypatch, "192.168.1.50")
    assert url == "http://192.168.1.50:8000/healthz"


@pytest.mark.parametrize("bind_host", ["2001:db8::1", "[2001:db8::1]"])
def test_healthcheck_specific_ipv6_bind_host_probes_bracketed_address(
    monkeypatch: pytest.MonkeyPatch, bind_host: str
) -> None:
    url = _captured_url(monkeypatch, bind_host)
    assert url == "http://[2001:db8::1]:8000/healthz"
