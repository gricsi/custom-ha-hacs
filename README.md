# Lumo for Home Assistant

A Home Assistant conversation agent and AI Task provider backed by [Proton Lumo](https://lumo.proton.me).

Forked from [mLupine/OmniConv](https://github.com/mLupine/OmniConv), which is itself a rebase of
`extended_openai_conversation` onto the modern native Home Assistant integration. The fork exists
because Lumo and OpenAI do not share a wire protocol — see [What changed](#what-changed-from-omniconv).
Licensed MIT; see [NOTICE.md](NOTICE.md) for what is inherited from upstream and under what terms.

> **Status:** Proton now publishes [Lumo API developer docs](https://developer.proton.me/lumo-api).
> API access requires a plan that includes it — Lumo Ultra, Lumo business plans, or Proton Visionary —
> and credits; see [Proton's setup guide](https://proton.me/support/lumo-api-get-started).
> The base URL stays editable so a path change does not require a new release.

## Install

Requires **Home Assistant 2026.8.0+** and its supported Python runtime (**3.14.2+**).

On **Home Assistant 2026.11+**, open **Settings → Marketplace**, add this repository as a
custom integration repository, install **Lumo**, and restart Home Assistant. Then open
*Settings → Devices & Services → Add Integration → Lumo*.

On older supported versions, use HACS:

**HACS** → three-dot menu → *Custom repositories* → add this repo as category **Integration** →
install **Lumo** → restart Home Assistant → *Settings → Devices & Services → Add Integration → Lumo*.

Or copy `custom_components/lumo/` into your Home Assistant `config/custom_components/` directory.

## Configure

Setup asks for three things, all optional except in the obvious case:

| Field | Default | Notes |
| --- | --- | --- |
| API key | *(blank)* | From the **API keys** tab on Lumo's API page at lumo.proton.me. The integration still permits a blank key for anonymous access, but Proton's documented setup requires a key and an eligible plan. |
| Base URL | `https://lumo-api.proton.me/v1` | Editable, so a path change is a UI edit, not a release. |
| Skip authentication | off | Skips the reachability and key check during setup. |

All three stay editable afterwards: *Settings → Devices & Services → Lumo →* the three-dot menu on the
entry *→ Reconfigure*. The key field is prefilled with the key in use, so clearing it is an explicit
move to the anonymous tier. Your conversation and AI task services keep their prompts and functions —
rotating a key does not mean deleting the integration.

If a saved key is rejected during startup, Home Assistant offers a reauthentication flow.
An unrecognized key that is silently served anonymously also requires reauthentication;
clear the key explicitly to choose the anonymous tier.

**`GET /models` does not authenticate.** It answers 200 for a valid key, a revoked key, and no key
alike, so listing models proves reachability and nothing about your credential. Setup therefore
validates a supplied key by completing a one-token request instead, which distinguishes three cases:

| Key | Result |
| --- | --- |
| Valid | Accepted. Responses omit `usage.remaining_limits` — no reported quota. |
| Well-formed but revoked/expired | `401 {"Code": 0, "Error": "Invalid or expired API key"}` → *invalid auth* |
| Not recognised as a credential at all | **HTTP 200, served anonymously.** Caught by checking for the anonymous `remaining_limits` payload, and reported rather than silently accepted. |

That third row is the trap: without the check, a mistyped key looks like it worked and quietly caps
you at the anonymous quota. The model dropdown in the conversation/AI-task options is populated live
from `GET /models`, labelled with each model's context window.

## What works

| Capability | Lumo | Notes |
| --- | --- | --- |
| Streaming chat | ✅ | SSE, `chat.completion.chunk` |
| Function calling | ✅ | Full tool-call round trip, so Assist can control devices |
| Vision | ✅ | PNG/JPEG/GIF/WebP attachments as data URIs; kept across follow-up turns, newest 10 per request |
| Reasoning trace | ✅ | Lumo's non-standard `reasoning` field maps to HA's thinking content |
| Structured output | ✅ | `response_format: json_schema`, used by AI Task |
| Image generation | ✅ | AI Task **Generate image** action via Lumo's `generate_image` server tool; streamed `lumo.image_data` PNG |
| Web search | ✅ | Opt-in per agent: read-only `web_search`, `web_extract`, and `weather` server tools, run by Lumo itself |
| Code interpreter | ❌ | Not available |
| Embeddings, audio | ❌ | No endpoint |

### Adding a conversation agent

Adding an agent asks only for a name and the tools to give it — **Control devices**, **Read Home
Assistant logs**, **Read device details**, **Read state history**, **Read long-term statistics**,
**Read Node-RED flows** — plus the Node-RED URL and login
if you tick that one.
Everything else starts on the recommended settings, and the function YAML is generated for you.
The log and Node-RED tools are read-only and say so to Home Assistant. Leaving **Control devices**
unticked leaves Lumo with read-only tools only: Home Assistant's own device control and exposed
scripts are withheld too (the **Control devices** switch in the agent's settings). Tick **Customize everything**
for the full settings, prefilled; **Reconfigure** always opens them.

Both the quick form and the full settings offer **Lumo server tools**: **Search the web**
(`web_search`), **Read web pages** (`web_extract`), and **Weather** (`weather`). None are enabled
by default. These read-only tools run inside Lumo itself; Home Assistant shows their progress in
the thinking trace. A custom function with the same name disables that server tool and logs a warning.

Give Lumo its own read-only Node-RED user. The login is stored in the agent's function YAML, in
Home Assistant's `.storage`, like every other function credential.

Configuration access is read-only: `add_automation` has been removed, and no built-in tool writes
automations or configuration. With **Control devices** off, all offered tools are read-only.
`get_device_info` lists only devices with at least one exposed entity and only their exposed entities.
Node-RED flow dumps recursively redact credential-like fields and strip URL userinfo. Tool results
are no longer logged at INFO, and SQLite queries return at most 500 rows.

Installation-wide native tools (**Read Home Assistant logs**, `read_config`, `render_template`,
`get_traces` and `read_dashboard`) require a signed-in administrator. Ordinary users and
voice satellites without a user cannot run them. This permission is separate from a tool's
read-only annotation. Device control validates resolved entity, area, and device targets
against Assist exposure and records the caller's context.

On HA 2026.11+, the full agent settings also let you select Home Assistant's native
troubleshooting API under the Home Assistant API selector. Additional selected APIs run
alongside Lumo's templated Assist API; Home Assistant enforces their administrator requirements.
With **Control devices** off, tools declaring write access are withheld. The custom tools
remain useful for raw log tails, detailed traces, and Node-RED flow inspection.

## Conversation history and the chat card

The Assist dialog forgets its messages when you close it, and Home Assistant drops a conversation
after five minutes. Lumo keeps each signed-in user's last 20 messages with each agent in
`.storage/lumo.history` and continues from them, so closing the dialog no longer loses the thread.
History is per agent, so what one agent said is never replayed into another. It expires after 30
days and is deleted with the user. Voice satellites have no user and are never remembered.

- Turn it off per agent with **Remember conversations** in the agent's options.
- `lumo.clear_history` forgets your own history. Run without a user, as most automations are, it
  does nothing unless `all: true` is set, which forgets everyone's and is refused to non-admins.

To *see* the history, open **Lumo** in the sidebar: the same chat, full page. Who sees that entry
is the **Show Lumo in the sidebar** setting on the Lumo entry (Reconfigure) — hidden, admins only
(the default) or everyone. Or put the chat on a dashboard as a card. The card loads automatically, so no
resource entry is needed:

```yaml
type: custom:lumo-chat-card
agent_id: conversation.lumo   # optional
title: Lumo                   # optional
```

The card shows only your own messages. Replies stream in as they are written and are rendered
as markdown; **New chat** (**Új beszélgetés** in Hungarian) forgets your history with that agent
and starts over. The input grows for longer messages: **Enter** sends, **Shift + Enter** adds a
line. You can draft your next message while Lumo replies. Labels follow Home Assistant's language,
and colors follow its theme. Nothing outside `.storage` is ever written.

The integration also adds sensors for input/output tokens and, on the anonymous tier, requests
remaining per model, and raises a repair issue when the key is rejected or the quota is spent.

## What changed from OmniConv

The load-bearing difference: **Lumo has no Responses API.** `POST /v1/responses` returns 404.
OmniConv is built entirely on `client.responses.create`, so pointing it at Lumo by changing the base
URL would 404 every single request. The whole entity layer was ported to `chat/completions`.

- `entity.py` — rewritten. Chat-completions message conversion, a new SSE delta transformer
  (accumulating tool-call argument fragments by index), and Lumo's `reasoning` field surfaced as HA
  thinking content.
- Error handling — Proton returns `{"Code": 2000, "Error": "...", "Details": {}}`, not OpenAI's
  `{"error": {...}}`. The OpenAI SDK cannot find a message in that envelope, so `err.type` is always
  `None` and OmniConv's `err.type == "insufficient_quota"` branch is dead code. `lumo_error_detail()`
  unwraps the Proton shape so failures surface readably in the HA log.
- Quota — anonymous responses carry `usage.remaining_limits` (`{"lite": N, "max": N, "images": N}`),
  roughly 20 requests per window, which is tight for an always-on Assist pipeline. The integration
  logs it and warns when the applied tier is nearly spent. Authenticated responses omit the field
  entirely, so with a valid key this logging stays quiet.
- Removed — Azure support, DALL-E `generate_image`, `query_image`, Responses API web search and code
  interpreter, and the `o*`/`gpt-5`-specific option branching. Lumo's own server tools now provide
  image generation and web search.
- `manifest.json` — `openai>=2.45.0,<4`, allowing supported Home Assistant releases to apply
  their own SDK constraints. Tests install component requirements under the installed core's constraints.
- Defaults — `lumo-max`, temperature `0.3` (the documented API default; deterministic suits device
  control), and `max_tokens` raised from OmniConv's 150, which truncates anything longer than one
  sentence. Setup's credential probe still uses `lumo-lite`, since checking a key should not spend
  from the `max` allowance.

Retained from OmniConv, with safety fixes: the YAML function/tool system (`native`, `script`, `template`,
`rest`, `scrape`, `composite`, `sqlite` executors), the cached exposed-entities prompt, and the
subentry-based conversation/AI-task configuration model.

## Known quirks

- An **unknown model id is silently downgraded** to `lumo-lite` rather than rejected. A typo in the
  model field costs you quality with no error — hence the live-fetched dropdown.
- The `model` field echoed in a response is **always `lumo-lite`**, even for a `lumo-max` request.
  On the anonymous tier `usage.applied_limit_category` correctly reports `max`, so the request does
  route differently — but authenticated responses carry no such field, meaning there is currently no
  way to confirm from a response which model actually served it.
- The docs and the API disagree on two values. Docs say both models have a 128k context; `/models`
  reports 262144 for `lumo-lite` and 131072 for `lumo-max`. Docs give `temperature` a default of 0.3;
  `/models` reports `default_model_temperature: 1`. The dropdown uses the live `/models` figures.
- `reasoning_effort` is honoured: `max` populates a `reasoning` field on the response, the default
  does not. Unknown parameters are ignored rather than rejected, so an out-of-range value is
  harmless rather than a 400.
- Attachments are images only. There is no document/file content part on `chat/completions`.
- Server tool calls and results are shown as progress but are not replayed into later turns.
  This is a known gap against [Lumo's docs](https://developer.proton.me/lumo-api/guides/server-side-tools),
  which suggest resending them when continuing a conversation.
- Proton documents `lumo.image_data` as base64 PNG, but not its payload field names, so image
  parsing is defensive and rejects missing or invalid PNG data.

## Examples

Ready-made functions and prompts live in [`examples/`](examples/) — a home-inventory tool that lets
the agent give advice about the devices you actually own, richer light control, named scene modes,
recorder history lookups, a log reader that diagnoses what is broken, debugging tools that read
automation traces, evaluate templates and dump any entity's attributes, and prompts that turn the
agent into a dashboard designer, a log triage assistant, or a terse everyday assistant.

## Tests

```bash
pip install "homeassistant>=2026.8.0" pytest
python scripts/collect_test_requirements.py > /tmp/reqs.txt
HA_CONSTRAINTS=$(python -c "import pathlib, homeassistant; print(pathlib.Path(homeassistant.__file__).parent / 'package_constraints.txt')")
pip install -r /tmp/reqs.txt -c "$HA_CONSTRAINTS"
pytest -q
node --test tests/frontend/*.test.cjs
```

Run against real Home Assistant, no async plugin, no config entry — see [tests/](tests/) for why the
second install step is needed and what is covered.
The requirement collector also seeds `ai_task`, `camera`, and `stream`, including their `numpy`,
`PyTurboJPEG`, and `av` requirements.

CI checks the minimum HA 2026.8.0, the latest 2026.10 and 2026.11 patches, and the latest
stable core. It runs on changes and weekly. The frontend checks use Node 22+ and no extra packages.

## Install via HACS

HACS → three-dot menu → **Custom repositories** → URL `https://github.com/gricsi/custom-ha-hacs`,
category **Integration** → Add. Then find **Lumo** in HACS, install, and restart Home Assistant.
