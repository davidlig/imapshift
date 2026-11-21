"""Tests for pre-flight IMAP connection and authentication checks."""

from __future__ import annotations

import imaplib
import ssl
from unittest.mock import MagicMock

import pytest

from imapshift.connectivity import check_accounts_connections, check_endpoint_connection
from imapshift.models import AccountConfig, AppConfig, EndpointConfig, GlobalConfig
from imapshift.tracking import SecretRedactor


def test_ssl_endpoint_verifies_tls_by_default_and_logs_in_and_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, object]] = []

    def fake_imap4_ssl(
        host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float
    ) -> MagicMock:
        client = MagicMock()
        created.append(
            {
                "host": host,
                "port": port,
                "verify_mode": ssl_context.verify_mode,
                "check_hostname": ssl_context.check_hostname,
                "timeout": timeout,
                "client": client,
            }
        )
        return client

    monkeypatch.setattr("imaplib.IMAP4_SSL", fake_imap4_ssl)

    endpoint = EndpointConfig(
        host="imap.source.com",
        port=993,
        user="info@example.com",
        password="secret-pw",
        tls="ssl",
        verify_tls=True,
    )
    res = check_endpoint_connection(
        "source", endpoint, "secret-pw", timeout=7.5, redactor=SecretRedactor()
    )

    assert res.ok is True
    assert len(created) == 1
    assert created[0]["host"] == "imap.source.com"
    assert created[0]["port"] == 993
    assert created[0]["verify_mode"] == ssl.CERT_REQUIRED
    assert created[0]["check_hostname"] is True
    assert created[0]["timeout"] == 7.5
    client: MagicMock = created[0]["client"]  # type: ignore[assignment]
    client.login.assert_called_once_with("info@example.com", "secret-pw")
    client.logout.assert_called_once()


def test_starttls_and_disabled_tls_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    clients: list[MagicMock] = []

    def fake_imap4(host: str, port: int, *, timeout: float) -> MagicMock:
        client = MagicMock()
        clients.append(client)
        return client

    monkeypatch.setattr("imaplib.IMAP4", fake_imap4)

    endpoint = EndpointConfig(
        host="mail.legacy.com",
        port=143,
        user="info@example.com",
        password="secret-pw",
        tls="starttls",
        verify_tls=False,
    )
    res = check_endpoint_connection(
        "source", endpoint, "secret-pw", timeout=5.0, redactor=SecretRedactor()
    )

    assert res.ok is True
    assert len(clients) == 1
    clients[0].starttls.assert_called_once()
    ssl_ctx = clients[0].starttls.call_args.kwargs["ssl_context"]
    assert ssl_ctx.check_hostname is False
    assert ssl_ctx.verify_mode == ssl.CERT_NONE
    clients[0].login.assert_called_once_with("info@example.com", "secret-pw")
    clients[0].logout.assert_called_once()


def test_plain_imap_none_skips_starttls(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr("imaplib.IMAP4", lambda *a, **kw: client)

    endpoint = EndpointConfig(
        host="imap.plain.local",
        port=143,
        user="info@example.com",
        password="secret-pw",
        tls="none",
    )
    res = check_endpoint_connection(
        "destination", endpoint, "secret-pw", timeout=5.0, redactor=SecretRedactor()
    )

    assert res.ok is True
    client.starttls.assert_not_called()
    client.login.assert_called_once_with("info@example.com", "secret-pw")
    client.logout.assert_called_once()


def test_connection_errors_redacts_passwords_and_still_logs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    client.login.side_effect = imaplib.IMAP4.error("NO [AUTHENTICATIONFAILED] secret-pw-123")
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda *a, **kw: client)

    redactor = SecretRedactor()
    endpoint = EndpointConfig(
        host="imap.source.com",
        user="info@example.com",
        password="secret-pw-123",
    )
    res = check_endpoint_connection(
        "source", endpoint, "secret-pw-123", timeout=5.0, redactor=redactor
    )

    assert res.ok is False
    assert res.error is not None
    assert "secret-pw-123" not in res.error
    assert "***REDACTED***" in res.error
    client.logout.assert_called_once()


def test_tls_and_timeout_errors_are_reported_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_ssl(*a: object, **kw: object) -> MagicMock:
        raise ssl.SSLError("certificate verify failed")

    monkeypatch.setattr("imaplib.IMAP4_SSL", raise_ssl)
    endpoint = EndpointConfig(host="imap.badcert.com", user="u@x.com", password="pw")
    res_ssl = check_endpoint_connection(
        "source", endpoint, "pw", timeout=5.0, redactor=SecretRedactor()
    )
    assert res_ssl.ok is False
    assert res_ssl.error is not None and "TLS error" in res_ssl.error

    def raise_timeout(*a: object, **kw: object) -> MagicMock:
        raise TimeoutError("timed out")

    monkeypatch.setattr("imaplib.IMAP4_SSL", raise_timeout)
    res_to = check_endpoint_connection(
        "destination", endpoint, "pw", timeout=5.0, redactor=SecretRedactor()
    )
    assert res_to.ok is False
    assert res_to.error == "Connection timed out"


def test_test_accounts_connections_preserves_order_and_tests_both_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_imap4_ssl(
        host: str, port: int, *, ssl_context: ssl.SSLContext, timeout: float
    ) -> MagicMock:
        client = MagicMock()
        if host == "bad-dst.com":
            client.login.side_effect = imaplib.IMAP4.error("Invalid credentials")
        return client

    monkeypatch.setattr("imaplib.IMAP4_SSL", fake_imap4_ssl)

    cfg = AppConfig(
        settings=GlobalConfig(workers=2, connect_timeout=5.0),
        accounts={
            "first@example.com": AccountConfig(
                source=EndpointConfig(host="ok-src.com", password="pw1"),
                destination=EndpointConfig(host="ok-dst.com", password="pw2"),
            ),
            "second@example.com": AccountConfig(
                source=EndpointConfig(host="ok-src.com", password="pw3"),
                destination=EndpointConfig(host="bad-dst.com", password="pw4"),
            ),
        },
    )

    results = check_accounts_connections(cfg, ["first@example.com", "second@example.com"])
    assert [item.email for item in results] == ["first@example.com", "second@example.com"]
    assert results[0].ok is True
    assert results[1].source.ok is True
    assert results[1].destination.ok is False
    assert results[1].ok is False
