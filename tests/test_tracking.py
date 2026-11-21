"""Tests for secret redaction, StateStore persistence, and retry selection."""

from __future__ import annotations

from pathlib import Path

from imapshift.models import AccountRunResult, RunSummary
from imapshift.tracking import SecretRedactor, StateStore, sanitize_account_filename


def test_secret_redactor_masks_registered_secrets() -> None:
    redactor = SecretRedactor()
    redactor.register("short")
    redactor.register("short-longer-secret")

    masked = redactor.redact("failed using short-longer-secret and short")
    assert "short" not in masked
    assert masked == "failed using ***REDACTED*** and ***REDACTED***"


def test_sanitize_account_filename() -> None:
    assert sanitize_account_filename("info@example.com") == "info_at_example.com"
    assert "/" not in sanitize_account_filename("../bad@example.com")


def test_state_store_persists_real_runs_and_preserves_across_dry_run(tmp_path: Path) -> None:
    state_path = tmp_path / ".imapshift" / "estado.json"
    store = StateStore(state_path)

    real_summary = RunSummary(
        dry_run=False,
        interrupted=False,
        total_duration_seconds=4.2,
        results=[
            AccountRunResult(
                email="ok@example.com",
                status="completed",
                duration_seconds=1.5,
                attempts=1,
                exit_code=0,
                log_file=tmp_path / "ok.log",
                dry_run=False,
            ),
            AccountRunResult(
                email="fail@example.com",
                status="failed",
                duration_seconds=2.7,
                attempts=3,
                exit_code=1,
                log_file=tmp_path / "fail.log",
                dry_run=False,
                error_message="Connection timeout",
            ),
        ],
    )
    store.record_run(real_summary)

    assert store.get_retryable_accounts(["ok@example.com", "fail@example.com"]) == ["fail@example.com"]

    # Dry-run must NOT overwrite real failure state.
    dry_summary = RunSummary(
        dry_run=True,
        interrupted=False,
        total_duration_seconds=0.5,
        results=[
            AccountRunResult(
                email="fail@example.com",
                status="completed",
                duration_seconds=0.5,
                attempts=1,
                exit_code=0,
                log_file=tmp_path / "dry.log",
                dry_run=True,
            )
        ],
    )
    store.record_run(dry_summary)
    assert store.get_retryable_accounts(["ok@example.com", "fail@example.com"]) == ["fail@example.com"]

    # Subsequent real retry success updates only retried account and keeps ok@example.com completed.
    retry_summary = RunSummary(
        dry_run=False,
        interrupted=False,
        total_duration_seconds=1.0,
        results=[
            AccountRunResult(
                email="fail@example.com",
                status="completed",
                duration_seconds=1.0,
                attempts=1,
                exit_code=0,
                log_file=tmp_path / "retry.log",
                dry_run=False,
            )
        ],
    )
    store.record_run(retry_summary)
    records = store.load()
    assert records["ok@example.com"].status == "completed"
    assert records["fail@example.com"].status == "completed"
    assert store.get_retryable_accounts(["ok@example.com", "fail@example.com"]) == []
