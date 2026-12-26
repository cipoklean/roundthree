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
