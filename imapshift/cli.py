"""Command-line interface for imapshift."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from imapshift import __version__
from imapshift.config import (
    ConfigError,
    load_config,
    resolve_backend,
    select_accounts,
    validate_runtime_requirements,
)
from imapshift.connectivity import check_accounts_connections
from imapshift.imapsync_runner import ImapsyncRunner
from imapshift.models import AppConfig
from imapshift.orchestrator import MigrationOrchestrator
from imapshift.tracking import ConsoleReporter, SecretRedactor, StateStore


def _add_common_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    default_val = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--config",
        dest="sub_config" if suppress_defaults else "root_config",
        type=Path,
        default=default_val,
        help="Path to the YAML configuration file (default: config.yaml)",
    )


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1 or parsed > 32:
        raise argparse.ArgumentTypeError("workers must be between 1 and 32")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser for all imapshift subcommands."""
    parser = argparse.ArgumentParser(
        prog="imapshift",
        description="Parallel IMAP-to-IMAP mailbox migration tool powered by imapsync.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_options(parser, suppress_defaults=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List configured email accounts")
    _add_common_options(list_parser, suppress_defaults=True)

    check_parser = subparsers.add_parser(
        "check", help="Validate YAML configuration, permissions, and imapsync backend"
    )
    check_parser.add_argument(
        "--connect",
        action="store_true",
        help="Test live IMAP connection and authentication for all active accounts",
    )
    _add_common_options(check_parser, suppress_defaults=True)

    sync_parser = subparsers.add_parser("sync", help="Migrate all active accounts or a single account")
    sync_parser.add_argument(
        "account",
        nargs="?",
        default=None,
        help="Optional single account email address to migrate",
    )
    sync_mode = sync_parser.add_mutually_exclusive_group()
    sync_mode.add_argument("--dry-run", action="store_true", help="Simulate migration with imapsync --dry")
    sync_mode.add_argument("--real", action="store_true", help="Execute a real IMAP migration")
    sync_parser.add_argument(
        "--workers",
        type=_positive_int,
        default=None,
        help="Number of concurrent migration workers (overrides settings.workers)",
    )
    sync_parser.add_argument(
        "--skip-connection-test",
        action="store_true",
        help="Skip pre-flight IMAP connection and login verification",
    )
    _add_common_options(sync_parser, suppress_defaults=True)

    retry_parser = subparsers.add_parser(
        "retry", help="Retry only accounts that failed or were interrupted in previous runs"
    )
    retry_mode = retry_parser.add_mutually_exclusive_group()
    retry_mode.add_argument("--dry-run", action="store_true", help="Simulate retry with imapsync --dry")
    retry_mode.add_argument("--real", action="store_true", help="Execute real retry for failed accounts")
    retry_parser.add_argument(
        "--workers",
        type=_positive_int,
        default=None,
        help="Number of concurrent migration workers (overrides settings.workers)",
    )
    retry_parser.add_argument(
        "--skip-connection-test",
        action="store_true",
        help="Skip pre-flight IMAP connection and login verification",
    )
    _add_common_options(retry_parser, suppress_defaults=True)

    return parser


def resolve_dry_run(config: AppConfig, dry_run_flag: bool, real_flag: bool) -> bool:
    """Resolve execution mode safely so real migrations never start unintentionally."""
    if dry_run_flag:
        return True
    if real_flag:
        return False
    if config.settings.dry_run:
        return True
    raise ConfigError(
        "Refusing to start a real migration without explicit confirmation. "
        "Pass '--real' to execute or '--dry-run' to simulate."
    )


def _resolve_config_path(args: argparse.Namespace) -> Path:
    return getattr(args, "sub_config", None) or getattr(args, "root_config", None) or Path("config.yaml")


def _register_config_secrets(config: AppConfig, redactor: SecretRedactor) -> None:
    for account in config.accounts.values():
        redactor.register(account.source.password.get_secret_value())
        redactor.register(account.destination.password.get_secret_value())


def main(argv: Sequence[str] | None = None, *, runner: ImapsyncRunner | None = None) -> int:
    """CLI entrypoint returning an OS exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    redactor = SecretRedactor()
    reporter = ConsoleReporter(redactor=redactor)
    config_path = _resolve_config_path(args)

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        reporter.error(str(exc))
        return 2

    _register_config_secrets(config, redactor)
    state_store = StateStore(config.settings.state_file)

    if args.command == "list":
        records = state_store.load()
        reporter.print_accounts_table(config, records)
        return 0

    if args.command == "check":
        report = validate_runtime_requirements(
            config,
            require_imapsync=True,
            config_path=config_path,
        )
        reporter.print_validation_report(report)
        if not report.ok:
            return 1
        if args.connect and report.active_accounts:
            reporter.info(
                f"Testing IMAP connections for {len(report.active_accounts)} account(s)..."
            )
            conn_results = check_accounts_connections(
                config,
                report.active_accounts,
                redactor=redactor,
            )
            reporter.print_connection_results(conn_results)
            if any(not item.ok for item in conn_results):
                return 1
        return 0

    if args.command in ("sync", "retry"):
        try:
            dry_run = resolve_dry_run(config, bool(args.dry_run), bool(args.real))
        except ConfigError as exc:
            reporter.error(str(exc))
            return 2

        only_accounts: list[str] | None = None
        if args.command == "sync" and args.account is not None:
            only_accounts = [args.account]

        try:
            active_accounts, inactive_accounts = select_accounts(config, only_accounts=only_accounts)
        except ConfigError as exc:
            reporter.error(str(exc))
            return 2

        if args.command == "sync" and args.account is not None and not active_accounts:
            reporter.error(f"Account '{args.account}' is disabled (active: false).")
            return 2

        if args.command == "retry":
            target_accounts = state_store.get_retryable_accounts(active_accounts)
            if not target_accounts:
                reporter.info("[green]No failed or interrupted accounts pending retry.[/green]")
                return 0
        else:
            target_accounts = active_accounts
            if inactive_accounts:
                reporter.warning(
                    f"Skipping {len(inactive_accounts)} disabled account(s): {', '.join(inactive_accounts)}"
                )
            if not target_accounts:
                reporter.warning("No active accounts to migrate.")
                return 0

        report = validate_runtime_requirements(
            config,
            only_accounts=target_accounts,
            require_imapsync=(runner is None),
            config_path=config_path,
        )
        for warn in report.warnings:
            reporter.warning(warn)
        if not report.ok:
            for err in report.errors:
                reporter.error(err)
            return 1

        if not args.skip_connection_test:
            reporter.info(
                f"Testing IMAP connections for {len(target_accounts)} account(s)..."
            )
            conn_results = check_accounts_connections(
                config,
                target_accounts,
                workers=args.workers,
                redactor=redactor,
            )
            reporter.print_connection_results(conn_results)
            failed_accounts = [item.email for item in conn_results if not item.ok]
            if failed_accounts:
                reporter.error(
                    f"Connection pre-check failed for {len(failed_accounts)} account(s): "
                    f"{', '.join(failed_accounts)}. Aborting before copying."
                )
                return 1

        effective_runner = runner
        if effective_runner is None:
            resolved_backend = resolve_backend(config) or "local"
            effective_runner = ImapsyncRunner(
                redactor=redactor,
                backend=resolved_backend,
                docker_image=config.settings.docker_image,
            )
        orchestrator = MigrationOrchestrator(
            runner=effective_runner,
            reporter=reporter,
            state_store=state_store,
        )
        summary = orchestrator.run(
            config=config,
            accounts=target_accounts,
            dry_run=dry_run,
            workers=args.workers,
        )
        return summary.exit_code

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
