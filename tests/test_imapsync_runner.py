"""Tests for imapsync command construction, passfile security, and runner execution."""

from __future__ import annotations

import stat
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imapshift.imapsync_runner import (
    ImapsyncRunner,
    PassfilePair,
    ProcessRegistry,
    RunnerSecurityError,
    build_docker_imapsync_command,
    build_imapsync_command,
    classify_failure,
)
from imapshift.models import AccountConfig, EndpointConfig
from imapshift.tracking import SecretRedactor


def test_passfile_pair_sets_0600_permissions_and_cleans_up_on_error() -> None:
    captured_paths: list[Path] = []
    with pytest.raises(RuntimeError, match="boom"):
        with PassfilePair("src-secret!", "dst-secret!") as pair:
            assert pair.src_passfile is not None
            assert pair.dst_passfile is not None
            captured_paths.extend([pair.src_passfile, pair.dst_passfile])

            assert stat.S_IMODE(pair.src_passfile.stat().st_mode) == 0o600
            assert stat.S_IMODE(pair.dst_passfile.stat().st_mode) == 0o600
            assert pair.src_passfile.read_text(encoding="utf-8") == "src-secret!"
            assert pair.dst_passfile.read_text(encoding="utf-8") == "dst-secret!"
            raise RuntimeError("boom")

    for path in captured_paths:
        assert not path.exists()
        assert not path.parent.exists()


def test_passfile_pair_rejects_multiline_secrets() -> None:
    with pytest.raises(RunnerSecurityError):
        PassfilePair("line1\nline2", "valid")


def test_build_imapsync_command_tls_verify_and_safety_flags(tmp_path: Path) -> None:
    account = AccountConfig(
        source=EndpointConfig(
            host="imap.source.com",
            port=993,
            user="info@example.com",
            password="pw1",
            tls="ssl",
            verify_tls=True,
        ),
        destination=EndpointConfig(
            host="imap.dest.com",
            port=143,
            user="dest@example.com",
            password="pw2",
            tls="starttls",
            verify_tls=False,
        ),
        exclude_folders=["Spam", "Trash"],
    )

    cmd = build_imapsync_command(
        account=account,
        src_passfile=tmp_path / "src.pass",
        dst_passfile=tmp_path / "dst.pass",
        log_file=tmp_path / "account.log",
        automap=True,
        dry_run=True,
    )

    assert "--password1" not in cmd
    assert "--password2" not in cmd
    assert "--delete1" not in cmd
    assert "--expunge1" not in cmd

    assert "--passfile1" in cmd
    assert "--passfile2" in cmd
    assert "--ssl1" in cmd
    assert "--sslargs1" in cmd
    assert "SSL_verify_mode=1" in cmd
    assert "--tls2" in cmd
    assert "--sslargs2" in cmd
    assert "SSL_verify_mode=0" in cmd
    assert "--syncinternaldates" in cmd
    assert "--useuid" in cmd
    assert "--automap" in cmd
    assert "--dry" in cmd
    assert cmd.count("--exclude") == 2


def test_classify_failure_distinguishes_permanent_and_transient() -> None:
    redactor = SecretRedactor()
    redactor.register("SuperSecret123")

    perm, msg = classify_failure(1, "Err: NO [AUTHENTICATIONFAILED] SuperSecret123", redactor)
    assert perm is True
    assert "SuperSecret123" not in msg
    assert "***REDACTED***" in msg

    trans, _ = classify_failure(1, "Connection timed out while reading socket", redactor)
    assert trans is False


def test_runner_executes_without_shell_and_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_calls: list[dict[str, object]] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        seen_calls.append({"cmd": list(cmd), "kwargs": dict(kwargs)})
        passfile1 = Path(cmd[cmd.index("--passfile1") + 1])
        assert passfile1.exists()
        proc = MagicMock()
        proc.communicate.return_value = ("Auth failed with secret-src-pw", None)
        proc.returncode = 1
        proc.poll.return_value = 1
        return proc

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    account = AccountConfig(
        source=EndpointConfig(
            host="imap.source.com",
            user="info@example.com",
            password="secret-src-pw",
        ),
        destination=EndpointConfig(
            host="imap.dest.com",
            user="info@example.com",
            password="secret-dst-pw",
        ),
    )
    runner = ImapsyncRunner()
    log_path = tmp_path / "logs" / "info.log"

    outcome = runner.run_once(
        email="info@example.com",
        account=account,
        src_password="secret-src-pw",
        dst_password="secret-dst-pw",
        log_file=log_path,
        automap=True,
        dry_run=False,
    )

    assert len(seen_calls) == 1
    assert seen_calls[0]["kwargs"]["shell"] is False  # type: ignore[index]
    assert outcome.exit_code == 1
    assert outcome.permanent_failure is True
    assert "secret-src-pw" not in outcome.output
    assert "secret-src-pw" not in (outcome.error_summary or "")
    assert "secret-src-pw" not in log_path.read_text(encoding="utf-8")


def test_process_registry_closes_and_terminates_late_spawned_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProcessRegistry()
    runner = ImapsyncRunner(registry=registry)
    stop_event = threading.Event()

    proc = MagicMock()
    proc.poll.return_value = None

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        # Simulate SIGINT + terminate_all occurring while Popen was in flight.
        registry.terminate_all(grace_seconds=0.01)
        stop_event.set()
        return proc

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    account = AccountConfig(
        source=EndpointConfig(host="imap.source.com", user="info@example.com", password="pw1"),
        destination=EndpointConfig(host="imap.dest.com", user="info@example.com", password="pw2"),
    )
    outcome = runner.run_once(
        email="info@example.com",
        account=account,
        src_password="pw1",
        dst_password="pw2",
        log_file=tmp_path / "late.log",
        automap=True,
        dry_run=False,
        stop_event=stop_event,
    )

    assert outcome.interrupted is True
    assert outcome.exit_code == 130
    proc.terminate.assert_called_once()
    proc.communicate.assert_not_called()


def test_process_registry_continues_terminating_when_wait_times_out_after_kill() -> None:
    registry = ProcessRegistry()

    stuck_proc = MagicMock()
    stuck_proc.poll.return_value = None
    stuck_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="imapsync", timeout=0.01),
        subprocess.TimeoutExpired(cmd="imapsync", timeout=1.0),
    ]

    second_proc = MagicMock()
    second_proc.poll.return_value = None

    assert registry.register(stuck_proc) is True
    assert registry.register(second_proc) is True

    registry.terminate_all(grace_seconds=0.01)

    stuck_proc.terminate.assert_called_once()
    stuck_proc.kill.assert_called_once()
    second_proc.terminate.assert_called_once()
    second_proc.wait.assert_called_once()


def test_build_docker_imapsync_command_mounts_ro_passfiles_and_logs(tmp_path: Path) -> None:
    account = AccountConfig(
        source=EndpointConfig(host="imap.source.com", user="info@example.com", password="pw1"),
        destination=EndpointConfig(host="imap.dest.com", user="info@example.com", password="pw2"),
    )
    pass_dir = tmp_path / "pass"
    pass_dir.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    cmd = build_docker_imapsync_command(
        account=account,
        src_passfile=pass_dir / "origin.pass",
        dst_passfile=pass_dir / "dest.pass",
        log_file=log_dir / "info.log",
        automap=True,
        dry_run=True,
        docker_image="gilleslamiral/imapsync",
        container_name="imapshift-test123",
    )

    assert cmd[:6] == ["docker", "run", "--rm", "--init", "--name", "imapshift-test123"]
    assert "--network" in cmd and "host" in cmd
    assert f"{pass_dir.resolve()}:/run/imapshift/pass:ro" in cmd
    assert f"{log_dir.resolve()}:/run/imapshift/logs" in cmd
    assert "gilleslamiral/imapsync" in cmd
    assert "/run/imapshift/pass/origin.pass" in cmd
    assert "/run/imapshift/pass/dest.pass" in cmd
    assert "/run/imapshift/logs/info.log" in cmd
    assert "pw1" not in cmd
    assert "pw2" not in cmd


def test_runner_docker_backend_cleans_up_container_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProcessRegistry(docker_bin="docker")
    runner = ImapsyncRunner(
        registry=registry,
        backend="docker",
        docker_image="gilleslamiral/imapsync",
    )
    stop_event = threading.Event()
    proc = MagicMock()
    proc.poll.return_value = None

    rm_calls: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        registry.terminate_all(grace_seconds=0.01)
        stop_event.set()
        return proc

    def fake_run(cmd: list[str], **kwargs: object) -> MagicMock:
        rm_calls.append(list(cmd))
        return MagicMock(returncode=0)

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("subprocess.run", fake_run)

    account = AccountConfig(
        source=EndpointConfig(host="imap.source.com", user="info@example.com", password="pw1"),
        destination=EndpointConfig(host="imap.dest.com", user="info@example.com", password="pw2"),
    )
    outcome = runner.run_once(
        email="info@example.com",
        account=account,
        src_password="pw1",
        dst_password="pw2",
        log_file=tmp_path / "logs" / "docker.log",
        automap=True,
        dry_run=False,
        stop_event=stop_event,
    )

    assert outcome.interrupted is True
    assert len(rm_calls) == 1
    assert rm_calls[0][:3] == ["docker", "rm", "-f"]
    assert rm_calls[0][3].startswith("imapshift-")


def test_runner_docker_backend_removes_container_if_cli_exits_before_terminate_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ProcessRegistry(docker_bin="docker")
    runner = ImapsyncRunner(
        registry=registry,
        backend="docker",
        docker_image="gilleslamiral/imapsync",
    )
    stop_event = threading.Event()
    proc = MagicMock()
    proc.poll.return_value = 130
    proc.returncode = 130

    def fake_communicate() -> tuple[str, None]:
        stop_event.set()
        return ("", None)

    proc.communicate.side_effect = fake_communicate
    rm_calls: list[list[str]] = []

    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(
        "subprocess.run", lambda cmd, **kw: rm_calls.append(list(cmd)) or MagicMock(returncode=0)
    )

    account = AccountConfig(
        source=EndpointConfig(host="imap.source.com", user="info@example.com", password="pw1"),
        destination=EndpointConfig(host="imap.dest.com", user="info@example.com", password="pw2"),
    )
    outcome = runner.run_once(
        email="info@example.com",
        account=account,
        src_password="pw1",
        dst_password="pw2",
        log_file=tmp_path / "logs" / "docker-early.log",
        automap=True,
        dry_run=False,
        stop_event=stop_event,
    )

    assert outcome.interrupted is True
    assert len(rm_calls) == 1
    assert rm_calls[0][:3] == ["docker", "rm", "-f"]
