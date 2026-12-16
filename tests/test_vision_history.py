"""Tests for images on earlier turns of a conversation.

A follow-up like "and the second object?" needs the picture from the turn before, so earlier
user turns keep their images, newest first up to Lumo's limit of 10 per request.
"""

from __future__ import annotations

import asyncio
import tempfile

import pytest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from openai.types.chat import ChatCompletionChunk

from homeassistant import loader
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

from custom_components.lumo.conversation import as_tool_result
from custom_components.lumo.entity import MAX_IMAGES_PER_REQUEST, LumoBaseLLMEntity

REPLY = {
    "id": "c",
    "object": "chat.completion.chunk",
    "created": 0,
    "model": "lumo-max",
    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


TOOL_CALL = {
    **REPLY,
    "choices": [
        {
            "index": 0,
            "delta": {
                "role": "assistant",
                "tool_calls": [{"index": 0, "id": "t1", "type": "function", "function": {"name": "look", "arguments": "{}"}}],
            },
            "finish_reason": "tool_calls",
        }
    ],
}


class Client:
    def __init__(self, *responses: dict[str, Any]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any):
        self.requests.append(kwargs)

        async def stream():
            yield ChatCompletionChunk.model_validate(self.responses.pop(0) if self.responses else REPLY)

        return stream()


def image(directory: Path, name: str) -> conversation.Attachment:
    pdf = name.endswith(".pdf")
    path = directory / (name if pdf else f"{name}.png")
    path.write_bytes(name.encode())
    mime_type = "application/pdf" if pdf else "image/png"
    return conversation.Attachment(media_content_id=f"media-source://{name}", mime_type=mime_type, path=path)


def ask(turns: list[tuple[str, list[str]]], delete_earlier: bool = False) -> list[dict[str, Any]]:
    """Run each (text, image names) turn in one chat log; return the last request's user messages."""
    return users(run(turns, delete_earlier)[-1])


def users(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in request["messages"] if m["role"] == "user"]


def run(
    turns: list[tuple[str, list[str]]],
    delete_earlier: bool = False,
    tool_call: bool = False,
    answer_earlier: bool = True,
) -> list[dict[str, Any]]:
    """Run the turns and return every request sent; earlier turns go unanswered without answer_earlier."""
    client = Client(*([TOOL_CALL] if tool_call else []))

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
            if tool_call:

                class Look(llm.Tool):
                    name = "look"
                    description = "Looks"

                    async def async_call(self, hass, tool_input, llm_context):
                        return {"seen": True}

                async def call_tool(tool_input):
                    return as_tool_result(await Look().async_call(hass, tool_input, None))

                chat_log.llm_api = SimpleNamespace(tools=[Look()], custom_serializer=None, async_call_tool=call_tool)
            for index, (text, names) in enumerate(turns):
                if delete_earlier and index == len(turns) - 1:
                    for path in directory.iterdir():
                        path.unlink()
                chat_log.async_add_user_content(
                    conversation.UserContent(content=text, attachments=[image(directory, n) for n in names] or None)
                )
                if answer_earlier or index == len(turns) - 1:
                    await entity._async_handle_chat_log(chat_log)
        finally:
            await hass.async_stop(force=True)

    asyncio.run(main())
    return client.requests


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


def test_a_non_image_in_the_latest_turn_fails_even_behind_the_limit() -> None:
    with pytest.raises(HomeAssistantError, match="only accepts images"):
        run([("look", ["doc.pdf", *(f"p{i}" for i in range(10))])])


def test_one_turn_over_the_limit_keeps_its_newest_images() -> None:
    (only,) = ask([("look", [f"p{i}" for i in range(12)])])
    assert images(only) == [f"p{i}".encode() for i in range(2, 12)]


def test_an_earlier_non_image_is_skipped() -> None:
    first, follow_up = users(run([("read", ["doc.pdf", "photo"]), ("and?", [])], answer_earlier=False)[-1])
    assert images(first) == [b"photo"]
    assert follow_up["content"] == "and?"


def test_images_stay_on_every_tool_loop_request() -> None:
    requests = run([("what is this?", ["photo"])], tool_call=True)
    assert len(requests) == 2
    assert [images(users(r)[0]) for r in requests] == [[b"photo"], [b"photo"]]
