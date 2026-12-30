"""Tests for the read_dashboard native function.

Lumo can explain or improve a dashboard only if it can see the card layout. The dashboards
here are real LovelaceStorage objects on a real HomeAssistant, so a reshaped store breaks
these tests rather than passing silently.
"""

from __future__ import annotations

import asyncio
import tempfile
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.components.lovelace.dashboard import LovelaceStorage
from homeassistant.core import HomeAssistant

from custom_components.lumo.exceptions import DashboardNotFound
from custom_components.lumo.helpers import MAX_CONFIG_FILE_CHARS, NativeFunctionExecutor

HEATING = {"title": "Fűtés", "views": [{"cards": [{"type": "history-graph", "entities": ["sensor.boiler"]}]}]}


def read_dashboard(arguments: dict, default: dict | None = None):
    """Run read_dashboard against the auto-generated default and a stored 'futes' dashboard."""

    async def main():
        hass = HomeAssistant(tempfile.mkdtemp())
        try:
            overview = LovelaceStorage(hass, None)
            if default is not None:
                await overview.async_save(default)
            heating = LovelaceStorage(hass, {"id": "futes", "url_path": "futes", "title": "Fűtés", "mode": "storage"})
            await heating.async_save(HEATING)
            hass.data["lovelace"] = SimpleNamespace(dashboards={None: overview, "futes": heating})
            return await NativeFunctionExecutor().read_dashboard(hass, {}, arguments, None, [])
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(main())


def test_no_argument_lists_the_dashboards():
    assert read_dashboard({}) == {
        "dashboards": [
            {"dashboard": "lovelace", "title": "Overview", "mode": "storage"},
            {"dashboard": "futes", "title": "Fűtés", "mode": "storage"},
        ]
    }


def test_a_dashboard_comes_back_as_its_yaml():
    result = read_dashboard({"dashboard": "/Futes"})
    assert result["dashboard"] == "futes" and not result["auto_generated"] and not result["truncated"]
    assert yaml.safe_load(result["yaml"]) == HEATING


def test_an_auto_generated_default_says_so():
    assert read_dashboard({"dashboard": "lovelace"}) == {
        "dashboard": "lovelace",
        "auto_generated": True,
        "truncated": False,
        "yaml": "",
    }


def test_a_huge_dashboard_is_truncated():
    big = {"views": [{"cards": [{"type": "markdown", "content": "x" * (MAX_CONFIG_FILE_CHARS + 10)}]}]}
    result = read_dashboard({"dashboard": "lovelace"}, default=big)
    assert result["truncated"] and len(result["yaml"]) == MAX_CONFIG_FILE_CHARS


def test_an_unknown_dashboard_names_the_real_ones():
    with pytest.raises(DashboardNotFound, match="Dashboards are: lovelace, futes"):
        read_dashboard({"dashboard": "nincs"})
