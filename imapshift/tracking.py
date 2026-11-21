"""Logging, secret redaction, persistent state tracking, and console output."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from imapshift.config import ValidationReport
from imapshift.models import (
    AccountConnectionResult,
    AccountRunResult,
    AccountStateRecord,
    AppConfig,
    EndpointCheckResult,
    RunSummary,
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SecretRedactor:
    """Thread-safe secret registry that masks sensitive values in logs and console output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register(self, secret: str | None) -> None:
        """Register a secret string for redaction."""
        if secret:
            with self._lock:
                self._secrets.add(secret)

    def redact(self, text: str) -> str:
        """Replace any registered secret in ``text`` with a fixed placeholder."""
        if not text:
            return text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        redacted = text
        for secret in secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "***REDACTED***")
        return redacted


def sanitize_account_filename(email: str) -> str:
    """Convert an email address into a filesystem-safe filename prefix."""
    safe = email.replace("@", "_at_")
    return _SAFE_NAME_RE.sub("_", safe).strip("._") or "account"


def prepare_account_log_path(log_dir: Path, email: str, run_id: str) -> Path:
    """Ensure the log directory exists and return a dedicated log path for one account."""
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"{sanitize_account_filename(email)}_{run_id}.log"


def append_account_diagnostic(log_path: Path, message: str, redactor: SecretRedactor) -> None:
    """Append a redacted diagnostic line to an account's log file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_msg = redactor.redact(message)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"[imapshift {timestamp}] {safe_msg}\n")


class StateStore:
    """Atomic JSON persistence for per-account migration state."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self._lock = threading.Lock()

    def load(self) -> dict[str, AccountStateRecord]:
        """Load persisted account states from disk."""
        with self._lock:
            if not self.state_path.is_file():
                return {}
            try:
                payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
            raw_accounts = payload.get("accounts")
            if not isinstance(raw_accounts, dict):
                return {}
            records: dict[str, AccountStateRecord] = {}
            for email, entry in raw_accounts.items():
                if isinstance(email, str) and isinstance(entry, dict):
                    records[email] = AccountStateRecord.from_dict(entry)
            return records

    def record_run(self, summary: RunSummary) -> None:
        """Persist outcomes of a real migration run atomically.

        Simulation runs (--dry-run) intentionally do not overwrite failed or
        interrupted records from a previous real migration.
        """
        if summary.dry_run:
            return

        with self._lock:
            existing: dict[str, AccountStateRecord] = {}
            if self.state_path.is_file():
                try:
                    raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                    raw_accounts = raw.get("accounts", {})
                    if isinstance(raw_accounts, dict):
                        for email, entry in raw_accounts.items():
                            if isinstance(email, str) and isinstance(entry, dict):
                                existing[email] = AccountStateRecord.from_dict(entry)
                except (OSError, json.JSONDecodeError):
                    existing = {}

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for item in summary.results:
                if item.status == "skipped":
                    continue
                existing[item.email] = AccountStateRecord(
                    status=item.status,
                    last_attempt_at=now_iso,
                    duration_seconds=item.duration_seconds,
                    attempts=item.attempts,
                    exit_code=item.exit_code,
                    log_file=str(item.log_file) if item.log_file else None,
                    error_summary=item.error_message,
                )

            payload = {
                "version": 1,
                "updated_at": now_iso,
                "accounts": {email: rec.to_dict() for email, rec in existing.items()},
            }
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp_path, self.state_path)

    def get_retryable_accounts(self, active_accounts: list[str]) -> list[str]:
        """Return active accounts whose last persisted real-run state is failed or interrupted."""
        records = self.load()
        return [
            email
            for email in active_accounts
            if email in records and records[email].status in ("failed", "interrupted")
        ]


class ConsoleReporter:
    """Formatted, secret-safe Rich console output for CLI and orchestrator events."""

    def __init__(self, console: Console | None = None, redactor: SecretRedactor | None = None) -> None:
        self.console = console or Console()
        self.redactor = redactor or SecretRedactor()
        self._print_lock = threading.Lock()

    def info(self, message: str) -> None:
        with self._print_lock:
            self.console.print(self.redactor.redact(message))

    def warning(self, message: str) -> None:
        safe = escape(self.redactor.redact(message))
        with self._print_lock:
            self.console.print(f"[yellow]WARNING:[/yellow] {safe}")

    def error(self, message: str) -> None:
        safe = escape(self.redactor.redact(message))
        with self._print_lock:
            self.console.print(f"[bold red]ERROR:[/bold red] {safe}")

    def print_accounts_table(
        self,
        config: AppConfig,
        state_records: dict[str, AccountStateRecord],
    ) -> None:
        table = Table(title="Configured Accounts", show_lines=False)
        table.add_column("Account", style="bold cyan", no_wrap=True)
        table.add_column("Active", no_wrap=True)
        table.add_column("Source", overflow="fold")
        table.add_column("Destination", overflow="fold")
        table.add_column("Last Real Run", no_wrap=True)

        for email, account in config.accounts.items():
            active_badge = "[green]yes[/green]" if account.active else "[dim]no[/dim]"
            src = f"{account.source.host}:{account.source.port} ({account.source.tls})"
            dst = f"{account.destination.host}:{account.destination.port} ({account.destination.tls})"
            rec = state_records.get(email)
            if rec is None:
                last_state = "[dim]never[/dim]"
            elif rec.status == "completed":
                last_state = f"[green]{rec.status}[/green]"
            elif rec.status in ("failed", "interrupted"):
                last_state = f"[red]{rec.status}[/red]"
            else:
                last_state = rec.status
            table.add_row(email, active_badge, src, dst, last_state)

        with self._print_lock:
            self.console.print(table)

    def print_validation_report(self, report: ValidationReport) -> None:
        for warn in report.warnings:
            self.warning(warn)
        for err in report.errors:
            self.error(err)
        if report.ok:
            backend_note = f" Backend: {report.backend}." if report.backend else ""
            self.info(
                f"[green]Configuration check passed.[/green] "
                f"Active accounts: {len(report.active_accounts)}, "
                f"Disabled: {len(report.inactive_accounts)}.{backend_note}"
            )

    @staticmethod
    def _format_endpoint_status(result: EndpointCheckResult) -> str:
        if result.ok:
            return f"[green]OK[/green] ({result.latency_ms:.0f}ms)"
        return "[bold red]FAIL[/bold red]"

    def print_connection_results(self, results: list[AccountConnectionResult]) -> None:
        table = Table(title="IMAP Connection Pre-Check", show_lines=False)
        table.add_column("Account", style="bold cyan", no_wrap=True)
        table.add_column("Source", no_wrap=True)
        table.add_column("Destination", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Details", overflow="fold")

        for item in results:
            errors: list[str] = []
            if not item.source.ok:
                errors.append(f"source: {self.redactor.redact(item.source.error or 'failed')}")
            if not item.destination.ok:
                errors.append(
                    f"destination: {self.redactor.redact(item.destination.error or 'failed')}"
                )
            status_text = "[green]ready[/green]" if item.ok else "[bold red]failed[/bold red]"
            details = escape("; ".join(errors)) if errors else "-"
            table.add_row(
                escape(item.email),
                self._format_endpoint_status(item.source),
                self._format_endpoint_status(item.destination),
                status_text,
                details,
            )

        with self._print_lock:
            self.console.print(table)

    def print_run_header(self, dry_run: bool, total_accounts: int, workers: int) -> None:
        mode = "[bold yellow]DRY-RUN (simulation)[/bold yellow]" if dry_run else "[bold green]REAL MIGRATION[/bold green]"
        self.info(f"Mode: {mode} | Accounts: {total_accounts} | Workers: {workers}")

    def print_account_started(self, email: str, attempt: int, max_attempts: int) -> None:
        suffix = f" (attempt {attempt}/{max_attempts})" if attempt > 1 else ""
        self.info(f"[cyan]START[/cyan] {escape(email)}{suffix}")

    def print_account_finished(self, result: AccountRunResult) -> None:
        duration = f"{result.duration_seconds:.1f}s"
        safe_email = escape(result.email)
        if result.status == "completed":
            self.info(f"[green]OK[/green]    {safe_email} ({duration}, attempts={result.attempts})")
        elif result.status == "interrupted":
            self.warning(f"INTERRUPTED {result.email} ({duration})")
        elif result.status == "skipped":
            self.warning(f"SKIPPED {result.email}: {result.error_message or 'aborted'}")
        else:
            detail = self.redactor.redact(result.error_message or f"exit code {result.exit_code}")
            self.error(f"FAIL  {result.email} ({duration}, attempts={result.attempts}): {detail}")

    def print_run_summary(self, summary: RunSummary) -> None:
        table = Table(title="Migration Summary", show_lines=False)
        table.add_column("Account", style="cyan", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Attempts", justify="right", no_wrap=True)
        table.add_column("Duration", justify="right", no_wrap=True)
        table.add_column("Log File", overflow="fold")

        status_styles = {
            "completed": "[green]completed[/green]",
            "failed": "[bold red]failed[/bold red]",
            "interrupted": "[yellow]interrupted[/yellow]",
            "skipped": "[dim]skipped[/dim]",
        }
        for item in summary.results:
            table.add_row(
                item.email,
                status_styles.get(item.status, item.status),
                str(item.attempts),
                f"{item.duration_seconds:.1f}s",
                str(item.log_file) if item.log_file else "-",
            )

        with self._print_lock:
            self.console.print()
            self.console.print(table)
            self.console.print(
                f"Totals: completed=[green]{summary.completed_count}[/green], "
                f"failed=[red]{summary.failed_count}[/red], "
                f"interrupted=[yellow]{summary.interrupted_count}[/yellow], "
                f"skipped={summary.skipped_count} | "
                f"Elapsed: {summary.total_duration_seconds:.1f}s"
            )
            if summary.failed_count > 0 or summary.interrupted_count > 0:
                self.console.print(
                    "[yellow]Hint:[/yellow] Run 'python main.py retry --real' to retry failed/interrupted accounts."
                )
