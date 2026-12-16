"""Tests for the get_entity_state example function.

It dumps every attribute of an entity, so the token-bearing ones a camera or media player
carries (access_token, and entity_picture, which embeds it) are left out.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path

import yaml

from homeassistant.core import HomeAssistant

from custom_components.lumo.helpers import get_function_executor

README = Path(__file__).parent.parent / "examples" / "function" / "get_entity_state" / "README.md"


def entity_state(entity_id: str, attributes: dict) -> dict:
    async def main() -> str:
        hass = HomeAssistant(tempfile.mkdtemp())
        try:
            hass.states.async_set(entity_id, "idle", attributes)
            function = yaml.safe_load(re.search(r"```yaml\n(.*?)```", README.read_text(), re.S).group(1))[0]["function"]
            executor = get_function_executor(function["type"])
            return await executor.execute(hass, executor.to_arguments(function), {"entity_ids": [entity_id]}, None, [])
        finally:
            await hass.async_stop(force=True)

    return json.loads(asyncio.run(main()).strip().split(": ", 1)[1])


def test_token_bearing_attributes_are_left_out_and_the_rest_kept() -> None:
    result = entity_state(
        "camera.door",
        {"access_token": "abc", "entity_picture": "/api/camera_proxy/camera.door?token=abc", "brand": "Acme"},
    )
    assert result["state"] == "idle"
    assert result["attributes"] == {"brand": "Acme"}
