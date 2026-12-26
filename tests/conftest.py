from pathlib import Path

import pytest

from roundthree.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        mode="local",
        data_dir=tmp_path / "data",
        public_base_url="http://testserver",
        am_email="holly@example.test",
    )
