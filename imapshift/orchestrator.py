"""Parallel migration orchestrator with controlled retries and Ctrl+C handling."""

from __future__ import annotations

import concurrent.futures
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from imapshift.config import resolve_passwords
from imapshift.imapsync_runner import ImapsyncRunner
from imapshift.models import AccountRunResult, AppConfig, RunSummary
from imapshift.tracking import (
    ConsoleReporter,
    StateStore,
    prepare_account_log_path,
)


class MigrationOrchestrator:
    """Coordinates parallel account migrations, retries, state updates, and shutdown."""

    def __init__(
        self,
        runner: ImapsyncRunner,
        reporter: ConsoleReporter,
        state_store: StateStore,
        sleep_fn: Callable[[float], bool] | None = None,
    ) -> None:
        self.runner = runner
        self.reporter = reporter
        self.state_store = state_store
        self._sleep_fn = sleep_fn

    def _wait_for_retry(self, stop_event: threading.Event, delay_seconds: float) -> bool:
        """Sleep up to ``delay_seconds``; return True if interrupted by stop_event."""
        if delay_seconds <= 0:
            return stop_event.is_set()
        if self._sleep_fn is not None:
            return self._sleep_fn(delay_seconds)
        return stop_event.wait(timeout=delay_seconds)

    def _run_account(
        self,
        config: AppConfig,
        email: str,
        run_id: str,
        *,
        dry_run: bool,
        stop_event: threading.Event,
        abort_new_event: threading.Event,
    ) -> AccountRunResult:
        if stop_event.is_set():
            return AccountRunResult(
                email=email,
                status="interrupted",
                duration_seconds=0.0,
                attempts=0,
                exit_code=130,
                log_file=None,
                dry_run=dry_run,
                error_message="Interrupted before start",
            )

        if abort_new_event.is_set():
            return AccountRunResult(
                email=email,
                status="skipped",
                duration_seconds=0.0,
                attempts=0,
                exit_code=None,
                log_file=None,
                dry_run=dry_run,
                error_message="Skipped after previous failure (continue_on_error=false)",
            )

        account = config.accounts[email]
        log_file: Path = prepare_account_log_path(
            config.settings.log_dir, email, run_id
        )

        try:
            src_password, dst_password = resolve_passwords(config, email)
        except Exception as exc:
            result = AccountRunResult(
                email=email,
                status="failed",
                duration_seconds=0.0,
                attempts=0,
                exit_code=1,
                log_file=log_file,
                dry_run=dry_run,
                error_message=str(exc),
                permanent_failure=True,
            )
            self.reporter.print_account_finished(result)
            if not config.settings.continue_on_error:
                abort_new_event.set()
            return result

        self.reporter.redactor.register(src_password)
        self.reporter.redactor.register(dst_password)

        max_attempts = 1 + config.settings.retries
        base_delay = config.settings.retry_delay
        automap = config.effective_automap(email)

        started_at = time.monotonic()
        attempts = 0
        last_exit_code: int | None = None
        last_error: str | None = None
        permanent = False

        for attempt in range(1, max_attempts + 1):
            if stop_event.is_set():
                duration = time.monotonic() - started_at
                result = AccountRunResult(
                    email=email,
                    status="interrupted",
                    duration_seconds=duration,
                    attempts=attempts,
                    exit_code=130,
                    log_file=log_file,
                    dry_run=dry_run,
                    error_message="Interrupted by user",
                )
                self.reporter.print_account_finished(result)
                return result

            attempts = attempt
            self.reporter.print_account_started(email, attempt, max_attempts)
            outcome = self.runner.run_once(
                email=email,
                account=account,
                src_password=src_password,
                dst_password=dst_password,
                log_file=log_file,
                automap=automap,
                dry_run=dry_run,
                stop_event=stop_event,
            )
            last_exit_code = outcome.exit_code
            last_error = outcome.error_summary
            permanent = outcome.permanent_failure

            if outcome.interrupted or stop_event.is_set():
                duration = time.monotonic() - started_at
                result = AccountRunResult(
                    email=email,
                    status="interrupted",
                    duration_seconds=duration,
                    attempts=attempts,
                    exit_code=130,
                    log_file=log_file,
                    dry_run=dry_run,
                    error_message=outcome.error_summary or "Interrupted by user",
                )
                self.reporter.print_account_finished(result)
                return result

            if outcome.exit_code == 0:
                duration = time.monotonic() - started_at
                result = AccountRunResult(
                    email=email,
                    status="completed",
                    duration_seconds=duration,
                    attempts=attempts,
                    exit_code=0,
                    log_file=log_file,
                    dry_run=dry_run,
                )
                self.reporter.print_account_finished(result)
                return result

            if outcome.permanent_failure or attempt >= max_attempts:
                break

            delay = base_delay * (2 ** (attempt - 1))
            self.reporter.warning(
                f"[{email}] Transient error (attempt {attempt}/{max_attempts}); "
                f"retrying in {delay:.1f}s: {outcome.error_summary or 'unknown error'}"
            )
            if self._wait_for_retry(stop_event, delay):
                duration = time.monotonic() - started_at
                result = AccountRunResult(
                    email=email,
                    status="interrupted",
                    duration_seconds=duration,
                    attempts=attempts,
                    exit_code=130,
                    log_file=log_file,
                    dry_run=dry_run,
                    error_message="Interrupted during retry backoff",
                )
                self.reporter.print_account_finished(result)
                return result

        duration = time.monotonic() - started_at
        if not config.settings.continue_on_error:
            abort_new_event.set()

        result = AccountRunResult(
            email=email,
            status="failed",
            duration_seconds=duration,
            attempts=attempts,
            exit_code=last_exit_code,
            log_file=log_file,
            dry_run=dry_run,
            error_message=last_error,
            permanent_failure=permanent,
        )
        self.reporter.print_account_finished(result)
        return result

    def run(
        self,
        config: AppConfig,
        accounts: list[str],
        *,
        dry_run: bool,
        workers: int | None = None,
    ) -> RunSummary:
        """Execute migrations for ``accounts`` in parallel and persist real-run state."""
        if not accounts:
            return RunSummary(
                dry_run=dry_run,
                interrupted=False,
                total_duration_seconds=0.0,
                results=[],
            )

        effective_workers = min(
            max(1, workers if workers is not None else config.settings.workers),
            len(accounts),
        )
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.runner.registry.reset()
        self.reporter.print_run_header(dry_run, len(accounts), effective_workers)

        stop_event = threading.Event()
        abort_new_event = threading.Event()

        def _handle_signal(signum: int, frame: object) -> None:  # noqa: ARG001
            stop_event.set()

        prev_sigint = None
        prev_sigterm = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
            installed_signals = True

        batch_start = time.monotonic()
        results_by_email: dict[str, AccountRunResult] = {}
        termination_sent = False

        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=effective_workers,
                thread_name_prefix="imapshift-worker",
            ) as executor:
                future_to_email = {
                    executor.submit(
                        self._run_account,
                        config,
                        email,
                        run_id,
                        dry_run=dry_run,
                        stop_event=stop_event,
                        abort_new_event=abort_new_event,
                    ): email
                    for email in accounts
                }

                pending = set(future_to_email.keys())
                while pending:
                    done, pending = concurrent.futures.wait(
                        pending,
                        timeout=0.2,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for future in done:
                        email = future_to_email[future]
                        results_by_email[email] = future.result()

                    if stop_event.is_set() and not termination_sent:
                        termination_sent = True
                        self.reporter.warning(
                            "Cancellation requested (Ctrl+C). Terminating active imapsync processes..."
                        )
                        for future in list(pending):
                            if future.cancel():
                                email = future_to_email[future]
                                pending.discard(future)
                                results_by_email[email] = AccountRunResult(
                                    email=email,
                                    status="interrupted",
                                    duration_seconds=0.0,
                                    attempts=0,
                                    exit_code=130,
                                    log_file=None,
                                    dry_run=dry_run,
                                    error_message="Interrupted before start",
                                )
                        self.runner.registry.terminate_all()
        finally:
            if installed_signals:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)

        ordered_results = [results_by_email[email] for email in accounts if email in results_by_email]
        summary = RunSummary(
            dry_run=dry_run,
            interrupted=stop_event.is_set(),
            total_duration_seconds=time.monotonic() - batch_start,
            results=ordered_results,
        )
        self.state_store.record_run(summary)
        self.reporter.print_run_summary(summary)
        return summary
