import os
import stat
from pathlib import Path

import pytest

from roundthree.config import Settings


def test_prepare_creates_private_persistent_secret(settings):
    settings.prepare()
    first = settings.app_secret
    settings.prepare()

    assert settings.app_secret == first
    assert len(first) >= 48
    assert stat.S_IMODE(settings.secret_path.stat().st_mode) == 0o600


def test_sprite_mode_requires_public_url(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("RT_MODE", "sprite")
    monkeypatch.setenv("RT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("RT_PUBLIC_BASE_URL", raising=False)

    with pytest.raises(ValueError, match="RT_PUBLIC_BASE_URL"):
        Settings.from_env()


def test_am_email_is_required(settings):
    settings.am_email = ""
    with pytest.raises(ValueError, match="RT_AM_EMAIL"):
        settings.prepare()


def test_sprite_env_file_loads_settings_and_preserves_explicit_overrides(monkeypatch, tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RT_MODE=sprite\n"
        "RT_PUBLIC_BASE_URL=https://sprite.example.com\n"
        f"RT_DATA_DIR={tmp_path / 'data'}\n"
        "RT_AM_EMAIL=holly@example.test\n"
        "RT_AGENCY_NAME=\"Tinsel Studio\"\n"
        "RT_TIMEZONE=Europe/London # report timezone\n"
    )
    monkeypatch.setenv("RT_ENV_FILE", str(env_file))
    for key in ("RT_MODE", "RT_PUBLIC_BASE_URL", "RT_DATA_DIR", "RT_AM_EMAIL", "RT_AGENCY_NAME", "RT_TIMEZONE"):
        monkeypatch.delenv(key, raising=False)

    loaded = Settings.from_env()
    assert loaded.mode == "sprite"
    assert loaded.public_base_url == "https://sprite.example.com"
    assert loaded.am_email == "holly@example.test"
    assert loaded.agency_name == "Tinsel Studio"
    assert loaded.timezone == "Europe/London"

    monkeypatch.setenv("RT_AM_EMAIL", "override@example.test")
    assert Settings.from_env().am_email == "override@example.test"


def test_weekly_report_reads_the_same_env_file(monkeypatch, tmp_path: Path):
    import subprocess
    import sys

    env_file = tmp_path / ".env"
    env_file.write_text(
        "RT_MODE=local\n"
        "RT_PUBLIC_BASE_URL=http://localhost:8080\n"
        f"RT_DATA_DIR={tmp_path / 'report-data'}\n"
        "RT_AM_EMAIL=holly@example.test\n"
    )
    environment = {key: value for key, value in os.environ.items() if not key.startswith("RT_")}
    environment["RT_ENV_FILE"] = str(env_file)
    result = subprocess.run(
        [sys.executable, "-m", "roundthree.report", "--print"],
        cwd=Path(__file__).parents[1],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "RoundThree caught $0 this week" in result.stdout
    assert "RT_AM_EMAIL" not in environment
