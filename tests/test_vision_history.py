"""Tests for images on earlier turns of a conversation.

A follow-up like "and the second object?" needs the picture from the turn before, so earlier
user turns keep their images, newest first up to Lumo's limit of 10 per request.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openai.types.chat import ChatCompletionChunk

from homeassistant import loader
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant

from custom_components.lumo.entity import MAX_IMAGES_PER_REQUEST, LumoBaseLLMEntity

REPLY = {
    "id": "c",
    "object": "chat.completion.chunk",
    "created": 0,
    "model": "lumo-max",
    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


class Client:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any):
        self.requests.append(kwargs)

        async def stream():
            yield ChatCompletionChunk.model_validate(REPLY)

        return stream()


def image(directory: Path, name: str) -> conversation.Attachment:
    path = directory / f"{name}.png"
    path.write_bytes(name.encode())
    return conversation.Attachment(media_content_id=f"media-source://{name}", mime_type="image/png", path=path)


def ask(turns: list[tuple[str, list[str]]], delete_earlier: bool = False) -> list[dict[str, Any]]:
    """Run each (text, image names) turn in one chat log; return the last request's messages."""
    client = Client()

    async def main() -> None:
        hass = HomeAssistant(tempfile.mkdtemp())
        loader.async_setup(hass)
        directory = Path(tempfile.mkdtemp())
        try:
            entity = LumoBaseLLMEntity(
                SimpleNamespace(entry_id="e", title="Lumo", runtime_data=client),
                SimpleNamespace(subentry_id="s", title="Lumo", data={}),
            )
            entity.hass = hass
            entity.entity_id = "conversation.lumo"
            chat_log = conversation.ChatLog(hass, "cid")
            for index, (text, names) in enumerate(turns):
                if delete_earlier and index == len(turns) - 1:
                    for path in directory.iterdir():
                        path.unlink()
                chat_log.async_add_user_content(
                    conversation.UserContent(content=text, attachments=[image(directory, n) for n in names] or None)
                )
                await entity._async_handle_chat_log(chat_log)
        finally:
            await hass.async_stop(force=True)

    asyncio.run(main())
    return [m for m in client.requests[-1]["messages"] if m["role"] == "user"]


def images(message: dict[str, Any]) -> list[bytes]:
    import base64

    if isinstance(message["content"], str):
        return []
    return [base64.b64decode(p["image_url"]["url"].split(",", 1)[1]) for p in message["content"][1:]]


def test_a_follow_up_still_carries_the_earlier_image() -> None:
    first, follow_up = ask([("what is on the table?", ["table"]), ("and the second object?", [])])
    assert first["content"][0] == {"type": "text", "text": "what is on the table?"}
    assert images(first) == [b"table"]
    assert follow_up["content"] == "and the second object?"


def test_more_than_the_limit_keeps_the_newest() -> None:
    turns = [(f"turn {i}", [f"a{i}", f"b{i}"]) for i in range(6)]
    messages = ask(turns)
    sent = [img for m in messages for img in images(m)]
    assert len(sent) == MAX_IMAGES_PER_REQUEST == 10
    assert images(messages[0]) == []
    assert sent[0] == b"a1"
    assert images(messages[-1]) == [b"a5", b"b5"]


def test_an_earlier_image_that_is_gone_is_skipped_not_an_error() -> None:
    first, follow_up = ask([("what is this?", ["snapshot"]), ("and now?", [])], delete_earlier=True)
    assert first["content"] == "what is this?"
    assert follow_up["content"] == "and now?"
