"""AI Task data and streamed server-tool image generation for Lumo."""

from __future__ import annotations

import logging
from base64 import b64decode
from binascii import Error as Base64Error
from json import JSONDecodeError, loads as json_loads
from struct import unpack
from typing import TYPE_CHECKING

from homeassistant.components import ai_task, conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_CHAT_MODEL, RECOMMENDED_CHAT_MODEL
from .entity import LumoBaseLLMEntity, LumoStreamState

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigSubentry

    from . import LumoConfigEntry

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AI Task entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "ai_task_data":
            continue

        async_add_entities(
            [LumoTaskEntity(config_entry, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class LumoTaskEntity(ai_task.AITaskEntity, LumoBaseLLMEntity):
    """Lumo AI Task entity."""

    def __init__(self, entry: LumoConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
        super().__init__(entry, subentry)
        self._attr_supported_features = (
            ai_task.AITaskEntityFeature.GENERATE_DATA
            | ai_task.AITaskEntityFeature.GENERATE_IMAGE
            | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS
        )

    async def _async_generate_image(
        self,
        task: ai_task.GenImageTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenImageTaskResult:
        """Generate an image using Lumo's streaming server tool."""
        state = LumoStreamState()
        await self._async_handle_chat_log(chat_log, tools=[{"name": "generate_image"}], stream_state=state)

        for event in state.image_data:
            # The guides specify PNG/base64 but do not document the payload keys.
            payload = event.get("data") if isinstance(event.get("data"), dict) else event
            encoded = next(
                (
                    payload[key]
                    for key in ("data", "image_data", "b64_json", "base64", "image")
                    if isinstance(payload.get(key), str)
                ),
                None,
            )
            if not encoded:
                continue
            if encoded.startswith("data:image/png;base64,"):
                encoded = encoded.split(",", 1)[1]
            try:
                image_data = b64decode(encoded, validate=True)
            except (Base64Error, ValueError):
                continue
            if not image_data.startswith(b"\x89PNG\r\n\x1a\n"):
                continue
            width = height = None
            if len(image_data) >= 24 and image_data[12:16] == b"IHDR":
                width, height = unpack(">II", image_data[16:24])
            return ai_task.GenImageTaskResult(
                image_data=image_data,
                conversation_id=chat_log.conversation_id,
                mime_type="image/png",
                width=width,
                height=height,
                model=self.subentry.data.get(CONF_CHAT_MODEL, RECOMMENDED_CHAT_MODEL),
                revised_prompt=(
                    payload.get("revised_prompt") if isinstance(payload.get("revised_prompt"), str) else None
                ),
            )

        raise HomeAssistantError("Lumo did not return a valid PNG image from generate_image")

    async def _async_generate_data(
        self,
        task: ai_task.GenDataTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenDataTaskResult:
        """Handle a generate data task."""
        await self._async_handle_chat_log(chat_log, structure_name=task.name, structure=task.structure)

        if not isinstance(chat_log.content[-1], conversation.AssistantContent):
            raise HomeAssistantError("Last content in chat log is not an AssistantContent")

        text = chat_log.content[-1].content or ""

        if not task.structure:
            return ai_task.GenDataTaskResult(
                conversation_id=chat_log.conversation_id,
                data=text,
            )
        try:
            data = json_loads(text)
        except JSONDecodeError as err:
            _LOGGER.error("Failed to parse JSON response: %s. Response: %s", err, text)
            raise HomeAssistantError("Error with Lumo structured response") from err

        return ai_task.GenDataTaskResult(
            conversation_id=chat_log.conversation_id,
            data=data,
        )
