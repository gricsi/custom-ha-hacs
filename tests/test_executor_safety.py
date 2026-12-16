"""Executor fixes: no automation writing, no shared-config mutation, off-loop capped SQLite,
an emptied entities cache when nothing is exposed, and no function results in the log."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm

import custom_components.lumo.helpers as helpers
from custom_components.lumo.api import FlexAssistAPI
from custom_components.lumo.conversation import CustomFunctionTool
from custom_components.lumo.exceptions import NativeNotFound
from custom_components.lumo.helpers import MAX_SQLITE_ROWS, NativeFunctionExecutor, SqliteFunctionExecutor


def run(body):
    async def main():
        hass = HomeAssistant(tempfile.mkdtemp())
        try:
            return await body(hass)
        finally:
            await hass.async_stop(force=True)

    return asyncio.run(main())


def test_add_automation_is_gone(administrator):
    async def body(hass):
        user_input = administrator(hass)
        assert not hasattr(NativeFunctionExecutor, "add_automation")
        with pytest.raises(NativeNotFound):
            await NativeFunctionExecutor().execute(hass, {"name": "add_automation"}, {}, user_input, [])

    run(body)


def test_rest_calls_render_their_own_arguments_without_mutating_the_config(monkeypatch):
    rendered = []
    monkeypatch.setattr(helpers.rest, "create_rest_data_from_config", lambda hass, config: rendered.append(config))
    function = {
        "type": "rest",
        "resource_template": "https://example.com/{{ city }}",
        "payload_template": '{"q": "{{ city }}"}',
    }
    original = dict(function)

    async def body(hass):
        helpers._get_rest_data(hass, function, {"city": "bern"})
        helpers._get_rest_data(hass, function, {"city": "geneva"})

    run(body)
    assert [c["resource"] for c in rendered] == ["https://example.com/bern", "https://example.com/geneva"]
    assert [c["payload"] for c in rendered] == ['{"q": "bern"}', '{"q": "geneva"}']
    assert function == original


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "db.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (n INTEGER)")
        conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(MAX_SQLITE_ROWS + 5)])
    return f"file:{path}"


def sqlite_call(function, arguments=None):
    threads = []
    original = helpers._run_sqlite_query

    def spy(*args):
        threads.append(threading.current_thread())
        return original(*args)

    async def body(hass):
        helpers._run_sqlite_query = spy
        try:
            return await SqliteFunctionExecutor().execute(hass, function, arguments or {}, None, [])
        finally:
            helpers._run_sqlite_query = original

    result = run(body)
    assert threads and threads[0] is not threading.main_thread()
    return result


def test_sqlite_runs_off_the_loop_and_caps_rows(database):
    result = sqlite_call({"db_url": database, "query": "SELECT n FROM t ORDER BY n"})
    assert len(result["rows"]) == MAX_SQLITE_ROWS
    assert result["rows"][0] == {"n": 0}
    assert str(MAX_SQLITE_ROWS) in result["truncated"]


def test_sqlite_under_the_cap_returns_a_plain_list(database):
    assert sqlite_call({"db_url": database, "query": "SELECT n FROM t WHERE n < {{ limit }}"}, {"limit": 2}) == [
        {"n": 0},
        {"n": 1},
    ]


@pytest.mark.parametrize(("where", "expected"), [("n = 3", {"n": 3}), ("n < 0", None)])
def test_sqlite_single(database, where, expected):
    assert sqlite_call({"db_url": database, "query": f"SELECT n FROM t WHERE {where}", "single": True}) == expected


def test_sqlite_is_read_only(database):
    with pytest.raises(sqlite3.OperationalError):
        sqlite_call({"db_url": database, "query": "DELETE FROM t"})


def test_entities_cache_empties_when_nothing_is_exposed(monkeypatch):
    from homeassistant.components.homeassistant import exposed_entities

    monkeypatch.setattr(exposed_entities, "async_should_expose", lambda hass, assistant, entity_id: False)

    async def body(hass):
        api = object.__new__(FlexAssistAPI)
        api.hass = hass
        api._entities_cache = {"exposed:1": (time.time(), "entity_id,name\nlight.old,Old")}
        api._cache_lock = asyncio.Lock()
        hass.states.async_set("light.old", "on")
        await api._refresh_all_caches()
        assert api._cached_entities_prompt() is None

    run(body)


def test_function_results_are_not_logged(caplog):
    tool = CustomFunctionTool(
        {"name": "secret_lookup"},
        {"type": "template", "value_template": "s3cr3t-value"},
        get_user_input=lambda: SimpleNamespace(context=Context()),
    )

    async def body(hass):
        with caplog.at_level(logging.DEBUG, logger="custom_components.lumo"):
            await tool.async_call(hass, llm.ToolInput(tool_name="secret_lookup", tool_args={}), None)

    run(body)
    assert "secret_lookup returned 12 characters" in caplog.text
    assert "s3cr3t-value" not in caplog.text
