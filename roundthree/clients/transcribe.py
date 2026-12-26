from __future__ import annotations

from ..config import Settings


class FakeTranscriber:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def transcribe(self, content: bytes, filename: str) -> str:
        try:
            text = content.decode("utf-8").strip()
        except UnicodeDecodeError:
            text = ""
        return text or f"Speaker 1: Local transcript for {filename}."


def make_transcriber(settings: Settings) -> FakeTranscriber | None:
    return FakeTranscriber(settings) if settings.mode == "local" else None
