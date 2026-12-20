"""Base entity for Lumo.

Lumo exposes a single OpenAI-compatible surface: GET /models and POST
/chat/completions. There is no Responses API (POST /responses returns 404), so
everything here is built on client.chat.completions.create rather than the
client.responses.create that upstream OmniConv uses.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from itertools import chain, pairwise
from mimetypes import guess_file_type
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson

import openai
import voluptuous as vol
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import llm
from homeassistant.helpers.entity import Entity
from homeassistant.util import slugify
from openai._streaming import AsyncStream, ServerSentEvent
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionChunk,
    ChatCompletionContentPartParam,
    ChatCompletionFunctionToolParam,
    ChatCompletionMessageFunctionToolCallParam,
    ChatCompletionMessageParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionToolMessageParam,
    ChatCompletionUserMessageParam,
)

try:
    # Home Assistant core ships probatio (an install_requires of the
    # homeassistant package itself) and core's own openai_conversation uses it
    # to turn a voluptuous tool schema into JSON Schema. voluptuous-openapi,
    # which upstream OmniConv imports, is not installed by core or by any core
    # integration -- importing it is what breaks the config flow on 2026.x.
    from probatio import to_openapi as _to_openapi
except ImportError:  # pragma: no cover - older Home Assistant
    from voluptuous_openapi import convert as _to_openapi

from .const import (
    CONF_CHAT_MODEL,
    CONF_CONTEXT_THRESHOLD,
    CONF_MAX_TOKENS,
    CONF_PERFORMANCE_TRACING,
    CONF_REASONING_EFFORT,
    CONF_SERVER_TOOLS,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    DOMAIN,
    LOGGER,
    LUMO_ERROR_CODE_KEY,
    LUMO_ERROR_MESSAGE_KEY,
    RECOMMENDED_CHAT_MODEL,
    RECOMMENDED_MAX_TOKENS,
    RECOMMENDED_REASONING_EFFORT,
    RECOMMENDED_TEMPERATURE,
    RECOMMENDED_TOP_P,
    SERVER_TOOLS,
    DEFAULT_CONTEXT_THRESHOLD,
)

from .sensor import async_record_usage

if TYPE_CHECKING:
    from . import LumoConfigEntry

MAX_TOOL_ITERATIONS = 10
MAX_IMAGES_PER_REQUEST = 10  # Lumo's documented limit

# Warn once the account is within this many requests of its per-window quota.
# Lumo reports the remaining budget on every usage payload as
# usage.remaining_limits = {"lite": N, "max": N, "images": N}.
LOW_QUOTA_THRESHOLD = 3


class PerformanceTracker:
    """Track performance metrics for conversation processing."""

    def __init__(self, enabled: bool = False):
        """Initialize performance tracker."""
        self.enabled = enabled
        self.start_time = time.time()
        self.checkpoints: list[tuple[str, float]] = []
        self.last_checkpoint = self.start_time

    def checkpoint(self, name: str) -> None:
        """Record a checkpoint with elapsed time since last checkpoint."""
        if not self.enabled:
            return

        current_time = time.time()
        elapsed = current_time - self.last_checkpoint
        self.checkpoints.append((name, elapsed))
        self.last_checkpoint = current_time

        LOGGER.info("⏱️  %s: %.3fs", name, elapsed)

    def summary(self) -> None:
        """Log a summary of all checkpoints."""
        if not self.enabled or not self.checkpoints:
            return

        total_time = time.time() - self.start_time
        LOGGER.info("=" * 80)
        LOGGER.info("PERFORMANCE SUMMARY - Total: %.3fs", total_time)
        LOGGER.info("=" * 80)

        for name, elapsed in self.checkpoints:
            percentage = (elapsed / total_time) * 100 if total_time > 0 else 0
            LOGGER.info("  %s: %.3fs (%.1f%%)", name, elapsed, percentage)

        LOGGER.info("=" * 80)


def _set_repair_issue(hass: HomeAssistant, entry: LumoConfigEntry, active: str | None) -> None:
    """Raise the `active` repair issue for the entry and remove the others; None removes all.

    These are what a user can act on: a rejected key (Reconfigure) or a spent quota
    (wait for the window, or add a key). Anything else is transient and stays in the log.
    """
    for key, severity in (("invalid_api_key", ir.IssueSeverity.ERROR), ("quota_exhausted", ir.IssueSeverity.WARNING)):
        issue_id = f"{key}_{entry.entry_id}"
        if key == active:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=severity,
                translation_key=key,
                translation_placeholders={"title": entry.title},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def lumo_error_detail(err: openai.APIStatusError) -> str:
    """Unwrap Proton's error envelope into something readable.

    Proton answers with {"Code": 2000, "Error": "...", "Details": {...}} where
    the OpenAI SDK expects {"error": {"message": ..., "type": ...}}. The SDK
    therefore leaves err.type as None and stringifies the whole body into
    err.message, so we pull the fields out ourselves.
    """
    body = err.body
    if isinstance(body, dict):
        message = body.get(LUMO_ERROR_MESSAGE_KEY)
        code = body.get(LUMO_ERROR_CODE_KEY)
        if message:
            return f"{message} (Proton code {code})" if code is not None else str(message)
    return str(err)


def _log_remaining_limits(usage: Any) -> None:
    """Log Lumo's per-window request budget, loudly when it is nearly spent."""
    limits = getattr(usage, "remaining_limits", None)
    if not isinstance(limits, dict):
        return

    category = getattr(usage, "applied_limit_category", None)
    remaining = limits.get(category) if category else None

    if isinstance(remaining, int) and remaining <= LOW_QUOTA_THRESHOLD:
        LOGGER.warning(
            "Lumo quota nearly exhausted: %s requests left on the '%s' tier (%s)",
            remaining,
            category,
            limits,
        )
    else:
        LOGGER.debug("Lumo remaining limits: %s (applied: %s)", limits, category)


def _format_structured_output(schema: vol.Schema, llm_api: llm.APIInstance | None) -> dict[str, Any]:
    """Convert a voluptuous schema into a JSON schema for response_format.

    Deliberately minimal: unlike the OpenAI Responses API, Lumo does not enforce
    strict decoding, so rewriting optional properties into required nullable ones
    (as upstream OmniConv does) only makes the model emit nulls.
    """
    return _to_openapi(
        schema,
        custom_serializer=(llm_api.custom_serializer if llm_api else llm.selector_serializer),
    )


def _serialize_json(obj: Any) -> str:
    """Serialize object to JSON using orjson for better performance."""
    return orjson.dumps(obj).decode("utf-8")


def _format_tool(tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None) -> ChatCompletionFunctionToolParam:
    """Format a HA tool as a chat-completions function tool."""
    # CustomFunctionTool carries the YAML spec's `parameters` block verbatim in
    # raw_parameters: it is already JSON Schema, so converting it would be wrong.
    # Core's own tools describe themselves with a voluptuous schema and do need it.
    raw_parameters = getattr(tool, "raw_parameters", None)
    return ChatCompletionFunctionToolParam(
        type="function",
        function={
            "name": tool.name,
            "description": tool.description or "",
            "parameters": (
                raw_parameters
                if raw_parameters is not None
                else _to_openapi(tool.parameters, custom_serializer=custom_serializer)
            ),
        },
    )


def tool_result_data(content: Any) -> Any:
    """Return a tool result's payload: `.result.data` from 2026.10, `.tool_result` before."""
    result = getattr(content, "result", None)
    return content.tool_result if result is None else result.data


def trim_messages(messages: list[ChatCompletionMessageParam], threshold: int) -> list[ChatCompletionMessageParam]:
    """Drop the oldest turns until the conversation is estimated under `threshold` tokens.

    The estimate is four characters to a token, which is close enough to keep a long
    conversation (or a restored history) from crowding out the current turn. Earlier turns
    first lose their tool calls and results, which are usually most of the size: a turn that
    read the whole house would otherwise be dropped together with its question and answer,
    leaving the next "and does that make sense?" with nothing to refer to. Only then do whole
    turns go, oldest first. Each call goes with its result, so the request stays valid; the
    current turn is kept whole even if it alone is over. System messages are never dropped
    and not counted: exposed entities can make the prompt alone exceed the threshold, which
    would otherwise discard all history every turn. Zero disables trimming.
    """
    system = [m for m in messages if m["role"] == "system"]
    conversation_only = [m for m in messages if m["role"] != "system"]
    turn_starts = [i for i, m in enumerate(conversation_only) if m["role"] == "user"]

    def fits(kept: list[ChatCompletionMessageParam]) -> bool:
        return len(_serialize_json(kept)) // 4 <= threshold

    if not threshold or not turn_starts or fits(conversation_only):
        return messages
    current = conversation_only[turn_starts[-1] :]
    earlier = [_text_only(conversation_only[a:b]) for a, b in pairwise(turn_starts)]
    while earlier and not fits([*chain.from_iterable(earlier), *current]):
        earlier.pop(0)
    return [*system, *chain.from_iterable(earlier), *current]


def _text_only(turn: list[ChatCompletionMessageParam]) -> list[ChatCompletionMessageParam]:
    """A finished turn without its tool calls and results: what was asked and what was said."""
    kept: list[ChatCompletionMessageParam] = []
    for message in turn:
        if message["role"] == "tool":
            continue
        if message["role"] == "assistant" and message.get("tool_calls"):
            if not message.get("content"):
                continue
            kept.append(ChatCompletionAssistantMessageParam(role="assistant", content=message["content"]))
            continue
        kept.append(message)
    return kept


def _convert_content_to_messages(
    chat_content: list[conversation.Content],
) -> list[ChatCompletionMessageParam]:
    """Convert the HA chat log into chat-completions messages."""
    messages: list[ChatCompletionMessageParam] = []

    for content in chat_content:
        if isinstance(content, conversation.ToolResultContent):
            messages.append(
                ChatCompletionToolMessageParam(
                    role="tool",
                    tool_call_id=content.tool_call_id,
                    content=_serialize_json(tool_result_data(content)),
                )
            )
            continue

        if isinstance(content, conversation.AssistantContent):
            assistant: ChatCompletionAssistantMessageParam = {
                "role": "assistant",
                "content": content.content,
            }
            if content.tool_calls:
                assistant["tool_calls"] = [
                    ChatCompletionMessageFunctionToolCallParam(
                        id=tool_call.id,
                        type="function",
                        function={
                            "name": tool_call.tool_name,
                            "arguments": _serialize_json(tool_call.tool_args),
                        },
                    )
                    for tool_call in content.tool_calls
                ]
            # A turn that produced only reasoning is not a valid message.
            if assistant["content"] or assistant.get("tool_calls"):
                messages.append(assistant)
            continue

        if not content.content:
            continue

        if content.role == "system":
            messages.append(ChatCompletionSystemMessageParam(role="system", content=content.content))
        else:
            messages.append(ChatCompletionUserMessageParam(role="user", content=content.content))

    return messages


class _LumoStream(AsyncStream[ChatCompletionChunk]):
    """Preserve event names the SDK strips when yielding their payloads."""

    async def _iter_events(self) -> AsyncGenerator[ServerSentEvent]:
        async for event in super()._iter_events():
            if event.event not in (None, "message", "chat.completion.chunk", "error") and not event.data.startswith(
                "[DONE]"
            ):
                if event.event not in ("chat.tool_call", "chat.tool_result", "lumo.image_data"):
                    continue
                try:
                    data = event.json()
                except json.JSONDecodeError:
                    if event.event in ("chat.tool_call", "chat.tool_result"):
                        continue
                    raise
                yield ServerSentEvent(data=json.dumps({"event": event.event, "data": data}))
            else:
                yield event


@dataclass
class LumoStreamState:
    """Optional image-event collector for consumers that can render images."""

    image_data: list[dict[str, Any]] = field(default_factory=list)
    image_handler: Callable[[dict[str, Any]], None] | None = None


def _server_tool_progress(event: str, data: dict[str, Any], calls: dict[str, str]) -> str:
    """Describe server execution without creating an HA tool call."""
    function = data.get("function")
    function = function if isinstance(function, dict) else data
    name = function.get("name") or calls.get(str(data.get("id")), "tool")
    name = name if isinstance(name, str) else "tool"
    if event == "chat.tool_result":
        calls.pop(str(data.get("id")), None)
        return f"Finished {name.replace('_', ' ')}.\n"
    calls[str(data.get("id"))] = name
    label = {"web_search": "Searching the web", "web_extract": "Reading web page", "weather": "Checking weather"}.get(
        name, f"Running {name.replace('_', ' ')}"
    )
    arguments = function.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = {}
    detail = ""
    if isinstance(arguments, dict):
        detail = next((arguments[k] for k in ("query", "url", "location") if isinstance(arguments.get(k), str)), "")
    return f"{label}{': ' + detail[:200] if detail else ''}\n"


async def _transform_stream(
    chat_log: conversation.ChatLog,
    stream: AsyncStream[ChatCompletionChunk],
    entry_id: str,
    state: LumoStreamState | None = None,
    *,
    allow_client_tools: bool = True,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict | conversation.ToolResultContentDeltaDict]:
    """Transform a Lumo chat-completions delta stream into HA format."""
    # index -> partial tool call. Lumo currently emits a complete tool call in a
    # single chunk, but the OpenAI wire format allows arguments to arrive as
    # fragments across chunks, so accumulate either way.
    pending_tool_calls: dict[int, dict[str, str]] = {}
    started = False
    server_calls: dict[str, str] = {}
    if isinstance(stream, AsyncStream):
        stream = _LumoStream(
            cast_to=ChatCompletionChunk, response=stream.response, client=stream._client, options=stream._options
        )

    # Tool calls whose arguments were not JSON, answered after the assistant message.
    rejected: list[conversation.ToolResultContentDeltaDict] = []

    def flush_tool_calls() -> list[llm.ToolInput]:
        tool_inputs: list[llm.ToolInput] = []
        for index in sorted(pending_tool_calls):
            call = pending_tool_calls[index]
            raw_arguments = call["arguments"] or "{}"
            try:
                tool_args = json.loads(raw_arguments)
            except json.JSONDecodeError as err:
                # This used to fail the whole turn. External means core will not run it,
                # not even with empty arguments; the error result below lets the model
                # see what went wrong and resend the call.
                LOGGER.warning("Lumo sent malformed arguments for tool %s: %s", call["name"], raw_arguments)
                tool_inputs.append(llm.ToolInput(id=call["id"], tool_name=call["name"], tool_args={}, external=True))
                rejected.append(
                    _tool_result_delta(
                        call["id"],
                        call["name"],
                        {"error": f"The arguments were not valid JSON ({err}). Resend the call with valid JSON."},
                    )
                )
                continue
            tool_inputs.append(
                llm.ToolInput(
                    id=call["id"],
                    tool_name=call["name"],
                    tool_args=tool_args,
                )
            )
        pending_tool_calls.clear()
        return tool_inputs

    async for chunk in stream:
        event = getattr(chunk, "event", None) or getattr(chunk, "object", None)
        if event and event != "chat.completion.chunk":
            data = getattr(chunk, "data", None)
            if not isinstance(data, dict):
                data = chunk.model_dump() if hasattr(chunk, "model_dump") else {}
            if event in ("chat.tool_call", "chat.tool_result"):
                # Known gap against Lumo's docs: server calls/results are progress only,
                # not replayed in history.
                if not started:
                    yield {"role": "assistant"}
                    started = True
                yield {"thinking_content": _server_tool_progress(event, data, server_calls)}
            elif event == "lumo.image_data" and state is not None:
                if state.image_handler is not None:
                    state.image_handler(data)
                else:
                    state.image_data.append(data)
            continue

        LOGGER.debug("Received chunk: %s", chunk)

        if getattr(chunk, "usage", None) is not None:
            chat_log.async_trace(
                {
                    "stats": {
                        "input_tokens": chunk.usage.prompt_tokens,
                        "output_tokens": chunk.usage.completion_tokens,
                    }
                }
            )
            _log_remaining_limits(chunk.usage)
            async_record_usage(chat_log.hass, entry_id, chunk.usage)

        if not getattr(chunk, "choices", None):
            continue

        choice = chunk.choices[0]
        delta = choice.delta

        if delta is not None:
            # Lumo returns its reasoning trace on a non-standard `reasoning`
            # field. The SDK keeps unknown fields (extra="allow").
            reasoning = getattr(delta, "reasoning", None)

            if not started and (delta.role or delta.content or delta.tool_calls or reasoning):
                yield {"role": "assistant"}
                started = True

            if delta.refusal:
                raise HomeAssistantError(f"Lumo refused the request: {delta.refusal}")

            if reasoning:
                yield {"thinking_content": reasoning}

            if delta.content:
                yield {"content": delta.content}

            for tool_call in delta.tool_calls or []:
                if not allow_client_tools:
                    continue
                slot = pending_tool_calls.setdefault(tool_call.index, {"id": "", "name": "", "arguments": ""})
                if tool_call.id:
                    slot["id"] = tool_call.id
                if tool_call.function:
                    if tool_call.function.name:
                        slot["name"] = tool_call.function.name
                    if tool_call.function.arguments:
                        slot["arguments"] += tool_call.function.arguments

        if choice.finish_reason:
            if choice.finish_reason == "length":
                LOGGER.warning(
                    "Lumo stopped at the max_tokens limit; the answer is truncated. "
                    "Raise 'Maximum tokens to return in response' in the subentry options."
                )
            elif choice.finish_reason == "content_filter":
                raise HomeAssistantError("Lumo stopped the response: content filter triggered")

            if pending_tool_calls:
                if not started:
                    yield {"role": "assistant"}
                    started = True
                yield {"tool_calls": flush_tool_calls()}

    # The stream ended without a terminal finish_reason.
    if pending_tool_calls:
        if not started:
            yield {"role": "assistant"}
        yield {"tool_calls": flush_tool_calls()}

    for result in rejected:
        yield result


def _tool_result_delta(tool_call_id: str, tool_name: str, data: dict[str, Any]) -> dict[str, Any]:
    """An error result for a tool call core did not run.

    2026.10 reads `result`, an llm.ToolResult, and warns about `tool_result`; earlier cores
    read only `tool_result`. Both are set, so each finds the one it expects.
    """
    delta: dict[str, Any] = {
        "role": "tool_result",
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "tool_result": data,
    }
    if (result_cls := getattr(llm, "ToolResult", None)) is not None:
        delta["result"] = result_cls(data=data, error=True)
    return delta


class LumoBaseLLMEntity(Entity):
    """Lumo base LLM entity."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: LumoConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
        self.entry = entry
        self.subentry = subentry
        self._attr_unique_id = subentry.subentry_id
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Proton",
            model=subentry.data.get(CONF_CHAT_MODEL, RECOMMENDED_CHAT_MODEL),
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        self._cached_formatted_tools: list[ChatCompletionFunctionToolParam] | None = None

    def _lumo_error(self, err: openai.OpenAIError) -> HomeAssistantError:
        """Log a failed request, raise the repair issue it calls for, and say what went wrong."""
        if isinstance(err, openai.RateLimitError):
            detail = lumo_error_detail(err)
            LOGGER.error("Rate limited by Lumo: %s", detail)
            _set_repair_issue(self.hass, self.entry, "quota_exhausted")
            return HomeAssistantError(f"Lumo rate limit reached: {detail}")
        if isinstance(err, openai.AuthenticationError):
            detail = lumo_error_detail(err)
            LOGGER.error("Lumo rejected the API key: %s", detail)
            _set_repair_issue(self.hass, self.entry, "invalid_api_key")
            return HomeAssistantError(f"Lumo authentication failed: {detail}")
        if isinstance(err, openai.APIStatusError):
            detail = lumo_error_detail(err)
            LOGGER.error("Error talking to Lumo (HTTP %s): %s", err.status_code, detail)
            return HomeAssistantError(f"Error talking to Lumo: {detail}")
        LOGGER.error("Error talking to Lumo: %s", err)
        return HomeAssistantError("Error talking to Lumo")

    async def _async_handle_chat_log(
        self,
        chat_log: conversation.ChatLog,
        structure_name: str | None = None,
        structure: vol.Schema | None = None,
        *,
        tools: list[dict[str, Any]] | None = None,
        stream_state: LumoStreamState | None = None,
        single_request: bool = False,
    ) -> None:
        """Generate an answer for the chat log."""
        options = self.subentry.data

        perf = PerformanceTracker(enabled=options.get(CONF_PERFORMANCE_TRACING, False))
        perf.checkpoint("Start _async_handle_chat_log")

        messages = _convert_content_to_messages(chat_log.content)
        messages = trim_messages(messages, options.get(CONF_CONTEXT_THRESHOLD, DEFAULT_CONTEXT_THRESHOLD))
        perf.checkpoint("Convert chat content to chat-completions format")

        model_args: dict[str, Any] = {
            "model": options.get(CONF_CHAT_MODEL, RECOMMENDED_CHAT_MODEL),
            "messages": messages,
            "max_tokens": options.get(CONF_MAX_TOKENS, RECOMMENDED_MAX_TOKENS),
            "top_p": options.get(CONF_TOP_P, RECOMMENDED_TOP_P),
            "temperature": options.get(CONF_TEMPERATURE, RECOMMENDED_TEMPERATURE),
            "user": chat_log.conversation_id,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        if reasoning_effort := options.get(CONF_REASONING_EFFORT, RECOMMENDED_REASONING_EFFORT):
            model_args["reasoning_effort"] = reasoning_effort

        perf.checkpoint("Build model args")

        if tools is None and chat_log.llm_api:
            # Schemas and serializers can change without a tool being renamed.
            # Formatting is cheap compared with the request and avoids stale schemas.
            self._cached_formatted_tools = [
                _format_tool(tool, chat_log.llm_api.custom_serializer) for tool in chat_log.llm_api.tools
            ]

            if self._cached_formatted_tools:
                model_args["tools"] = list(self._cached_formatted_tools)
            else:
                # Core builds Assist's control tools from the set of exposed
                # domains, so with nothing exposed the model is handed no tools
                # at all and answers "I can't control your devices" from general
                # knowledge. That reads as a broken integration, so say why.
                LOGGER.warning(
                    "Lumo has an LLM API attached but no tools to call, so it cannot control "
                    "anything. Expose entities under Settings > Voice assistants > Expose."
                )

        function_names = {tool["function"]["name"] for tool in model_args.get("tools", [])}
        for name in options.get(CONF_SERVER_TOOLS, []):
            if name not in SERVER_TOOLS:
                continue
            if name in function_names:
                LOGGER.warning("Lumo server tool '%s' was omitted because a custom function has the same name", name)
                continue
            model_args.setdefault("tools", []).append({"name": name})

        if tools is not None:
            model_args["tools"] = tools

        perf.checkpoint(f"Format tools ({len(model_args.get('tools', []))} tools)")

        files = await _attach_images(self.hass, chat_log.content, messages)
        perf.checkpoint(f"Process attachments ({files} files)")

        if structure and structure_name:
            model_args["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": slugify(structure_name),
                    "schema": _format_structured_output(structure, chat_log.llm_api),
                    "strict": False,
                },
            }

        client = self.entry.runtime_data

        perf.checkpoint("Prepare API request")

        for _iteration in range(MAX_TOOL_ITERATIONS):
            perf.checkpoint(f"Start iteration {_iteration + 1}/{MAX_TOOL_ITERATIONS}")

            try:
                stream = await client.chat.completions.create(**model_args)

                perf.checkpoint("Lumo API call completed, start streaming")

                messages.extend(
                    _convert_content_to_messages(
                        [
                            content
                            async for content in chat_log.async_add_delta_content_stream(
                                self.entity_id,
                                _transform_stream(
                                    chat_log, stream, self.entry.entry_id, stream_state,
                                    allow_client_tools=not single_request,
                                ),
                            )
                        ]
                    )
                )

                perf.checkpoint("Streaming & content conversion completed")
            except openai.OpenAIError as err:
                raise self._lumo_error(err) from err

            if single_request or not chat_log.unresponded_tool_results:
                perf.checkpoint("No more tool calls, conversation complete")
                break

        if not single_request and chat_log.unresponded_tool_results:
            # The loop ran out of iterations with a tool result as the last entry.
            # Home Assistant requires the log to end on assistant content and
            # otherwise fails the turn with "Last content in chat log is not an
            # AssistantContent", which tells the user nothing. Usually this means
            # a tool kept failing and the model kept retrying it, so ask once more
            # with tools withheld to force a plain-text answer.
            LOGGER.warning(
                "Lumo still wanted to call tools after %s iterations. Retrying once with tools "
                "disabled so the turn can finish; check the log above for a failing tool",
                MAX_TOOL_ITERATIONS,
            )
            final_args = {k: v for k, v in model_args.items() if k != "tools"}
            try:
                stream = await client.chat.completions.create(**final_args)
                async for _content in chat_log.async_add_delta_content_stream(
                    self.entity_id, _transform_stream(chat_log, stream, self.entry.entry_id, stream_state)
                ):
                    pass
            except openai.OpenAIError as err:
                raise self._lumo_error(err) from err

            if chat_log.unresponded_tool_results:
                raise HomeAssistantError(
                    "Lumo did not produce an answer: it kept requesting tools that never satisfied "
                    "it. The most likely cause is a custom function raising an error on every call."
                )

        _set_repair_issue(self.hass, self.entry, None)
        perf.summary()


def _is_image(attachment: conversation.Attachment) -> bool:
    mime_type = attachment.mime_type or guess_file_type(attachment.path)[0]
    return bool(mime_type and mime_type.startswith("image/"))


async def _attach_images(
    hass: HomeAssistant,
    chat_content: list[conversation.Content],
    messages: list[ChatCompletionMessageParam],
) -> int:
    """Attach the images of the user turns still in `messages`; return how many.

    Earlier turns keep their pictures so a follow-up can still refer to them, newest first up
    to Lumo's per-request image limit. Only the latest turn's attachments can fail the request:
    an earlier one's file may be gone (a temporary snapshot) or already failed its own turn.
    """
    latest = chat_content[-1]
    users = [c for c in chat_content if isinstance(c, conversation.UserContent) and c.content]
    user_messages = [m for m in messages if m["role"] == "user"]

    def usable(content: conversation.UserContent) -> list[conversation.Attachment]:
        if content is latest:
            # Validate all of them, not just the newest ones the limit keeps.
            for a in content.attachments:
                if not _is_image(a):
                    raise HomeAssistantError(f"Lumo only accepts images as attachments; `{a.path}` is not an image")
            return list(content.attachments)
        return [a for a in content.attachments if _is_image(a) and a.path.exists()]

    budget = MAX_IMAGES_PER_REQUEST
    for content, message in zip(reversed(users), reversed(user_messages)):
        if budget <= 0:
            break
        if not content.attachments:
            continue
        attachments = (await hass.async_add_executor_job(usable, content))[-budget:]
        if not attachments:
            continue
        files = await async_prepare_files_for_prompt(hass, [(a.path, a.mime_type) for a in attachments])
        assert isinstance(message["content"], str)
        message["content"] = [{"type": "text", "text": message["content"]}, *files]
        budget -= len(files)
    return MAX_IMAGES_PER_REQUEST - budget


async def async_prepare_files_for_prompt(
    hass: HomeAssistant, files: list[tuple[Path, str | None]]
) -> list[ChatCompletionContentPartParam]:
    """Append files to a prompt.

    Caller needs to ensure that the files are allowed.

    Both Lumo models advertise vision. There is no file/document part on the
    chat-completions endpoint, so PDFs and other attachments are rejected.
    """

    def append_files_to_content() -> list[ChatCompletionContentPartParam]:
        content: list[ChatCompletionContentPartParam] = []

        for file_path, provided_mime_type in files:
            if not file_path.exists():
                raise HomeAssistantError(f"`{file_path}` does not exist")

            mime_type = provided_mime_type or guess_file_type(file_path)[0]

            if not mime_type or not mime_type.startswith("image/"):
                raise HomeAssistantError(f"Lumo only accepts images as attachments; `{file_path}` is not an image")

            base64_file = base64.b64encode(file_path.read_bytes()).decode("utf-8")

            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{base64_file}", "detail": "auto"},
                }
            )

        return content

    return await hass.async_add_executor_job(append_files_to_content)
