"""Secure imapsync command builder, temporary passfiles, and subprocess runner."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from imapshift.models import AccountConfig, EndpointConfig
from imapshift.tracking import SecretRedactor, append_account_diagnostic

_PERMANENT_ERROR_PATTERNS = (
    "authentication failed",
    "auth failed",
    "invalid credentials",
    "login failed",
    "err login",
    "bad username or password",
    "could not login",
    "[authenticationfailed]",
    "certificate verify failed",
    "unable to get local issuer certificate",
    "self signed certificate",
    "hostname mismatch",
    "unknown option",
)


class RunnerSecurityError(Exception):
    """Raised when credentials or command parameters violate safety constraints."""


@dataclass(slots=True)
class ExecutionOutcome:
    """Low-level result of a single imapsync invocation."""

    exit_code: int
    output: str
    permanent_failure: bool
    error_summary: str | None = None
    interrupted: bool = False


class ProcessRegistry:
    """Thread-safe tracker for active imapsync child processes and Docker containers."""

    def __init__(self, docker_bin: str = "docker") -> None:
        self._lock = threading.Lock()
        self._procs: dict[subprocess.Popen[str], str | None] = {}
        self._closed = False
        self.docker_bin = docker_bin

    def reset(self) -> None:
        """Re-open the registry at the start of a new orchestration run."""
        with self._lock:
            self._closed = False

    def register(self, proc: subprocess.Popen[str], container_name: str | None = None) -> bool:
        """Register an active child process, returning False if shutdown already started."""
        with self._lock:
            if self._closed:
                return False
            self._procs[proc] = container_name
            return True

    def unregister(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._procs.pop(proc, None)

    def remove_container(self, container_name: str | None) -> None:
        """Best-effort removal of a named Docker container."""
        if not container_name:
            return
        try:
            subprocess.run(
                [self.docker_bin, "rm", "-f", container_name],
                shell=False,
                capture_output=True,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError):
            pass

    def terminate_processes(
        self,
        entries: list[tuple[subprocess.Popen[str], str | None]],
        grace_seconds: float = 3.0,
    ) -> None:
        """Send SIGTERM to processes, escalating to SIGKILL / docker rm -f if needed."""
        for proc, _ in entries:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

        for proc, container_name in entries:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=grace_seconds)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass

            self.remove_container(container_name)

    def terminate_all(self, grace_seconds: float = 3.0) -> None:
        """Close registration and terminate all active child processes."""
        with self._lock:
            self._closed = True
            snapshot = list(self._procs.items())

        self.terminate_processes(snapshot, grace_seconds=grace_seconds)


class PassfilePair:
    """Context manager creating 0600 temporary credential files and guaranteeing cleanup."""

    def __init__(self, src_password: str, dst_password: str) -> None:
        if any(ch in src_password for ch in ("\r", "\n")) or any(
            ch in dst_password for ch in ("\r", "\n")
        ):
            raise RunnerSecurityError(
                "IMAP passwords must not contain newline characters when passed via passfiles"
            )
        self._src_password = src_password
        self._dst_password = dst_password
        self._temp_dir: Path | None = None
        self.src_passfile: Path | None = None
        self.dst_passfile: Path | None = None

    @staticmethod
    def _write_secret_file(path: Path, secret: str) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, secret.encode("utf-8"))
        finally:
            os.close(fd)

    @staticmethod
    def _wipe_file(path: Path | None) -> None:
        if path is None or not path.exists():
            return
        try:
            size = path.stat().st_size
            with path.open("r+b") as handle:
                handle.write(b"\x00" * size)
                handle.flush()
        except OSError:
            pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> PassfilePair:
        temp_dir = Path(tempfile.mkdtemp(prefix="imapshift_"))
        os.chmod(temp_dir, 0o700)
        self._temp_dir = temp_dir
        self.src_passfile = temp_dir / "origin.pass"
        self.dst_passfile = temp_dir / "dest.pass"
        try:
            self._write_secret_file(self.src_passfile, self._src_password)
            self._write_secret_file(self.dst_passfile, self._dst_password)
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self._wipe_file(self.src_passfile)
        self._wipe_file(self.dst_passfile)
        if self._temp_dir is not None:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            self._temp_dir = None


def _append_endpoint_args(
    cmd: list[str],
    side: Literal["1", "2"],
    endpoint: EndpointConfig,
    passfile: Path,
) -> None:
    """Append host, port, user, passfile, and TLS flags for side 1 or 2."""
    cmd.extend(
        [
            f"--host{side}",
            endpoint.host,
            f"--port{side}",
            str(endpoint.port),
            f"--user{side}",
            endpoint.user or "",
            f"--passfile{side}",
            str(passfile),
        ]
    )

    if endpoint.tls == "ssl":
        verify_value = "1" if endpoint.verify_tls else "0"
        cmd.extend([f"--ssl{side}", f"--sslargs{side}", f"SSL_verify_mode={verify_value}"])
    elif endpoint.tls == "starttls":
        verify_value = "1" if endpoint.verify_tls else "0"
        cmd.extend([f"--tls{side}", f"--sslargs{side}", f"SSL_verify_mode={verify_value}"])
    else:
        cmd.extend([f"--nossl{side}", f"--notls{side}"])


def build_imapsync_command(
    account: AccountConfig,
    src_passfile: Path,
    dst_passfile: Path,
    log_file: Path,
    *,
    automap: bool,
    dry_run: bool,
    imapsync_bin: str = "imapsync",
) -> list[str]:
    """Build a safe imapsync argument vector without passwords or destructive flags."""
    cmd: list[str] = [imapsync_bin]
    _append_endpoint_args(cmd, "1", account.source, src_passfile)
    _append_endpoint_args(cmd, "2", account.destination, dst_passfile)

    # Preserve delivery dates, use UIDs for repeatable syncs, and never delete source messages.
    cmd.extend(["--syncinternaldates", "--useuid"])

    if automap:
        cmd.append("--automap")

    for folder in account.exclude_folders:
        cmd.extend(["--exclude", folder])

    cmd.extend(["--logfile", str(log_file)])

    if dry_run:
        cmd.append("--dry")

    return cmd


def build_docker_imapsync_command(
    account: AccountConfig,
    src_passfile: Path,
    dst_passfile: Path,
    log_file: Path,
    *,
    automap: bool,
    dry_run: bool,
    docker_image: str,
    container_name: str,
    docker_bin: str = "docker",
) -> list[str]:
    """Build a Docker-wrapped imapsync command mounting passfiles read-only and log_dir."""
    container_pass_dir = Path("/run/imapshift/pass")
    container_log_dir = Path("/run/imapshift/logs")

    cmd: list[str] = [
        docker_bin,
        "run",
        "--rm",
        "--init",
        "--name",
        container_name,
        "--network",
        "host",
        "-w",
        "/tmp",
    ]
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        cmd.extend(["-u", f"{os.getuid()}:{os.getgid()}"])

    cmd.extend(
        [
            "-v",
            f"{src_passfile.parent.resolve()}:{container_pass_dir}:ro",
            "-v",
            f"{log_file.parent.resolve()}:{container_log_dir}",
            docker_image,
        ]
    )
    cmd.extend(
        build_imapsync_command(
            account=account,
            src_passfile=container_pass_dir / src_passfile.name,
            dst_passfile=container_pass_dir / dst_passfile.name,
            log_file=container_log_dir / log_file.name,
            automap=automap,
            dry_run=dry_run,
            imapsync_bin="imapsync",
        )
    )
    return cmd


def classify_failure(
    exit_code: int,
    output: str,
    redactor: SecretRedactor,
) -> tuple[bool, str]:
    """Classify an imapsync failure as permanent or transient and extract a redacted summary."""
    lowered = output.lower()
    is_permanent = exit_code == 64 or any(pat in lowered for pat in _PERMANENT_ERROR_PATTERNS)

    meaningful_lines = [line.strip() for line in output.splitlines() if line.strip()]
    tail = meaningful_lines[-1] if meaningful_lines else f"imapsync exited with code {exit_code}"
    if len(tail) > 220:
        tail = tail[:217] + "..."
    return is_permanent, redactor.redact(tail)


class ImapsyncRunner:
    """Executes imapsync safely for a single account using local binary or Docker."""

    def __init__(
        self,
        redactor: SecretRedactor | None = None,
        registry: ProcessRegistry | None = None,
        imapsync_bin: str = "imapsync",
        backend: Literal["local", "docker"] = "local",
        docker_image: str = "gilleslamiral/imapsync",
        docker_bin: str = "docker",
    ) -> None:
        self.redactor = redactor or SecretRedactor()
        self.registry = registry or ProcessRegistry(docker_bin=docker_bin)
        self.imapsync_bin = imapsync_bin
        self.backend = backend
        self.docker_image = docker_image
        self.docker_bin = docker_bin

    def run_once(
        self,
        email: str,
        account: AccountConfig,
        src_password: str,
        dst_password: str,
        log_file: Path,
        *,
        automap: bool,
        dry_run: bool,
        stop_event: threading.Event | None = None,
    ) -> ExecutionOutcome:
        """Run a single imapsync attempt with secure temporary passfiles."""
        self.redactor.register(src_password)
        self.redactor.register(dst_password)

        if stop_event is not None and stop_event.is_set():
            return ExecutionOutcome(
                exit_code=130,
                output="",
                permanent_failure=True,
                error_summary="Interrupted before launch",
                interrupted=True,
            )

        with PassfilePair(src_password, dst_password) as passfiles:
            assert passfiles.src_passfile is not None
            assert passfiles.dst_passfile is not None
            container_name: str | None = None
            if self.backend == "docker":
                container_name = f"imapshift-{uuid.uuid4().hex[:12]}"
                cmd = build_docker_imapsync_command(
                    account=account,
                    src_passfile=passfiles.src_passfile,
                    dst_passfile=passfiles.dst_passfile,
                    log_file=log_file,
                    automap=automap,
                    dry_run=dry_run,
                    docker_image=self.docker_image,
                    container_name=container_name,
                    docker_bin=self.docker_bin,
                )
            else:
                cmd = build_imapsync_command(
                    account=account,
                    src_passfile=passfiles.src_passfile,
                    dst_passfile=passfiles.dst_passfile,
                    log_file=log_file,
                    automap=automap,
                    dry_run=dry_run,
                    imapsync_bin=self.imapsync_bin,
                )

            if stop_event is not None and stop_event.is_set():
                return ExecutionOutcome(
                    exit_code=130,
                    output="",
                    permanent_failure=True,
                    error_summary="Interrupted before launch",
                    interrupted=True,
                )

            append_account_diagnostic(
                log_file,
                f"Launching imapsync ({self.backend}) for {email} (dry_run={dry_run}, automap={automap})",
                self.redactor,
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    shell=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError as exc:
                exe_name = self.docker_bin if self.backend == "docker" else self.imapsync_bin
                msg = self.redactor.redact(f"Failed to start {exe_name}: {exc}")
                append_account_diagnostic(log_file, msg, self.redactor)
                return ExecutionOutcome(
                    exit_code=127,
                    output=msg,
                    permanent_failure=True,
                    error_summary=msg,
                )

            if not self.registry.register(proc, container_name=container_name):
                self.registry.terminate_processes([(proc, container_name)])
                append_account_diagnostic(
                    log_file, "Interrupted immediately after spawn", self.redactor
                )
                return ExecutionOutcome(
                    exit_code=130,
                    output="",
                    permanent_failure=True,
                    error_summary="Interrupted by user",
                    interrupted=True,
                )

            try:
                output, _ = proc.communicate()
                exit_code = proc.returncode if proc.returncode is not None else 1
            finally:
                self.registry.unregister(proc)
                if container_name and stop_event is not None and stop_event.is_set():
                    self.registry.remove_container(container_name)

        safe_output = self.redactor.redact(output or "")
        if stop_event is not None and stop_event.is_set():
            append_account_diagnostic(log_file, f"Interrupted (exit={exit_code})", self.redactor)
            return ExecutionOutcome(
                exit_code=130,
                output=safe_output,
                permanent_failure=True,
                error_summary="Interrupted by user",
                interrupted=True,
            )

        if exit_code == 0:
            append_account_diagnostic(log_file, "Completed successfully (exit=0)", self.redactor)
            return ExecutionOutcome(
                exit_code=0,
                output=safe_output,
                permanent_failure=False,
            )

        is_permanent, summary = classify_failure(exit_code, safe_output, self.redactor)
        append_account_diagnostic(
            log_file,
            f"Attempt failed (exit={exit_code}, permanent={is_permanent}): {summary}",
            self.redactor,
        )
        return ExecutionOutcome(
            exit_code=exit_code,
            output=safe_output,
            permanent_failure=is_permanent,
            error_summary=summary,
        )
