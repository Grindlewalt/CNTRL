"""The single model choke point: every LLM call goes through Model.complete,
and the gateway (key policy, budget, ledger) lives in front of it. `providers.resolve` routes each
call — `provider/model` -> endpoint, key, wire kind — and the non-OpenAI
wire formats live in adapters.py."""
import asyncio
import contextvars
import json
import re
from typing import AsyncIterator

from ..config import settings
from .. import provider_balance, providers
from ..providers import base_url_allowed, endpoint as _endpoint  # noqa: F401 (re-export)
from . import adapters, budget as budget_mod
from .adapters import ModelError, retrying


def _is_deepseek_endpoint(url: str) -> bool:
    """DeepSeek's quirks (DSML recovery, reasoning sent back) apply to calls going
    to its host."""
    return _endpoint(url)[1] == _endpoint(settings.deepseek_base_url)[1]


def _is_voice_local(name: str, base: str) -> bool:
    """This exact call is the voice fast tier — the operator's own model on the
    operator's own endpoint. Narrow on purpose: the sampling below is tuned for
    a 4B speaking one or two sentences and must not touch DeepSeek, or an agent
    pinned to some other local model."""
    return bool(settings.voice_local_model) and name == settings.voice_local_model \
        and _endpoint(base) == _endpoint(settings.voice_local_base_url)


# deepseek-v4-flash sometimes emits tool calls in its native markup as plain
# TEXT instead of the structured tool_calls field, so the serving layer doesn't
# parse them and they arrive as garbage content (the tool never runs). Recover
# them: parse the markup back into tool_calls. The '｜' below is U+FF5C.
# V4.1 puts a space after the bars (`<｜｜DSML｜｜ invoke`); V4 did not. Missing
# that space failed every item of the 2026-09-27 benchmark-game plan run: the
# markup was taken as a final answer and plan_report never ran.
_DSML_MARK = "DSML"
_B = r"｜+\s*DSML\s*｜+\s*"          # the <｜｜DSML｜｜ > tag prefix, any spacing
# the close is sometimes written without its slash (`<｜｜DSML｜｜ invoke>`); a
# call with no close at all was cut off mid-argument and is NOT recovered (a
# truncated write_file must not run) — the loop asks for it again instead
_DSML_INVOKE = re.compile(
    rf'<{_B}invoke\s+name="([^"]+)"\s*>(.*?)<\s*/?\s*{_B}invoke\s*>', re.S)
_DSML_PARAM = re.compile(
    rf'<{_B}parameter\s+name="([^"]+)"([^>]*)>(.*?)</{_B}parameter\s*>', re.S)
_DSML_START = re.compile(rf'<{_B}')
_DSML_NONSTRING = re.compile(r'string\s*=\s*"false"')


def _coerce(v: str):
    s = v.strip()
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s in ("true", "false"):
        return s == "true"
    return v


def _dsml_value(attrs: str, v: str):
    """string="true" is the raw text; string="false" is a JSON value (numbers,
    booleans, arrays, objects); no attribute (V4) gets the old light coercion."""
    if _DSML_NONSTRING.search(attrs):
        try:
            return json.loads(v)
        except ValueError:
            return _coerce(v)
    if "string" in attrs:
        return v
    return _coerce(v)


def parse_dsml_tool_calls(content: str) -> list[dict]:
    """Recover tool calls the model emitted as text markup instead of structured
    fields. Returns [] if there are none."""
    calls = []
    for i, m in enumerate(_DSML_INVOKE.finditer(content)):
        args = {p.group(1): _dsml_value(p.group(2), p.group(3))
                for p in _DSML_PARAM.finditer(m.group(2))}
        calls.append({"id": f"dsml_{i}", "type": "function",
                      "function": {"name": m.group(1), "arguments": json.dumps(args)}})
    return calls


def dsml_prose(content: str) -> str:
    """The prose the model wrote before its tool-call markup ("Let me check X.")."""
    m = _DSML_START.search(content)
    return (content[:m.start()] if m else content).strip()


def _redact_images(messages: list[dict]) -> list[dict]:
    """Swap base64 image data-URIs for a short placeholder before a message
    array is logged — a captured screenshot is multi-MB and would bloat the
    model_calls ledger with bytes that add nothing to the debug view."""
    out = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "image_url":
                url = (p.get("image_url") or {}).get("url", "")
                parts.append({"type": "image_url", "image_url":
                              {"url": f"<image redacted: {len(url):,} chars>"}})
            else:
                parts.append(p)
        out.append({**m, "content": parts})
    return out


# The box a gateway-served call came from. The gateway (vm/gateway_server.py)
# sets it around model.complete so the ledger row can say which box spent the
# key; None = a host-side call.
call_box_id: contextvars.ContextVar = contextvars.ContextVar("jav3_call_box", default=None)

# Whose cost a complete_text call is when its caller names no conversation: a
# research scout or reader sets it around the helpers it calls, so those keep
# their signatures and the ledger row still lands on the right node.
billed_to: contextvars.ContextVar = contextvars.ContextVar("jav3_billed_to", default=None)


async def record_model_call(conversation_id: int | None, model_name: str,
                            usage: dict | None, messages: list[dict],
                            tools: list[dict] | None,
                            op_id: str | None = None,
                            box_id: str | None = None) -> None:
    """Ledger every API call: exact usage always (the Logs cost tab sums
    this — usage_log only covers chat turns, this covers everything), plus
    the raw message array unless the operator switched capture off (it is on by
    default; backend/ctxstore.py holds the storage form). Incognito
    records usage unattributed (spend is real money) but never content.
    `op_id` / `box_id` say which operation and which box made the call (the
    Security > Calls view); an incognito turn drops the op_id, which names its
    conversation. Must never fail the model call — best effort by design."""
    from ..db import get_db
    from .. import ctxstore, runtime
    u = usage or {}
    ephemeral = runtime.ephemeral.get()
    if ephemeral:
        conversation_id, op_id = None, None
    db = await get_db()
    try:
        frame = None
        if not ephemeral and await ctxstore.capture_enabled(db):
            try:
                frame = await ctxstore.build_frame(
                    conversation_id, _redact_images(messages), len(tools or [])).pack()
            except Exception:  # noqa: BLE001 — never cost the usage row
                frame = None
        cur = await db.execute(
            "INSERT INTO model_calls (conversation_id, model, input_tokens, "
            "output_tokens, cache_hit, cache_miss, context, ctx_key, op_id, box_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, model_name,
             u.get("prompt_tokens", 0), u.get("completion_tokens", 0),
             u.get("prompt_cache_hit_tokens", 0),
             u.get("prompt_cache_miss_tokens", 0),
             frame.blob if frame else None, frame.key if frame else None,
             str(op_id)[:80] if op_id else None,
             str(box_id)[:80] if box_id else None))
        if frame is not None:
            ctxstore.remember(conversation_id, frame, cur.lastrowid)
        # retention: usage rows are tiny and kept forever; context blobs are
        # the heavy part and age out (a delta chain as one unit)
        await ctxstore.prune_if_due(db)
        await db.commit()
    finally:
        await db.close()


# What goes to DeepSeek as the reasoning of a reply that has none to send. Always the
# same words, so the cached prefix holds.
REASONING_NOTE = "[harness: no reasoning is available for this reply]"


def replays_reasoning(model_name: str | None, base_url: str | None = None) -> bool:
    """Whether a turn on this model sends stored reasoning back: only one that goes to
    DeepSeek's own API does (compaction.assemble puts it into the history for it)."""
    try:
        route = providers.resolve(model_name, base_url)
    except providers.ProviderError:
        return False
    return route.kind == "openai" and _is_deepseek_endpoint(route.base_url)


def _openai_messages(messages: list[dict], reasoning: bool = False) -> list[dict]:
    """Drop the opaque per-provider replay state (adapters.py) — an
    OpenAI-compatible endpoint may reject unknown message fields.

    `reasoning` is a DeepSeek request with tools and thinking on. That API wants the
    reasoning_content of every earlier reply back, whole, this turn's and the turns'
    before it, and answers 400 when it is missing
    (api-docs.deepseek.com/guides/thinking_mode). Not every reply in a history has
    one: the record of a past turn's tool work, a dead turn replayed, a summary's
    acknowledgement, an answer from another provider or from before it was kept.
    Those say so in its place (REASONING_NOTE), which leaves a replayed call the tool
    call it is: its output is untrusted and belongs in a tool message."""
    if not reasoning and not any("provider_blocks" in m for m in messages):
        return messages
    out = []
    for m in messages:
        blocks = m.get("provider_blocks") or {}
        m = {k: v for k, v in m.items() if k != "provider_blocks"}
        if reasoning and m.get("role") == "assistant":
            own = blocks.get("reasoning_content") if blocks.get("kind") == "deepseek" else None
            m["reasoning_content"] = own if isinstance(own, str) else REASONING_NOTE
        out.append(m)
    return out


BROKEN_CALL = ("(from CNTRL) Your last reply held a tool call whose arguments were not valid JSON, so "
               "nothing ran. Make the call again with valid JSON: escape quotes and line breaks "
               "inside strings, and close every bracket. For a long text, use smaller steps.")


def _unreadable_call(e: ModelError) -> bool:
    """A model server that parses tool calls itself (Ollama, llama.cpp, vLLM) answers 5xx
    when its model wrote one that does not parse."""
    text = str(e).lower()
    return (e.status or 0) >= 500 and "tool call" in text and "pars" in text


class ModelClient:
    """Pure transport to an OpenAI-compatible chat-completions endpoint (every
    provider of kind openai/ollama — DeepSeek, OpenAI, OpenRouter, Groq, ...):
    it builds the request, streams it (with retry + DSML recovery), and yields
    events. It holds NO key policy, budget, or ledger — those are the
    host nucleus (ModelGateway). The auth key is passed in per call, so this
    layer can run keyless when a gateway drives it (the VM-inversion seam).
    Per-provider request shape (output cap, sampling) comes from the read-only
    catalogue entry of whatever provider lives at the base_url."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.deepseek_api_key
        self.base_url = settings.deepseek_base_url.rstrip("/")
        self.name = settings.model_name

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        model_name: str | None = None,
        base_url: str | None = None,
        key: str | None = None,
        max_tokens: int | None = None,
        extra: dict | None = None,
    ) -> AsyncIterator[dict]:
        """Stream {"type": "token", "text": str} per delta, then one
        {"type": "message", "content", "tool_calls", "usage"} with any DSML
        tool-call markup already recovered. Transport only — no metering, no
        gate; those live in ModelGateway."""
        base = (base_url or self.base_url).rstrip("/")
        name = model_name or self.name
        key = key or self.api_key

        payload: dict = {
            "model": name,
            "messages": _openai_messages(messages),
            "max_tokens": settings.model_max_tokens,
            "temperature": settings.model_temperature if temperature is None else temperature,
            "stream": True,
            # ask for a final usage chunk so we can meter tokens + cache hits
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = tools
        _shape_for_provider(payload, base, name)
        if _is_voice_local(name, base):
            # A 4B answering out loud needs a few dozen tokens, not 384k (which
            # is also nonsense against a 16k window), and it will happily loop
            # on its own last phrasing — the operator's "it keeps saying the
            # same stuff". The structural half of that fix is replaying tool
            # turns into the history (compaction._with_tool_trace); this is the
            # sampling half.
            payload["max_tokens"] = settings.voice_local_max_tokens
            if settings.voice_local_presence_penalty:
                payload["presence_penalty"] = settings.voice_local_presence_penalty
        if max_tokens:
            # a caller-set output cap (the permission judge wants one word)
            key_name = ("max_completion_tokens" if "max_completion_tokens" in payload
                        else "max_tokens")
            payload[key_name] = max_tokens
        _merge_extra(payload, extra)
        deepseek = _is_deepseek_endpoint(base)
        # an earlier round of this turn was refused over its reasoning (below)
        unthinking = deepseek and any(
            (m.get("provider_blocks") or {}).get("thinking") == "disabled" for m in messages)
        if unthinking:
            _stop_thinking(payload)
        reasoning = bool(deepseek and tools and not unthinking
                         and (payload.get("thinking") or {}).get("type") != "disabled")
        if reasoning:
            payload["messages"] = _openai_messages(messages, reasoning=True)

        # a failed attempt is asked again, a provider that refuses calls for a while
        # is waited out (adapters.retrying)
        raw: dict | None = None
        told = False
        while True:
            try:
                async for ev in retrying(lambda: self._stream_once(base, key, payload),
                                         _who(base, name)):
                    if ev["type"] in ("token", "think", "retry"):
                        yield ev
                    else:
                        raw = ev
                break
            except ModelError as e:
                if not told and _unreadable_call(e):
                    # the same request gave the same broken call every time: a changed one
                    # gets past it, where giving up would end a whole job over one bracket
                    told = True
                    payload["messages"] = [*payload["messages"],
                                           {"role": "user", "content": BROKEN_CALL}]
                    yield {"type": "retry", "reason": "the model wrote a tool call that is not "
                                                      "valid JSON, asking again"}
                    continue
                if not reasoning or e.status != 400 or "reasoning_content" not in str(e):
                    raise
                # it did not take the history's reasoning. Thinking is what needs it, and
                # can be turned off: a plainer answer beats a chat that fails every turn
                reasoning, unthinking = False, True
                _stop_thinking(payload)
                payload["messages"] = _openai_messages(messages)
                yield {"type": "retry", "kind": "reasoning", "reason": (
                    "DeepSeek did not accept the reasoning in this chat's history, asking "
                    "again with thinking off for this turn")}

        assert raw is not None
        content = raw["content"]
        tcs = raw["tool_calls"]
        # recover native-markup tool calls the serving layer failed to parse —
        # DeepSeek's quirk only; another provider's text is left alone
        if not tcs and _DSML_MARK in content and deepseek:
            recovered = parse_dsml_tool_calls(content)
            if recovered:
                tcs = recovered
                content = dsml_prose(content)   # the markup was the tool call
        # what the turn's next rounds need of this one (_openai_messages)
        blocks = None
        if unthinking:
            blocks = {"kind": "deepseek", "thinking": "disabled"}
        elif deepseek and raw.get("reasoning") is not None:
            blocks = {"kind": "deepseek", "reasoning_content": raw["reasoning"]}
        yield {"type": "message", "content": content, "tool_calls": tcs,
               # present only on a reply the output cap cut off: the loop must
               # not take it for a finished answer (or run its last tool call)
               **({"finish_reason": "length"} if raw.get("finish_reason") == "length"
                  else {}),
               **({"provider_blocks": blocks} if blocks else {}),
               "usage": raw["usage"]}

    async def _stream_once(self, base: str, key: str, payload: dict) -> AsyncIterator[dict]:
        """One streaming HTTP attempt: token events, then a single raw
        {"type": "raw", "content", "tool_calls", "usage"} accumulation."""
        content_parts: list[str] = []
        reasoning: list[str] = []
        tool_calls: dict[int, dict] = {}
        usage: dict | None = None
        finish: str | None = None   # the last finish_reason the stream carried
        done = False                # [DONE] arrived
        dsml = False   # once the native tool-call markup starts, stop streaming it
        watch_dsml = _is_deepseek_endpoint(base)
        tail = ""      # rolling window for mark detection across chunk splits —
                       # re-joining content_parts per delta was O(n²) per response

        async with adapters.client() as client:
            async with client.stream(
                "POST",
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode(errors="replace")
                    raise adapters.http_error(resp, body, "model")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        raise ModelError("model stream sent a line that is not JSON",
                                         retryable=True) from None
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("error"):        # an error object in the stream
                        raise _stream_error(obj["error"])
                    if obj.get("usage"):        # final include_usage chunk
                        usage = obj["usage"]
                    choices = obj.get("choices") or []
                    if not choices:             # usage-only chunk has no choices
                        continue
                    if choices[0].get("finish_reason"):
                        finish = choices[0]["finish_reason"]
                        # the provider broke mid-stream (OpenRouter: error, DeepSeek:
                        # insufficient_system_resource): a retry may get through
                        if finish in ("error", "insufficient_system_resource"):
                            raise ModelError("model API stream error: the provider "
                                             f"ended the reply with finish_reason {finish}",
                                             retryable=True)
                    delta = choices[0].get("delta") or {}
                    own = delta.get("reasoning_content")
                    rtxt = own or delta.get("reasoning") or own    # "" is an answer too
                    if isinstance(rtxt, str):
                        reasoning.append(rtxt)
                        if rtxt:
                            yield {"type": "think", "text": rtxt}
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                        if not dsml and watch_dsml:
                            probe = tail + delta["content"]
                            if _DSML_MARK in probe:
                                dsml = True   # a tool call in disguise, not prose
                            tail = probe[-(len(_DSML_MARK) - 1):]
                        if not dsml:
                            yield {"type": "token", "text": delta["content"]}
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        slot = tool_calls.setdefault(
                            idx, {"id": "", "type": "function",
                                  "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += fn["arguments"]

        if not done and finish is None:
            # the connection closed with neither the end marker nor a finish
            # reason: what we hold is a prefix (a tool call cut mid-argument
            # looks like a finished one), so it is asked for again
            raise ModelError("model stream ended before the reply was complete "
                             "(no [DONE] and no finish_reason)", retryable=True)
        yield {"type": "raw", "content": "".join(content_parts),
               "reasoning": "".join(reasoning) if reasoning else None,
               "tool_calls": [tool_calls[i] for i in sorted(tool_calls)],
               "finish_reason": finish, "usage": usage}


def _stream_error(err) -> ModelError:
    """An `error` object that arrived inside a 200 stream. An int code is its
    HTTP status (5xx is retried, a 429 is waited out, any other 4xx is not
    retried); anything else is not retried."""
    msg = err.get("message") if isinstance(err, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    status = code if isinstance(code, int) and not isinstance(code, bool) else None
    if code == "rate_limit_exceeded":
        status = 429
    return ModelError(f"model API stream error: {msg or err}", status=status)


def _who(base: str, name: str) -> str:
    """provider/model of a call, for the pause its refusals share and the event that
    names it; an endpoint no provider owns goes by its host."""
    p = providers.provider_for_base(base)
    return f"{p['id'] if p else _endpoint(base)[1]}/{name}"


def _shape_for_provider(payload: dict, base: str, name: str) -> None:
    """Fit the OpenAI-shaped request to the provider at `base` (catalogue
    data only — no keys here). DeepSeek and unknown endpoints keep today's
    shape; everyone else gets the model's own output cap instead of DeepSeek's
    384k, no temperature where the model rejects sampling, OpenAI's newer
    max_completion_tokens, and no stream_options where it isn't accepted."""
    p = providers.provider_for_base(base)
    if p is None or p["id"] == "deepseek":
        return
    info = (p.get("_models") or {}).get(name) or {}
    cap = info.get("max_output")
    payload.pop("max_tokens")
    if cap:
        payload["max_completion_tokens" if p["id"] == "openai" else "max_tokens"] = \
            min(cap, settings.model_max_tokens)
    if info.get("temperature") is False:
        payload.pop("temperature", None)
    if p["id"] == "mistral":
        payload.pop("stream_options", None)   # reports usage on the last chunk anyway


# Request fields a caller's `extra` may never replace: they are what the call
# IS (which model, which conversation, streamed, which tools).
_PROTECTED = frozenset({"model", "messages", "stream", "tools"})


def _merge_extra(payload: dict, extra: dict | None) -> None:
    """Provider-specific request fields from the caller (grounding turns
    DeepSeek's thinking off with {"thinking": {"type": "disabled"}}), merged
    last so they win over the shaping above, except for _PROTECTED keys."""
    for k, v in (extra or {}).items():
        if k not in _PROTECTED:
            payload[k] = v


def _stop_thinking(payload: dict) -> None:
    """DeepSeek's documented switch; the effort setting only means something with it on."""
    payload["thinking"] = {"type": "disabled"}
    payload.pop("reasoning_effort", None)


# Back-compat alias: tests construct Model(api_key=...) and patch Model._stream_once.
Model = ModelClient


def _normalise_usage(usage: dict | None) -> dict | None:
    """OpenAI-style providers report cached input as
    prompt_tokens_details.cached_tokens; the Budget and ledger read DeepSeek's
    prompt_cache_hit/miss_tokens. Fill those in when only the former exists."""
    if not usage or "prompt_cache_hit_tokens" in usage:
        return usage
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached is None:
        return usage
    prompt = usage.get("prompt_tokens") or 0
    return {**usage, "prompt_cache_hit_tokens": cached,
            "prompt_cache_miss_tokens": max(prompt - cached, 0)}


def _estimate_usage(messages: list[dict], tools: list[dict] | None, out_chars: int) -> dict:
    """Token usage for a call that never reported any: about four characters to
    a token, no cache credit (the Budget then charges the whole prompt, which
    errs towards caution)."""
    prompt = len(json.dumps(_redact_images(messages), default=str, ensure_ascii=False))
    prompt += len(json.dumps(tools, default=str)) if tools else 0
    p = max(prompt // 4, 1)
    return {"prompt_tokens": p, "completion_tokens": out_chars // 4,
            "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": p}


def _cache_weight(route) -> float | None:
    """What a cached input token costs relative to a fresh one, for this
    model — the Budget's spend proxy. None = the Budget's default."""
    info = route.info or {}
    pin, pc = info.get("price_in"), info.get("price_cache")
    if pin and pc is not None:
        return pc / pin
    return None


class ModelGateway:
    """The host nucleus in front of the transport: the one place that holds the
    API-key policy, routes a call to its provider, meters the shared token Budget,
    and writes the model_calls ledger.
    `complete(...)` keeps the exact public contract every caller relies on
    (token events, then one message event). Wrapping the transport this way is
    the seam the VM inversion splits along — the transport can move guest-side
    while this stays on the host."""

    def __init__(self, api_key: str | None = None):
        # None = resolve the deepseek key per call (secrets store, then the
        # env); a string (tests, "" = none) pins it
        self.api_key = api_key
        self.transport = ModelClient(api_key=api_key)

    async def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        conversation_id: int | None = None,
        temperature: float | None = None,
        model_name: str | None = None,
        base_url: str | None = None,
        op_id: str | None = None,
        max_tokens: int | None = None,
        extra: dict | None = None,
    ) -> AsyncIterator[dict]:
        """Stream events: {"type": "token", "text": str} per delta, then one
        {"type": "message", "content", "tool_calls", "usage"} (+ an opaque
        `provider_blocks` for adapters that need replay state). Raises
        BudgetExceeded / ModelError before any
        network I/O.

        `extra` = provider-specific request fields merged into an
        OpenAI-compatible payload (ModelClient, via _merge_extra); the caller
        sends only fields that provider accepts.

        model_name is `provider/model` (a bare id runs on the default model's
        provider); None = the default model. base_url pins an allowlisted
        endpoint (an agent on a local ollama, the voice tier) — the key sent is
        that endpoint's own provider's, else "local" (providers.resolve).

        The token budget is resolved by op_id (an explicit id, else the operation
        in scope via the active_op_id contextvar) so enforcement is keyed, not
        ambient — the seam Phase 3 uses to meter host-side across the VM boundary."""
        try:
            route = providers.resolve(model_name, base_url, deepseek_key=self.api_key)
        except providers.ProviderError as e:
            raise ModelError(str(e)) from None
        budget = budget_mod.get(op_id) if op_id else budget_mod.current()
        if budget is not None and budget.over():
            raise budget_mod.BudgetExceeded(
                f"token budget spent ({budget.summary()})")
        if route.key_error:
            raise ModelError(route.key_error)

        # `extra` is OpenAI-wire only: the anthropic/google adapters build their
        # own request shapes and ignore it.
        if route.kind == "anthropic":
            stream = adapters.anthropic_complete(route, messages, tools, temperature)
        elif route.kind == "google":
            stream = adapters.google_complete(route, messages, tools, temperature)
        else:
            base = route.base_url
            if route.kind == "ollama" and not base.endswith("/v1"):
                base += "/v1"          # ollama's OpenAI-compatible surface
            stream = self.transport.complete(
                messages, tools=tools, temperature=temperature,
                model_name=route.model, base_url=base, key=route.key,
                **({"max_tokens": max_tokens} if max_tokens else {}),
                **({"extra": extra} if extra else {}))

        async def account(usage: dict | None) -> None:
            if budget is not None:
                budget.add(usage or {}, cache_weight=_cache_weight(route))
            try:
                await record_model_call(conversation_id, route.model_id, usage,
                                        messages, tools,
                                        op_id=op_id or budget_mod.active_op_id.get(),
                                        box_id=call_box_id.get())
            except Exception:  # noqa: BLE001 — the ledger must never fail a call
                pass

        final: dict | None = None
        streamed = 0          # chars of this attempt's reply the provider has sent us
        abandoned = False     # the caller stopped reading (or was cancelled) mid-call
        refused = False       # waiting for a provider that refused the call: it costs nothing
        try:
            async for ev in stream:
                if ev["type"] in ("token", "think"):
                    streamed += len(ev["text"])
                    refused = False
                    yield ev
                elif ev["type"] == "retry":
                    # the dropped attempt was billed for its prompt and what it
                    # sent, and the retry will be billed again; an attempt that
                    # sent nothing was refused, and was not billed
                    if streamed:
                        await account(_estimate_usage(messages, tools, streamed))
                    streamed = 0
                    refused = ev.get("kind") == "busy"
                    yield ev
                else:
                    final = ev
                    provider_balance.ok(route)     # it answered: credit is back
        except ModelError as e:
            # an error body that echoes the request must not carry the key
            # into the transcript, the logs or the guest
            text = str(e)
            if route.key and len(route.key) >= 6 and route.key in text:
                text = text.replace(route.key, "***")
            if e.status == 402:
                # out of credit: one plain message, one bell, plans can pause
                # (provider_balance.py) instead of the provider's raw body
                raise provider_balance.refused(route, text) from None
            if text != str(e):
                raise ModelError(text, status=e.status) from None
            raise
        except (GeneratorExit, asyncio.CancelledError):
            abandoned = True
            raise
        finally:
            # A call that ended without its final event still ran at the
            # provider: a stop closes the stream mid-reply, a drop that was not
            # retried away ends it. Its usage never arrived, so it is estimated
            # from what was sent and received; a call that failed before the
            # first token was refused or never started, and costs nothing.
            if final is None and (streamed or (abandoned and not refused)):
                await account(_estimate_usage(messages, tools, streamed))

        assert final is not None
        usage = _normalise_usage(final["usage"])
        final = {**final, "usage": usage}
        await account(usage)
        yield final


model = ModelGateway()


async def complete_text(system: str, user: str, temperature: float = 0.3,
                        conversation_id: int | None = None) -> str:
    """Drain a no-tools `system + user -> text` model call to a single string —
    the common helper shared by summarize / research / the funnel. Runs through
    the same `model.complete` choke point, so it shares the operation's Budget
    contextvar and is metered like any other call. `conversation_id` says whose
    cost it is (a research scout or reader), else `billed_to` does; with neither
    the ledger row has none."""
    parts = []
    if conversation_id is None:
        conversation_id = billed_to.get()
    async for ev in model.complete(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}], temperature=temperature,
            conversation_id=conversation_id):
        if ev["type"] == "message":
            parts.append(ev["content"] or "")
    return "".join(parts).strip()
