"""Server tools are opt-in and their SSE events never execute HA tools."""

import asyncio
import json
import tempfile
from types import SimpleNamespace

import httpx
import openai
import pytest
from homeassistant import loader
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from custom_components.lumo.const import CONF_SERVER_TOOLS, SERVER_TOOLS
from custom_components.lumo.conversation import as_tool_result
from custom_components.lumo.entity import LumoBaseLLMEntity, LumoStreamState, _transform_stream


def sse(event, data):
    return (f"event: {event}\n" if event else "") + f"data: {json.dumps(data)}\n\n"


def text_chunk():
    return {
        "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "lumo-max",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Done."}, "finish_reason": "stop"}],
    }


def client_for(body, requests=None):
    async def handle(request):
        if requests is not None:
            requests.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    return openai.AsyncOpenAI(api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))


def test_recorded_sse_events_are_progress_and_images_are_collected():
    async def main():
        body = "".join([
            sse("chat.tool_call", {"id": "s1", "name": "web_search", "arguments": {"query": "Budapest"}}),
            sse("chat.tool_result", {"id": "s1", "result": ["a page"]}),
            sse("lumo.image_data", {"data": "cG5n", "mime_type": "image/png"}),
            sse("future.event", {"choices": [{"bad": "ignored"}]}),
            "event: future.non_json\ndata: opaque payload\n\n",
            sse(None, {"id": "no-choices"}),
            sse("chat.completion.chunk", text_chunk()),
            "data: [DONE]\n\n",
        ])
        async with client_for(body) as client:
            stream = await client.chat.completions.create(model="lumo-max", messages=[], stream=True)
            state = LumoStreamState()
            deltas = [delta async for delta in _transform_stream(SimpleNamespace(), stream, "e", state)]
            assert deltas == [
                {"role": "assistant"},
                {"thinking_content": "Searching the web: Budapest\n"},
                {"thinking_content": "Finished web search.\n"},
                {"content": "Done."},
            ]
            assert state.image_data == [{"data": "cG5n", "mime_type": "image/png"}]
            assert stream.response.is_closed

    asyncio.run(main())


@pytest.mark.parametrize("event,data", [
    ("chat.tool_call", {"id": "x", "function": {"name": "weather", "arguments": '{"location":"Budapest"}'}}),
    ("chat.tool_call", {"name": "web_extract", "arguments": "bad json"}),
    ("chat.tool_call", {"name": None, "arguments": []}),
    ("chat.tool_result", {"id": "unknown"}),
    ("chat.tool_result", {"id": "s1", "error": {"message": "Search failed"}}),
    ("chat.tool_call", None),
    ("lumo.image_data", {"data": "cG5n"}),
    ("future.event", {"tool_calls": [{"name": "never_execute"}]}),
])
def test_optional_events_without_collector_do_not_break_text(event, data):
    async def main():
        async with client_for(sse(event, data) + sse(None, text_chunk())) as client:
            stream = await client.chat.completions.create(model="lumo-max", messages=[], stream=True)
            deltas = [d async for d in _transform_stream(SimpleNamespace(), stream, "e")]
            assert deltas[-1] == {"content": "Done."}
            assert not any("tool_calls" in d or d.get("role") == "tool_result" for d in deltas)

    asyncio.run(main())


@pytest.mark.parametrize("event", ["chat.tool_call", "chat.tool_result"])
def test_non_json_server_tool_events_are_skipped(event):
    async def main():
        body = f"event: {event}\ndata: not JSON\n\n" + sse(None, text_chunk())
        async with client_for(body) as client:
            stream = await client.chat.completions.create(model="lumo-max", messages=[], stream=True)
            deltas = [d async for d in _transform_stream(SimpleNamespace(), stream, "e")]
            assert deltas == [{"role": "assistant"}, {"content": "Done."}]

    asyncio.run(main())


def test_stream_adapter_preserves_sdk_options(monkeypatch):
    from custom_components.lumo.entity import _LumoStream

    original_init = _LumoStream.__init__
    captured = []

    def capture_init(self, **kwargs):
        captured.append(kwargs["options"])
        original_init(self, **kwargs)

    monkeypatch.setattr(_LumoStream, "__init__", capture_init)

    async def main():
        async with client_for(sse(None, text_chunk())) as client:
            stream = await client.chat.completions.create(model="lumo-max", messages=[], stream=True)
            assert stream._options is not None
            deltas = [d async for d in _transform_stream(SimpleNamespace(), stream, "e")]
            assert captured == [stream._options]
            assert captured[0] is stream._options
            assert deltas[-1] == {"content": "Done."}

    asyncio.run(main())


def test_stream_errors_still_raise():
    async def main():
        async with client_for(sse("error", {"error": {"message": "failed"}})) as client:
            stream = await client.chat.completions.create(model="lumo-max", messages=[], stream=True)
            with pytest.raises(openai.APIError, match="failed"):
                _ = [d async for d in _transform_stream(SimpleNamespace(), stream, "e")]
            assert stream.response.is_closed

    asyncio.run(main())


@pytest.mark.parametrize("selected", [None, [], SERVER_TOOLS, ["generate_image", "weather"]])
@pytest.mark.parametrize("ha_tools", [False, True, *SERVER_TOOLS])
def test_server_tools_only_when_selected(selected, ha_tools, caplog):
    async def main():
        hass = HomeAssistant(tempfile.mkdtemp())
        loader.async_setup(hass)
        requests = []
        try:
            body = (
                sse("chat.tool_call", {"id": "s1", "name": "weather"})
                + sse("chat.tool_result", {"id": "s1", "error": {"message": "Weather unavailable"}})
                + sse(None, text_chunk())
            )
            async with client_for(body, requests) as client:
                options = {} if selected is None else {CONF_SERVER_TOOLS: selected}
                entity = LumoBaseLLMEntity(
                    SimpleNamespace(entry_id="e", title="Lumo", runtime_data=client),
                    SimpleNamespace(subentry_id="s", title="Lumo", data=options),
                )
                entity.hass, entity.entity_id = hass, "conversation.lumo"
                log = conversation.ChatLog(hass, "cid")
                log.async_add_user_content(conversation.UserContent(content="hello"))
                if ha_tools:
                    tool = ReadOnlyTool()
                    if isinstance(ha_tools, str):
                        tool.name = ha_tools
                    log.llm_api = SimpleNamespace(tools=[tool], custom_serializer=None)
                await entity._async_handle_chat_log(log)
                assert len(requests) == 1
                assert not log.unresponded_tool_results
                assert log.content[-1].content == "Done."
                tools = requests[0].get("tools", [])
                assert [t for t in tools if "name" in t] == [
                    {"name": name} for name in selected or [] if name in SERVER_TOOLS and name != ha_tools
                ]
                assert len([t for t in tools if t.get("type") == "function"]) == int(bool(ha_tools))
                if isinstance(ha_tools, str):
                    assert tools[0]["function"]["name"] == ha_tools
                    if ha_tools in (selected or []):
                        assert f"server tool '{ha_tools}' was omitted" in caplog.text
                if not selected and not ha_tools:
                    assert "tools" not in requests[0]
        finally:
            await hass.async_stop(force=True)

    asyncio.run(main())


class ReadOnlyTool(llm.Tool):
    name = "read_status"
    description = "Read status"

    async def async_call(self, hass, tool_input, llm_context):
        return as_tool_result({"status": "ok"})


def test_retry_withholds_both_ha_and_server_tools(monkeypatch):
    monkeypatch.setattr("custom_components.lumo.entity.MAX_TOOL_ITERATIONS", 1)

    async def main():
        hass = HomeAssistant(tempfile.mkdtemp())
        loader.async_setup(hass)
        requests = []
        chunk = text_chunk()
        chunk["choices"][0] = {
            "index": 0, "finish_reason": "tool_calls", "delta": {"role": "assistant", "tool_calls": [{
                "index": 0, "id": "t", "type": "function", "function": {"name": "read_status", "arguments": "{}"}
            }]}
        }

        async def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=sse(None, chunk if len(requests) == 1 else text_chunk()))

        try:
            async with openai.AsyncOpenAI(api_key="test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle))) as client:
                entity = LumoBaseLLMEntity(
                    SimpleNamespace(entry_id="e", title="Lumo", runtime_data=client),
                    SimpleNamespace(subentry_id="s", title="Lumo", data={CONF_SERVER_TOOLS: ["weather"]}),
                )
                entity.hass, entity.entity_id = hass, "conversation.lumo"
                log = conversation.ChatLog(hass, "cid")
                log.async_add_user_content(conversation.UserContent(content="hello"))
                tool = ReadOnlyTool()

                async def call(tool_input):
                    return await tool.async_call(hass, tool_input, None)

                log.llm_api = SimpleNamespace(tools=[tool], custom_serializer=None, async_call_tool=call)
                await entity._async_handle_chat_log(log)
                assert requests[0]["tools"][-1] == {"name": "weather"}
                assert "tools" not in requests[1]
                assert log.content[-1].content == "Done."
        finally:
            await hass.async_stop(force=True)

    asyncio.run(main())


def test_custom_conversation_form_offers_only_read_only_server_tools():
    from custom_components.lumo.config_flow import LumoSubentryFlowHandler

    async def main():
        flow = LumoSubentryFlowHandler()
        flow.options = {CONF_SERVER_TOOLS: ["weather"]}
        flow.handler = ("entry", "conversation")
        result = await flow.async_step_model()
        schema = result["data_schema"].schema
        key = next(k for k in schema if k.schema == CONF_SERVER_TOOLS)
        assert key.default() == []
        assert key.description["suggested_value"] == ["weather"]
        assert schema[key].config["options"] == SERVER_TOOLS
        assert schema[key].config["multiple"] is True

    asyncio.run(main())
