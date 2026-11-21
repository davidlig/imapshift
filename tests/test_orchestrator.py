"""Tests for parallel orchestration, controlled retries, and Ctrl+C interruption."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from imapshift.imapsync_runner import ExecutionOutcome, ImapsyncRunner
from imapshift.models import AccountConfig, AppConfig, EndpointConfig, GlobalConfig
from imapshift.orchestrator import MigrationOrchestrator
from imapshift.tracking import ConsoleReporter, SecretRedactor, StateStore


def _make_config(tmp_path: Path, *, continue_on_error: bool = True, retries: int = 2) -> AppConfig:
    accounts = {}
    for idx, email in enumerate(("a@example.com", "b@example.com", "c@example.com"), start=1):
        accounts[email] = AccountConfig(
            source=EndpointConfig(host="imap.src.com", password=f"src-pass-{idx}"),
            destination=EndpointConfig(host="imap.dst.com", password=f"dst-pass-{idx}"),
        )
    return AppConfig(
        settings=GlobalConfig(
            dry_run=False,
            workers=2,
            continue_on_error=continue_on_error,
            retries=retries,
            retry_delay=0.01,
            log_dir=tmp_path / "logs",
            state_file=tmp_path / ".imapshift" / "state.json",
        ),
        accounts=accounts,
    )


def test_orchestrator_retries_transient_errors_and_skips_retry_on_permanent(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, retries=2)

    attempts_by_email: dict[str, int] = {}
    lock = threading.Lock()

    class StubRunner(ImapsyncRunner):
        def run_once(self, email: str, account: AccountConfig, src_password: str, dst_password: str, log_file: Path, *, automap: bool, dry_run: bool, stop_event: threading.Event | None = None) -> ExecutionOutcome:  # type: ignore[override]
            with lock:
                count = attempts_by_email.get(email, 0) + 1
                attempts_by_email[email] = count

            if email == "a@example.com":
                # Succeed on 2nd attempt after 1 transient failure
                if count == 1:
                    return ExecutionOutcome(1, "timeout", permanent_failure=False, error_summary="timeout")
                return ExecutionOutcome(0, "ok", permanent_failure=False)
            if email == "b@example.com":
                # Permanent error: must NOT retry
                return ExecutionOutcome(1, "auth failed", permanent_failure=True, error_summary="auth failed")
            return ExecutionOutcome(0, "ok", permanent_failure=False)

    redactor = SecretRedactor()
    reporter = ConsoleReporter(console=Console(quiet=True), redactor=redactor)
    store = StateStore(cfg.settings.state_file)
    orchestrator = MigrationOrchestrator(
        runner=StubRunner(redactor=redactor),
        reporter=reporter,
        state_store=store,
    )

    summary = orchestrator.run(cfg, list(cfg.accounts.keys()), dry_run=False, workers=3)
    by_email = {item.email: item for item in summary.results}

    assert attempts_by_email["a@example.com"] == 2
    assert attempts_by_email["b@example.com"] == 1
    assert attempts_by_email["c@example.com"] == 1

    assert by_email["a@example.com"].status == "completed"
    assert by_email["b@example.com"].status == "failed"
    assert by_email["c@example.com"].status == "completed"
    assert summary.exit_code == 1
    assert store.get_retryable_accounts(list(cfg.accounts.keys())) == ["b@example.com"]


def test_orchestrator_stops_pending_accounts_when_continue_on_error_is_false(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, continue_on_error=False, retries=0)

    class FailingRunner(ImapsyncRunner):
        def run_once(self, email: str, account: AccountConfig, src_password: str, dst_password: str, log_file: Path, *, automap: bool, dry_run: bool, stop_event: threading.Event | None = None) -> ExecutionOutcome:  # type: ignore[override]
            if email == "a@example.com":
                return ExecutionOutcome(1, "auth failed", permanent_failure=True, error_summary="auth failed")
            return ExecutionOutcome(0, "ok", permanent_failure=False)

    redactor = SecretRedactor()
    reporter = ConsoleReporter(console=Console(quiet=True), redactor=redactor)
    store = StateStore(cfg.settings.state_file)
    orchestrator = MigrationOrchestrator(
        runner=FailingRunner(redactor=redactor),
        reporter=reporter,
        state_store=store,
    )

    summary = orchestrator.run(cfg, list(cfg.accounts.keys()), dry_run=False, workers=1)
    by_email = {item.email: item for item in summary.results}
    assert by_email["a@example.com"].status == "failed"
    assert by_email["b@example.com"].status == "skipped"
    assert by_email["c@example.com"].status == "skipped"


def test_orchestrator_handles_sigint_and_cleans_up_passfiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_config(tmp_path, retries=0)

    started_event = threading.Event()
    terminated_event = threading.Event()
    observed_passfiles: list[Path] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        observed_passfiles.append(Path(cmd[cmd.index("--passfile1") + 1]))
        observed_passfiles.append(Path(cmd[cmd.index("--passfile2") + 1]))
        proc = MagicMock()
        proc.poll.return_value = None

        def terminate() -> None:
            proc.poll.return_value = -15
            terminated_event.set()

        def communicate() -> tuple[str, None]:
            started_event.set()
            terminated_event.wait(timeout=5.0)
            return ("terminated", None)

        proc.terminate.side_effect = terminate
        proc.communicate.side_effect = communicate
        proc.returncode = -15
        return proc

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    redactor = SecretRedactor()
    runner = ImapsyncRunner(redactor=redactor)
    reporter = ConsoleReporter(console=Console(quiet=True), redactor=redactor)
    store = StateStore(cfg.settings.state_file)
    orchestrator = MigrationOrchestrator(runner=runner, reporter=reporter, state_store=store)

    def send_sigint() -> None:
        assert started_event.wait(timeout=3.0)
        time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGINT)

    trigger = threading.Thread(target=send_sigint, daemon=True)
    trigger.start()

    summary = orchestrator.run(cfg, ["a@example.com", "b@example.com"], dry_run=False, workers=1)
    trigger.join(timeout=2.0)

    assert summary.interrupted is True
    assert summary.exit_code == 130
    assert terminated_event.is_set()
    assert observed_passfiles
    for passfile in observed_passfiles:
        assert not passfile.exists()
        assert not passfile.parent.exists()
    assert "a@example.com" in store.get_retryable_accounts(["a@example.com", "b@example.com"])
