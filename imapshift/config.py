"""YAML configuration loading and preflight validation."""

from __future__ import annotations

import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Literal

import yaml
from pydantic import ValidationError

from imapshift.models import AppConfig

ResolvedBackend = Literal["local", "docker"]


class ConfigError(Exception):
    """Raised when configuration loading or validation fails."""


@dataclass(slots=True)
class ValidationReport:
    """Result of preflight configuration and binary checks."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    active_accounts: list[str] = field(default_factory=list)
    inactive_accounts: list[str] = field(default_factory=list)
    backend: ResolvedBackend | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def _format_validation_error(exc: ValidationError) -> str:
    lines: list[str] = ["Invalid configuration in YAML:"]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        msg = err.get("msg", "invalid value")
        lines.append(f"  - {loc}: {msg}")
    return "\n".join(lines)


def load_config(config_path: Path) -> AppConfig:
    """Parse and validate config.yaml into an AppConfig instance."""
    if not config_path.exists():
        raise ConfigError(f"Configuration file not found: {config_path}")
    if not config_path.is_file():
        raise ConfigError(f"Configuration path is not a file: {config_path}")

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed to read configuration file {config_path}: {exc}") from exc

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or "invalid YAML syntax"
        context = getattr(exc, "context", None)
        detail = f"{context}: {problem}" if context else str(problem)
        if mark is not None:
            raise ConfigError(
                f"YAML syntax error in {config_path} (line {mark.line + 1}, column {mark.column + 1}): {detail}"
            ) from exc
        raise ConfigError(f"YAML syntax error in {config_path}: {detail}") from exc

    if data is None:
        raise ConfigError(f"Configuration file {config_path} is empty")
    if not isinstance(data, dict):
        raise ConfigError(f"Configuration root in {config_path} must be a YAML mapping")

    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc)) from exc


def select_accounts(
    config: AppConfig,
    only_accounts: Iterable[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(active_accounts, inactive_accounts)`` filtered to ``only_accounts`` if provided."""
    if only_accounts is None:
        selected = list(config.accounts.keys())
    else:
        selected = []
        for email in only_accounts:
            if email not in config.accounts:
                raise ConfigError(f"Account not found in configuration: {email}")
            selected.append(email)

    active = [email for email in selected if config.accounts[email].active]
    inactive = [email for email in selected if not config.accounts[email].active]
    return active, inactive


def resolve_backend(
    config: AppConfig,
    *,
    imapsync_bin: str = "imapsync",
    docker_bin: str = "docker",
) -> ResolvedBackend | None:
    """Determine which imapsync execution backend ('local' or 'docker') is available."""
    mode = config.settings.backend
    if mode == "local":
        return "local" if shutil.which(imapsync_bin) is not None else None
    if mode == "docker":
        return "docker" if shutil.which(docker_bin) is not None else None

    if shutil.which(imapsync_bin) is not None:
        return "local"
    if shutil.which(docker_bin) is not None:
        return "docker"
    return None


def check_docker_ready(docker_bin: str, docker_image: str) -> str | None:
    """Verify the Docker daemon is accessible and the configured imapsync image exists locally."""
    try:
        proc = subprocess.run(
            [docker_bin, "image", "inspect", docker_image],
            shell=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Failed to run '{docker_bin}': {exc}"

    if proc.returncode == 0:
        return None

    stderr = (proc.stderr or "").strip()
    lowered = stderr.lower()
    if "permission denied" in lowered or "cannot connect to the docker daemon" in lowered:
        return f"Docker daemon is not accessible: {stderr}"
    return f"Docker image '{docker_image}' is not pulled locally. Run: docker pull {docker_image}"


def validate_runtime_requirements(
    config: AppConfig,
    only_accounts: Iterable[str] | None = None,
    require_imapsync: bool = True,
    imapsync_bin: str = "imapsync",
    docker_bin: str = "docker",
    check_docker: bool = True,
    config_path: Path | None = None,
) -> ValidationReport:
    """Validate backend availability (local imapsync or Docker), permissions, and TLS warnings."""
    report = ValidationReport()

    if config_path is not None and config_path.is_file():
        mode = stat.S_IMODE(config_path.stat().st_mode)
        if mode & 0o077:
            report.warnings.append(
                f"Configuration file '{config_path}' has permissions {oct(mode)}; "
                f"recommend restricting with 'chmod 600 {config_path}' because it contains passwords."
            )

    if require_imapsync:
        resolved = resolve_backend(config, imapsync_bin=imapsync_bin, docker_bin=docker_bin)
        report.backend = resolved
        if resolved is None:
            mode = config.settings.backend
            if mode == "local":
                report.errors.append(
                    f"Executable '{imapsync_bin}' was not found in PATH. Install imapsync or set backend: docker."
                )
            elif mode == "docker":
                report.errors.append(
                    f"Executable '{docker_bin}' was not found in PATH for backend: docker."
                )
            else:
                report.errors.append(
                    f"Neither '{imapsync_bin}' nor '{docker_bin}' was found in PATH. "
                    f"Install imapsync or Docker (with image '{config.settings.docker_image}')."
                )
        elif resolved == "docker" and check_docker:
            docker_err = check_docker_ready(docker_bin, config.settings.docker_image)
            if docker_err is not None:
                report.errors.append(docker_err)

    try:
        active, inactive = select_accounts(config, only_accounts=only_accounts)
    except ConfigError as exc:
        report.errors.append(str(exc))
        return report

    report.active_accounts = active
    report.inactive_accounts = inactive

    if inactive:
        report.warnings.append(
            f"{len(inactive)} disabled account(s) (active: false) will be skipped: {', '.join(inactive)}"
        )

    if not active:
        report.warnings.append("No active accounts selected for migration.")
        return report

    for email in active:
        account = config.accounts[email]
        for label, endpoint in (("source", account.source), ("destination", account.destination)):
            if endpoint.tls == "none":
                report.warnings.append(
                    f"[{email}] {label}: TLS is disabled (tls: none); credentials will not be encrypted"
                )
            elif not endpoint.verify_tls:
                report.warnings.append(
                    f"[{email}] {label}: TLS certificate verification is disabled (verify_tls: false)"
                )

    return report


def resolve_passwords(config: AppConfig, email: str) -> tuple[str, str]:
    """Return source and destination passwords for an account from configuration."""
    account = config.accounts[email]
    return (
        account.source.password.get_secret_value(),
        account.destination.password.get_secret_value(),
    )
