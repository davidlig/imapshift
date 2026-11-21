"""Pre-flight IMAP connection and authentication checks."""

from __future__ import annotations

import concurrent.futures
import imaplib
import socket
import ssl
import time
from typing import Literal

from imapshift.config import resolve_passwords
from imapshift.models import (
    AccountConnectionResult,
    AppConfig,
    EndpointCheckResult,
    EndpointConfig,
)
from imapshift.tracking import SecretRedactor


def _build_ssl_context(verify_tls: bool) -> ssl.SSLContext:
    """Create an SSLContext enforcing certificate verification unless disabled."""
    ctx = ssl.create_default_context()
    if not verify_tls:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _format_connection_error(exc: Exception, redactor: SecretRedactor) -> str:
    """Convert connection/authentication exceptions into concise, secret-safe messages."""
    if isinstance(exc, ssl.SSLError):
        detail = f"TLS error: {exc}"
    elif isinstance(exc, (TimeoutError, socket.timeout)):
        detail = "Connection timed out"
    elif isinstance(exc, socket.gaierror):
        detail = f"DNS resolution failed: {exc}"
    elif isinstance(exc, ConnectionRefusedError):
        detail = "Connection refused"
    elif isinstance(exc, imaplib.IMAP4.error):
        detail = f"IMAP error: {exc}"
    else:
        detail = str(exc) or type(exc).__name__
    return redactor.redact(detail)


def check_endpoint_connection(
    role: Literal["source", "destination"],
    endpoint: EndpointConfig,
    password: str,
    *,
    timeout: float,
    redactor: SecretRedactor,
) -> EndpointCheckResult:
    """Verify TCP, TLS, and IMAP LOGIN/LOGOUT against a single server endpoint."""
    redactor.register(password)
    started = time.monotonic()
    client: imaplib.IMAP4 | None = None

    try:
        if endpoint.tls == "ssl":
            ctx = _build_ssl_context(endpoint.verify_tls)
            client = imaplib.IMAP4_SSL(
                endpoint.host,
                endpoint.port,
                ssl_context=ctx,
                timeout=timeout,
            )
        elif endpoint.tls == "starttls":
            ctx = _build_ssl_context(endpoint.verify_tls)
            client = imaplib.IMAP4(endpoint.host, endpoint.port, timeout=timeout)
            client.starttls(ssl_context=ctx)
        else:
            client = imaplib.IMAP4(endpoint.host, endpoint.port, timeout=timeout)

        client.login(endpoint.user or "", password)
        latency_ms = (time.monotonic() - started) * 1000.0
        return EndpointCheckResult(
            role=role,
            host=endpoint.host,
            port=endpoint.port,
            tls=endpoint.tls,
            ok=True,
            latency_ms=latency_ms,
        )
    except Exception as exc:
        latency_ms = (time.monotonic() - started) * 1000.0
        return EndpointCheckResult(
            role=role,
            host=endpoint.host,
            port=endpoint.port,
            tls=endpoint.tls,
            ok=False,
            latency_ms=latency_ms,
            error=_format_connection_error(exc, redactor),
        )
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def check_account_connection(
    config: AppConfig,
    email: str,
    *,
    redactor: SecretRedactor,
) -> AccountConnectionResult:
    """Test both source and destination IMAP endpoints for a single account."""
    account = config.accounts[email]
    src_password, dst_password = resolve_passwords(config, email)
    timeout = config.settings.connect_timeout

    source_res = check_endpoint_connection(
        "source",
        account.source,
        src_password,
        timeout=timeout,
        redactor=redactor,
    )
    dest_res = check_endpoint_connection(
        "destination",
        account.destination,
        dst_password,
        timeout=timeout,
        redactor=redactor,
    )
    return AccountConnectionResult(email=email, source=source_res, destination=dest_res)


def check_accounts_connections(
    config: AppConfig,
    accounts: list[str],
    *,
    workers: int | None = None,
    redactor: SecretRedactor | None = None,
) -> list[AccountConnectionResult]:
    """Run pre-flight connection checks in parallel and return results in input order."""
    if not accounts:
        return []

    effective_redactor = redactor or SecretRedactor()
    max_workers = min(
        max(1, workers if workers is not None else config.settings.workers),
        len(accounts),
    )

    results_by_email: dict[str, AccountConnectionResult] = {}
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="imapshift-check",
    ) as executor:
        future_to_email = {
            executor.submit(
                check_account_connection,
                config,
                email,
                redactor=effective_redactor,
            ): email
            for email in accounts
        }
        for future in concurrent.futures.as_completed(future_to_email):
            email = future_to_email[future]
            results_by_email[email] = future.result()

    return [results_by_email[email] for email in accounts]
