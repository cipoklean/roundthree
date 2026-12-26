from __future__ import annotations

from ..config import Settings


class FakeBox:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.files: dict[str, bytes] = {}

    async def upload(self, name: str, content: bytes) -> str:
        self.files[name] = content
        return f"local-box:{name}"


def make_box(settings: Settings) -> FakeBox | None:
    return FakeBox(settings) if settings.mode == "local" else None
