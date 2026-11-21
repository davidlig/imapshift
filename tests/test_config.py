"""Tests for YAML loading, password validation, and preflight checks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imapshift.config import (
    ConfigError,
    check_docker_ready,
    load_config,
    resolve_backend,
    resolve_passwords,
    select_accounts,
    validate_runtime_requirements,
)


def _write_yaml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_load_config_applies_defaults_and_email_username_fallback(tmp_path: Path) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
settings:
  dry_run: true
  workers: 3
  continue_on_error: true
  automap: true

accounts:
  info@example.com:
    source:
      host: imap.source.com
      password: "src-secret-password"
    destination:
      host: imap.dest.com
      port: 143
      tls: starttls
      verify_tls: false
      user: custom@dest.com
      password: "dst-secret-password"
""",
    )

    cfg = load_config(cfg_path)
    acct = cfg.accounts["info@example.com"]

    assert acct.active is True
    assert acct.source.port == 993
    assert acct.source.tls == "ssl"
    assert acct.source.verify_tls is True
    assert acct.source.user == "info@example.com"

    assert acct.destination.port == 143
    assert acct.destination.tls == "starttls"
    assert acct.destination.verify_tls is False
    assert acct.destination.user == "custom@dest.com"
    assert resolve_passwords(cfg, "info@example.com") == (
        "src-secret-password",
        "dst-secret-password",
    )
    assert "src-secret-password" not in repr(acct)


def test_load_config_rejects_unknown_fields_empty_password_and_invalid_email(
    tmp_path: Path,
) -> None:
    bad_field = _write_yaml(
        tmp_path,
        """
accounts:
  info@example.com:
    source:
      host: imap.source.com
      puerto: 993
      password: "pw1"
    destination:
      host: imap.dest.com
      password: "pw2"
""",
    )
    with pytest.raises(ConfigError, match="puerto"):
        load_config(bad_field)

    empty_pass = _write_yaml(
        tmp_path,
        """
accounts:
  info@example.com:
    source:
      host: imap.source.com
      password: ""
    destination:
      host: imap.dest.com
      password: "pw2"
""",
    )
    with pytest.raises(ConfigError, match="password cannot be empty"):
        load_config(empty_pass)

    bad_email = _write_yaml(
        tmp_path,
        """
accounts:
  not-an-email:
    source:
      host: imap.source.com
      password: "pw1"
    destination:
      host: imap.dest.com
      password: "pw2"
""",
    )
    with pytest.raises(ConfigError, match="invalid account email key"):
        load_config(bad_email)


def test_load_config_reports_yaml_syntax_error_without_leaking_password(tmp_path: Path) -> None:
    bad_yaml = _write_yaml(
        tmp_path,
        'accounts:\n  info@example.com:\n    source:\n      host: imap.source.com\n      password: @SecretPassword123\n',
    )
    with pytest.raises(ConfigError, match="YAML syntax error") as exc_info:
        load_config(bad_yaml)
    assert "SecretPassword123" not in str(exc_info.value)


def test_validate_runtime_requirements_permissions_tls_and_select_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
accounts:
  active@example.com:
    source:
      host: imap.source.com
      tls: none
      password: "pw1"
    destination:
      host: imap.dest.com
      password: "pw2"
  disabled@example.com:
    active: false
    source:
      host: imap.source.com
      password: "pw3"
    destination:
      host: imap.dest.com
      password: "pw4"
""",
    )
    cfg_path.chmod(0o644)
    cfg = load_config(cfg_path)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/imapsync")

    active, inactive = select_accounts(cfg)
    assert active == ["active@example.com"]
    assert inactive == ["disabled@example.com"]

    report = validate_runtime_requirements(cfg, require_imapsync=True, config_path=cfg_path)
    assert report.ok is True
    assert any("chmod 600" in warn for warn in report.warnings)
    assert any("tls: none" in warn for warn in report.warnings)
    assert any("disabled@example.com" in warn for warn in report.warnings)

    cfg_path.chmod(0o600)
    strict_report = validate_runtime_requirements(cfg, require_imapsync=True, config_path=cfg_path)
    assert not any("chmod 600" in warn for warn in strict_report.warnings)


def test_resolve_backend_auto_falls_back_to_docker_and_checks_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_yaml(
        tmp_path,
        """
settings:
  backend: auto
accounts:
  info@example.com:
    source:
      host: imap.source.com
      password: "pw1"
    destination:
      host: imap.dest.com
      password: "pw2"
""",
    )
    cfg = load_config(cfg_path)

    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None
    )
    assert resolve_backend(cfg) == "docker"

    missing_img = MagicMock(returncode=1, stderr="No such image")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: missing_img)
    err = check_docker_ready("docker", "gilleslamiral/imapsync")
    assert err is not None and "docker pull" in err

    report_missing = validate_runtime_requirements(cfg, config_path=cfg_path)
    assert report_missing.ok is False
    assert report_missing.backend == "docker"

    ready_img = MagicMock(returncode=0, stderr="")
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: ready_img)
    report_ok = validate_runtime_requirements(cfg, config_path=cfg_path)
    assert report_ok.ok is True
    assert report_ok.backend == "docker"

    bad_img_cfg = _write_yaml(
        tmp_path,
        """
settings:
  docker_image: "--privileged"
accounts:
  info@example.com:
    source:
      host: imap.source.com
      password: "pw1"
    destination:
      host: imap.dest.com
      password: "pw2"
""",
    )
    with pytest.raises(ConfigError, match="docker_image"):
        load_config(bad_img_cfg)
