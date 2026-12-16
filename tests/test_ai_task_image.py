"""Image tasks consume Lumo image SSE events through the real SDK."""

import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import openai
import pytest
from homeassistant import loader
from homeassistant.components import ai_task, conversation
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.lumo.ai_task import LumoTaskEntity
from custom_components.lumo.const import CONF_CHAT_MODEL, CONF_SERVER_TOOLS


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aYZkAAAAASUVORK5CYII="
)
ENCODED = base64.b64encode(PNG).decode()


async def generate(tmp_path, events, attachments=None):
    requests = []

    async def handle(request):
        requests.append(json.loads(request.content))
        body = "".join(f"event: lumo.image_data\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body + "data: [DONE]\n\n"
        )

    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    try:
        async with openai.AsyncOpenAI(
            api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))
        ) as client:
            entity = LumoTaskEntity(
                SimpleNamespace(entry_id="entry", title="Lumo", runtime_data=client),
                SimpleNamespace(subentry_id="task", title="Image", data={
                    CONF_CHAT_MODEL: "lumo-max", CONF_SERVER_TOOLS: ["weather"],
                }),
            )
            entity.hass, entity.entity_id = hass, "ai_task.lumo"
            assert ai_task.AITaskEntityFeature.GENERATE_IMAGE in entity.supported_features
            task = ai_task.GenImageTask(name="Image", instructions="Draw a tree", attachments=attachments)
            log = conversation.ChatLog(hass, "image-conversation")
            log.async_add_user_content(conversation.UserContent(content=task.instructions, attachments=attachments))
            # An image request must override both configured and HA tools.
            log.llm_api = SimpleNamespace(tools=[], custom_serializer=None)
            result = await entity._async_generate_image(task, log)
            return result, requests
    finally:
        await hass.async_stop(force=True)


@pytest.mark.parametrize("payload", [
    {"id": "image-1", "data": ENCODED},
    {"image_data": ENCODED},
    {"b64_json": ENCODED},
    {"base64": ENCODED},
    {"image": ENCODED},
    {"data": {"data": ENCODED}},
    {"data": f"data:image/png;base64,{ENCODED}"},
])
def test_image_event_returns_png_and_only_requests_generation(tmp_path, payload):
    result, requests = asyncio.run(generate(tmp_path, [payload]))
    assert isinstance(result, ai_task.GenImageTaskResult)
    assert result.image_data == PNG
    assert result.mime_type == "image/png"
    assert (result.width, result.height) == (1, 1)
    assert result.model == "lumo-max"
    assert result.conversation_id == "image-conversation"
    assert result.revised_prompt is None
    assert len(requests) == 1
    assert requests[0]["stream"] is True
    assert requests[0]["tools"] == [{"name": "generate_image"}]
    assert requests[0]["messages"][-1]["content"] == "Draw a tree"


@pytest.mark.parametrize("events", [
    [], [{}], [{"data": "invalid base64!"}], [{"data": 42}],
    [{"data": ""}], [{"data": "bm90IGFuIGltYWdl"}], [{"data": "\u2603"}],
])
def test_missing_or_invalid_image_raises(tmp_path, events):
    with pytest.raises(HomeAssistantError, match="Lumo did not return a valid PNG image"):
        asyncio.run(generate(tmp_path, events))


def test_attachment_and_revised_prompt(tmp_path):
    image = tmp_path / "reference.png"
    image.write_bytes(PNG)
    attachment = conversation.Attachment(media_content_id="reference", path=image, mime_type="image/png")
    result, requests = asyncio.run(generate(
        tmp_path, [{"data": "bad"}, {"data": ENCODED, "revised_prompt": "A green tree"}], [attachment]
    ))
    assert result.revised_prompt == "A green tree"
    assert requests[0]["messages"][-1]["content"] == [
        {"type": "text", "text": "Draw a tree"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{ENCODED}", "detail": "auto"}},
    ]
