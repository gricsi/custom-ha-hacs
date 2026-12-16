"""AI Task data and streamed server-tool image generation for Lumo."""

from __future__ import annotations

import logging
from base64 import b64decode
from binascii import Error as Base64Error
from json import JSONDecodeError, loads as json_loads
from struct import unpack
from typing import TYPE_CHECKING, Any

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
_MAX_ENCODED_IMAGE_SIZE = 20 * 1024 * 1024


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
        result: ai_task.GenImageTaskResult | None = None
        event_count = 0

        def collect_image(event: dict[str, Any]) -> None:
            """Decode the first image without retaining subsequent image payloads."""
            nonlocal result, event_count
            event_count += 1
            _LOGGER.debug("Lumo image event %s keys: %s", event_count, list(event))
            if result is not None:
                return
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
                return
            if len(encoded) > _MAX_ENCODED_IMAGE_SIZE:
                _LOGGER.debug("Lumo image exceeds the encoded size limit")
                return
            encoded = encoded.strip()
            if encoded[:22].lower() == "data:image/png;base64,":
                encoded = encoded.split(",", 1)[1]
            try:
                image_data = b64decode("".join(encoded.split()), validate=True)
            except (Base64Error, ValueError):
                _LOGGER.debug("Invalid image base64; image data may be split across events")
                return
            if not image_data.startswith(b"\x89PNG\r\n\x1a\n"):
                return
            width = height = None
            if len(image_data) >= 24 and image_data[12:16] == b"IHDR":
                width, height = unpack(">II", image_data[16:24])
            result = ai_task.GenImageTaskResult(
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

        state = LumoStreamState(image_handler=collect_image)
        await self._async_handle_chat_log(
            chat_log, tools=[{"name": "generate_image"}], stream_state=state, single_request=True
        )
        _LOGGER.debug("Lumo returned %s image events", event_count)
        if result is not None:
            return result
        text = next(
            (
                content.content
                for content in reversed(chat_log.content)
                if isinstance(content, conversation.AssistantContent) and content.content
            ),
            "",
        )
        detail = f": {text[:300]}" if text else ""
        raise HomeAssistantError(f"Lumo did not return a valid PNG image from generate_image{detail}")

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
