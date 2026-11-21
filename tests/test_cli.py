"""End-to-end CLI tests with mocked imapsync calls."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imapshift.cli import main


def _create_config_file(tmp_path: Path, *, dry_run: bool = True) -> Path:
    cfg_path = tmp_path / "custom.yaml"
    state_path = tmp_path / ".imapshift" / "state.json"
    logs_dir = tmp_path / "logs"

    cfg_path.write_text(
        f"""
settings:
  dry_run: {"true" if dry_run else "false"}
  workers: 2
  continue_on_error: true
  automap: true
  retries: 0
  retry_delay: 0.0
  log_dir: {logs_dir}
  state_file: {state_path}

accounts:
  info@example.com:
    source:
      host: imap.source.com
      user: info@example.com
      password: "cli-info-src-password"
    destination:
      host: imap.dest.com
      user: info@example.com
      password: "cli-info-dst-password"

  sales@example.com:
    source:
      host: imap.other-source.com
      port: 993
      user: sales@example.com
      password: "cli-sales-src-password"
    destination:
      host: imap.other-dest.com
      port: 993
      user: sales@example.com
      password: "cli-sales-dst-password"
""",
        encoding="utf-8",
    )
    cfg_path.chmod(0o600)
    return cfg_path


def test_cli_list_and_check_with_custom_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _create_config_file(tmp_path)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/imapsync")

    assert main(["--config", str(cfg_path), "list"]) == 0
    out = capsys.readouterr().out
    assert "info@example.com" in out
    assert "sales@example.com" in out

    assert main(["check", "--config", str(cfg_path)]) == 0

    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda *a, **kw: MagicMock())
    assert main(["check", "--connect", "--config", str(cfg_path)]) == 0


def test_cli_refuses_accidental_real_run_without_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _create_config_file(tmp_path, dry_run=False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/imapsync")

    exit_code = main(["sync", "--config", str(cfg_path)])
    assert exit_code == 2
    assert "--real" in capsys.readouterr().out


def test_cli_sync_dry_run_single_account_workers_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _create_config_file(tmp_path, dry_run=True)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/imapsync")
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda *a, **kw: MagicMock())

    invoked_cmds: list[list[str]] = []
    fail_sales = True

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        invoked_cmds.append(list(cmd))
        user1 = cmd[cmd.index("--user1") + 1]
        proc = MagicMock()
        if fail_sales and user1 == "sales@example.com":
            proc.communicate.return_value = ("temporary socket error", None)
            proc.returncode = 1
        else:
            proc.communicate.return_value = ("sync completed", None)
            proc.returncode = 0
        proc.poll.return_value = proc.returncode
        return proc

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    # 1. Dry-run all accounts
    assert main(["sync", "--dry-run", "--config", str(cfg_path)]) == 1
    assert len(invoked_cmds) == 2
    assert all("--dry" in cmd for cmd in invoked_cmds)

    # 2. Real sync of a single account with --workers 5
    invoked_cmds.clear()
    assert (
        main(
            [
                "sync",
                "info@example.com",
                "--workers",
                "5",
                "--real",
                "--config",
                str(cfg_path),
            ]
        )
        == 0
    )
    assert len(invoked_cmds) == 1
    assert "--dry" not in invoked_cmds[0]
    assert invoked_cmds[0][invoked_cmds[0].index("--user1") + 1] == "info@example.com"

    # 3. Full real sync where sales fails (records failure in state)
    invoked_cmds.clear()
    assert main(["sync", "--real", "--config", str(cfg_path)]) == 1
    assert len(invoked_cmds) == 2

    # 4. Retry only failed account (sales@example.com)
    fail_sales = False
    invoked_cmds.clear()
    assert main(["retry", "--real", "--config", str(cfg_path)]) == 0
    assert len(invoked_cmds) == 1
    assert invoked_cmds[0][invoked_cmds[0].index("--user1") + 1] == "sales@example.com"

    # 5. Second retry finds nothing left to retry
    invoked_cmds.clear()
    assert main(["retry", "--real", "--config", str(cfg_path)]) == 0
    assert invoked_cmds == []


def test_cli_uses_docker_backend_automatically_when_imapsync_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _create_config_file(tmp_path, dry_run=True)
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None
    )
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: MagicMock(returncode=0, stderr=""))

    invoked_cmds: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: object) -> MagicMock:
        invoked_cmds.append(list(cmd))
        proc = MagicMock()
        proc.communicate.return_value = ("sync completed", None)
        proc.returncode = 0
        proc.poll.return_value = 0
        return proc

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda *a, **kw: MagicMock())

    assert main(["check", "--config", str(cfg_path)]) == 0
    assert main(["sync", "info@example.com", "--dry-run", "--config", str(cfg_path)]) == 0
    assert len(invoked_cmds) == 1
    assert invoked_cmds[0][:2] == ["docker", "run"]
    assert "gilleslamiral/imapsync" in invoked_cmds[0]
    assert "--dry" in invoked_cmds[0]


def test_cli_aborts_before_copy_when_connection_precheck_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _create_config_file(tmp_path, dry_run=True)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/imapsync")

    def fake_imap4_ssl(host: str, port: int, **kwargs: object) -> MagicMock:
        client = MagicMock()
        if host == "imap.other-source.com":
            client.login.side_effect = ConnectionRefusedError("refused")
        return client

    monkeypatch.setattr("imaplib.IMAP4_SSL", fake_imap4_ssl)

    popen_calls: list[list[str]] = []

    def fail_if_popen_called(cmd: list[str], **kwargs: object) -> MagicMock:
        popen_calls.append(list(cmd))
        proc = MagicMock()
        proc.communicate.return_value = ("ok", None)
        proc.returncode = 0
        proc.poll.return_value = 0
        return proc

    monkeypatch.setattr("subprocess.Popen", fail_if_popen_called)

    # Pre-check failure on sales@example.com must abort BEFORE starting imapsync for any account
    exit_code = main(["sync", "--real", "--config", str(cfg_path)])
    assert exit_code == 1
    assert popen_calls == []
    assert "Aborting before copying" in " ".join(capsys.readouterr().out.split())

    # --skip-connection-test bypasses pre-check when explicitly requested
    assert main(["sync", "info@example.com", "--real", "--skip-connection-test", "--config", str(cfg_path)]) == 0
    assert len(popen_calls) == 1
