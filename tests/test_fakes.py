import asyncio

from roundthree.clients.agentmail import FakeAgentMail, make_agentmail
from roundthree.clients.box import FakeBox
from roundthree.clients.llm import FakeLLM
from roundthree.clients.transcribe import FakeTranscriber


def test_local_agentmail_uses_in_memory_outbox(settings):
    client = make_agentmail(settings)
    assert isinstance(client, FakeAgentMail)

    result = asyncio.run(client.send(["am@example.test"], "Scope alert", "Plain text"))

    assert result["id"] == "local-1"
    assert client.outbox == [result]


def test_local_llm_is_fixture_driven_and_deterministic(settings):
    fixture = {"asks": [{"verdict": "in_scope"}]}
    client = FakeLLM(settings, {"classify": fixture})

    first = asyncio.run(client.complete("classify", {"message": "test"}))
    first["asks"][0]["verdict"] = "changed"
    second = asyncio.run(client.complete("classify", {"message": "test"}))

    assert second == fixture


def test_local_transcriber_and_box_need_no_credentials(settings):
    transcriber = FakeTranscriber(settings)
    box = FakeBox(settings)

    assert asyncio.run(transcriber.transcribe(b"Speaker 1: Add a page.", "note.m4a")) == "Speaker 1: Add a page."
    assert asyncio.run(box.upload("sow.txt", b"scope")) == "local-box:sow.txt"
    assert box.files["sow.txt"] == b"scope"
