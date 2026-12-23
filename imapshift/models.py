"""Data models for configuration, execution results, and persistent state."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

TlsMode = Literal["ssl", "starttls", "none"]
BackendMode = Literal["auto", "local", "docker"]
AccountStatus = Literal["completed", "failed", "interrupted", "skipped"]

_EMAIL_KEY_RE = re.compile(r"^[^@\s/\\]+@[^@\s/\\]+\.[^@\s/\\]+$")


class EndpointConfig(BaseModel):
    """IMAP server connection settings for either source or destination."""

    model_config = ConfigDict(extra="forbid")

    host: str
    port: int = Field(default=993, ge=1, le=65535)
    user: str | None = None
    password: SecretStr
    tls: TlsMode = "ssl"
    verify_tls: bool = True

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("host must be a non-empty hostname or IP without whitespace")
        return cleaned

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("user cannot be empty when provided")
        return cleaned

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if not secret:
            raise ValueError("password cannot be empty")
        if "\r" in secret or "\n" in secret:
            raise ValueError("password cannot contain newline characters")
        return value


class AccountConfig(BaseModel):
    """Configuration for a single email account migration."""

    model_config = ConfigDict(extra="forbid")

    active: bool = True
    source: EndpointConfig
    destination: EndpointConfig
    automap: bool | None = None
    exclude_folders: list[str] = Field(default_factory=list)

    @field_validator("exclude_folders")
    @classmethod
    def _validate_excluded_folders(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            folder = item.strip()
            if not folder:
                raise ValueError("exclude_folders cannot contain empty folder names")
            cleaned.append(folder)
        return cleaned


class GlobalConfig(BaseModel):
    """Global execution defaults shared across accounts."""

    model_config = ConfigDict(extra="forbid")

    dry_run: bool = True
    workers: int = Field(default=3, ge=1, le=32)
    continue_on_error: bool = True
    automap: bool = True
    backend: BackendMode = "auto"
    docker_image: str = "gilleslamiral/imapsync"
    connect_timeout: float = Field(default=10.0, ge=1.0, le=120.0)
    retries: int = Field(default=2, ge=0, le=10)
    retry_delay: float = Field(default=5.0, ge=0.0, le=300.0)
    log_dir: Path = Path("logs")
    state_file: Path = Path(".imapshift/state.json")

    @field_validator("docker_image")
    @classmethod
    def _validate_docker_image(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or cleaned.startswith("-") or any(ch.isspace() for ch in cleaned):
            raise ValueError(
                "docker_image must be a non-empty image reference without whitespace or leading '-'"
            )
        return cleaned


class AppConfig(BaseModel):
    """Top-level configuration parsed from config.yaml."""

    model_config = ConfigDict(extra="forbid")

    settings: GlobalConfig = Field(default_factory=GlobalConfig)
    accounts: dict[str, AccountConfig]

    @field_validator("accounts")
    @classmethod
    def _validate_accounts(cls, value: dict[str, AccountConfig]) -> dict[str, AccountConfig]:
        if not value:
            raise ValueError("accounts must define at least one email account")
        normalized: dict[str, AccountConfig] = {}
        for raw_email, account in value.items():
            email = raw_email.strip()
            if not _EMAIL_KEY_RE.match(email):
                raise ValueError(f"invalid account email key: {raw_email!r}")
            if email in normalized:
                raise ValueError(f"duplicate account email key: {email!r}")
            normalized[email] = account
        return normalized

    @model_validator(mode="after")
    def _apply_default_usernames(self) -> AppConfig:
        for email, account in self.accounts.items():
            if account.source.user is None:
                account.source.user = email
            if account.destination.user is None:
                account.destination.user = email
        return self

    def effective_automap(self, email: str) -> bool:
        """Return whether automap should be enabled for the given account."""
        account = self.accounts[email]
        if account.automap is not None:
            return account.automap
        return self.settings.automap


@dataclass(slots=True)
class EndpointCheckResult:
    """Result of a pre-flight IMAP connection and authentication check."""

    role: Literal["source", "destination"]
    host: str
    port: int
    tls: TlsMode
    ok: bool
    latency_ms: float
    error: str | None = None


@dataclass(slots=True)
class AccountConnectionResult:
    """Aggregated pre-flight connection check for source and destination endpoints."""

    email: str
    source: EndpointCheckResult
    destination: EndpointCheckResult

    @property
    def ok(self) -> bool:
        return self.source.ok and self.destination.ok


@dataclass(slots=True)
class AccountRunResult:
    """Execution outcome for a single account."""

    email: str
    status: AccountStatus
    duration_seconds: float
    attempts: int
    exit_code: int | None
    log_file: Path | None
    dry_run: bool
    error_message: str | None = None
    permanent_failure: bool = False


@dataclass(slots=True)
class RunSummary:
    """Aggregated outcome for a migration batch."""

    dry_run: bool
    interrupted: bool
    total_duration_seconds: float
    results: list[AccountRunResult] = field(default_factory=list)

    @property
    def completed_count(self) -> int:
        return sum(1 for item in self.results if item.status == "completed")

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.results if item.status == "failed")

    @property
    def interrupted_count(self) -> int:
        return sum(1 for item in self.results if item.status == "interrupted")

    @property
    def skipped_count(self) -> int:
        return sum(1 for item in self.results if item.status == "skipped")

    @property
    def exit_code(self) -> int:
        if self.interrupted:
            return 130
        if self.failed_count > 0:
            return 1
        return 0


@dataclass(slots=True)
class AccountStateRecord:
    """Persisted state entry for an account from the latest real run."""

    status: AccountStatus
    last_attempt_at: str
    duration_seconds: float
    attempts: int
    exit_code: int | None
    log_file: str | None = None
    error_summary: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "last_attempt_at": self.last_attempt_at,
            "duration_seconds": round(self.duration_seconds, 3),
            "attempts": self.attempts,
            "exit_code": self.exit_code,
            "log_file": self.log_file,
            "error_summary": self.error_summary,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountStateRecord:
        status = str(data.get("status", "failed"))
        if status not in ("completed", "failed", "interrupted", "skipped"):
            status = "failed"
        # A damaged metric must not hide the retry status of any account.
        try:
            duration = float(data.get("duration_seconds", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            duration = 0.0
        try:
            attempts = int(data.get("attempts", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            attempts = 0
        return cls(
            status=status,  # type: ignore[arg-type]
            last_attempt_at=str(data.get("last_attempt_at", "")),
            duration_seconds=duration,
            attempts=attempts,
            exit_code=data["exit_code"] if isinstance(data.get("exit_code"), int) else None,
            log_file=str(data["log_file"]) if data.get("log_file") else None,
            error_summary=str(data["error_summary"]) if data.get("error_summary") else None,
        )
