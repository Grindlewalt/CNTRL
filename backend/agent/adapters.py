"""Wire adapters for the providers that don't speak OpenAI chat-completions.

The whole agent — loop, compaction, tools — speaks one message shape (OpenAI
chat: system/user/assistant(+tool_calls)/tool) and consumes one event shape
from the model gateway: {"type": "token", "text"} per delta, then one
{"type": "message", "content", "tool_calls", "usage"}. An adapter translates
that shape to a provider's native API and its stream back, so nothing above
the gateway knows which provider answered.

`usage` is normalised to the DeepSeek/OpenAI field names the Budget and the
ledger read (prompt_tokens, completion_tokens, prompt_cache_hit_tokens,
prompt_cache_miss_tokens). A provider's opaque per-turn state that must be
replayed verbatim on the next request of the same tool loop (Anthropic
thinking blocks + their signatures, Gemini thought signatures) rides on the
message event as `provider_blocks`; loop.py stores it on the assistant
message, the adapter replays it, and the OpenAI path strips it.

Pure transport: no keys are looked up here (the Route carries the one the
gateway resolved), no budget, no ledger.
"""
import asyncio
import copy
import json
import random
import re
import time
from email.utils import parsedate_to_datetime
from typing import AsyncIterator, Callable

import httpx

from ..config import settings
from .. import providers

HTTP_TRANSPORT = None       # tests swap in an httpx.MockTransport
DEFAULT_MAX_OUTPUT = 32_000  # an uncatalogued model's output cap


class ModelError(Exception):
    def __init__(self, message: str, status: int | None = None,
                 retryable: bool | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        # seconds the provider asked for before the next try (429, 503, 529)
        self.retry_after = retry_after
        # a failure with no HTTP status that is still worth another attempt (a
        # stream that ended early); None = judge by the status alone
        self.retryable = retryable


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(120, connect=15),
                             transport=HTTP_TRANSPORT)


# --- a provider that refuses calls for a while ---------------------------------
#
# 429 (rate limit), 529 (Anthropic: overloaded) and a 503 before any text are not
# failures of the call: the same call goes through a little later. With 20 to 50
# agents running at once they are routine, and one of them used to end a turn 40
# rounds in. They are waited out here, on the host and only here (the guest's client
# relays events and never asks again), for up to model_busy_wait_seconds per call.
#
# The wait is shared per model: one refusal holds every call to that model, so fifty
# agents do not each run into the limit and push it further out.

BUSY_WAIT_MAX_S = 60.0      # the longest wait we choose ourselves; Retry-After may ask for more
BUSY_SLICE_S = 20.0         # a long wait says so this often: a silent turn looks hung


def _now() -> float:
    return time.monotonic()


class _Pause:
    """When a model may be called again, shared by every call to it."""

    def __init__(self):
        self.until = 0.0
        self.strikes = 0        # refusals in a row, counted once per pause
        self.status: int | None = None

    def left(self) -> float:
        return max(0.0, self.until - _now())

    def refused(self, status: int | None, wanted: float | None) -> None:
        if not self.left():     # fifty calls refused together are one strike
            self.strikes += 1
        wait = min(settings.model_busy_backoff_seconds * 2 ** (min(self.strikes, 10) - 1),
                   BUSY_WAIT_MAX_S)
        self.status = status
        self.until = max(self.until, _now() + max(wait, wanted or 0.0, 1.0))

    def answered(self) -> None:
        self.strikes = 0


_pauses: dict[str, _Pause] = {}


def _pause_for(who: str) -> _Pause:
    """`who` is provider/model; without one the pause is this call's own."""
    return _pauses.setdefault(who, _Pause()) if who else _Pause()


def forget_pauses() -> None:
    """Drop every shared pause (tests)."""
    _pauses.clear()


def retry_after(headers, body: str = "") -> float | None:
    """Seconds the provider asks for: retry-after-ms, Retry-After as seconds or as a
    date, or Gemini's retryDelay in the body. None when it does not say."""
    try:
        return max(0.0, float(headers.get("retry-after-ms")) / 1000)
    except (TypeError, ValueError):
        pass
    raw = headers.get("retry-after")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        return max(0.0, parsedate_to_datetime(raw).timestamp() - time.time())
    except (TypeError, ValueError, AttributeError):
        pass
    m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', body or "")
    return float(m.group(1)) if m else None


def _is_busy(e: Exception, streamed: bool) -> bool:
    """Whether to wait and ask again. A 503 that arrives after text is a dropped
    reply (the quick retries), and OpenAI answers 429 for an account that is out of
    credit too, which no wait fixes."""
    status = getattr(e, "status", None)
    if settings.model_busy_wait_seconds <= 0 or "insufficient_quota" in str(e):
        return False
    return status in (429, 529) or (status == 503 and not streamed)


def _wait_event(who: str, pause: _Pause, tries: int) -> dict:
    left = max(1, round(pause.left()))
    why = "limiting requests" if pause.status == 429 else "overloaded"
    return {"type": "retry", "kind": "busy", "attempt": tries, "wait_s": left,
            "reason": f"{who or 'the model provider'} is {why}"
                      + (f" ({pause.status})" if pause.status else "")
                      + f", asking again in {left} s"}


async def retrying(once: Callable[[], AsyncIterator[dict]],
                   who: str = "") -> AsyncIterator[dict]:
    """Run one streaming attempt, asking again when it did not go through. Yields
    token events, then the attempt's single final event.

    A connect error, a dropped stream or a 5xx is retried model_retries times with a
    short backoff. A provider that refuses calls for a while (_is_busy) is waited out
    instead, together with every other call to `who` (provider/model).

    A model call has no side effect before its final event (tool calls are acted on
    only once the message is whole), so a stream that dies after some tokens can be
    asked again; a {"type": "retry"} event says the tokens already out are void, so a
    client can clear them instead of showing the answer twice. A wait sends one too
    ({"kind": "busy", "wait_s", "reason"}), again every BUSY_SLICE_S while it lasts."""
    pause = _pause_for(who)
    total = settings.model_busy_wait_seconds
    yielded = False
    failed = refused = 0
    waited = 0.0
    while True:
        while pause.left() > 0 and waited < total:
            yielded = False
            yield _wait_event(who, pause, refused)
            # everyone held here wakes at a slightly different moment
            left = pause.left()
            nap = min(left + random.uniform(0.1, 1 + min(left, 30) / 4), BUSY_SLICE_S)
            await asyncio.sleep(nap)
            waited += nap
        try:
            async for ev in once():
                if ev["type"] in ("token", "think"):
                    yielded = True
                yield ev
            pause.answered()
            return
        except (httpx.TransportError, ModelError) as e:
            if _is_busy(e, yielded):
                wanted = getattr(e, "retry_after", None)
                if waited >= total:
                    raise ModelError(f"{e} (it kept refusing for {waited:.0f} s)",
                                     status=e.status) from None
                if (wanted or 0) > total - waited:
                    raise ModelError(f"{e} (it asks for {wanted:.0f} s before the next try; "
                                     f"a call waits at most {total:.0f} s)",
                                     status=e.status) from None
                refused += 1
                pause.refused(e.status, wanted)
                continue
            status = getattr(e, "status", None)
            retryable = isinstance(e, httpx.TransportError) or (
                status is not None and status >= 500) or bool(
                getattr(e, "retryable", False))
            if not retryable or failed == settings.model_retries:
                raise
            failed += 1
            if yielded:
                yielded = False
                yield {"type": "retry", "attempt": failed,
                       "reason": f"{type(e).__name__}: {e}"[:200]}
            await asyncio.sleep(settings.model_retry_backoff_seconds * (2 ** (failed - 1))
                                * random.uniform(1, 1.5))


def _max_output(route) -> int:
    cap = (route.info or {}).get("max_output") or DEFAULT_MAX_OUTPUT
    return min(cap, settings.model_max_tokens)


def _temperature(route, temperature: float | None) -> float | None:
    """Only catalogued models that accept sampling get a temperature — the
    current Claude line 400s on any, and an unknown model is not worth the
    risk."""
    info = route.info or {}
    if not info or info.get("temperature") is False:
        return None
    return settings.model_temperature if temperature is None else temperature


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return "" if content is None else str(content)


def _data_uri(url: str) -> tuple[str, str] | None:
    """('image/png', base64) for a data: URI, else None."""
    if not url.startswith("data:") or ";base64," not in url:
        return None
    head, data = url[5:].split(";base64,", 1)
    return head or "image/png", data


def _args(tc: dict) -> dict:
    raw = (tc.get("function") or {}).get("arguments") or "{}"
    try:
        out = json.loads(raw)
        return out if isinstance(out, dict) else {"value": out}
    except json.JSONDecodeError:
        return {"_raw": raw}


def _carried(m: dict, kind: str):
    pb = m.get("provider_blocks")
    return pb if isinstance(pb, dict) and pb.get("kind") == kind else None


def http_error(resp, body: str, provider: str) -> ModelError:
    return ModelError(f"{provider} API {resp.status_code}: {body[:500]}",
                      status=resp.status_code, retry_after=retry_after(resp.headers, body))


# --- Anthropic Messages API ---------------------------------------------------

def _anthropic_user_blocks(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    out = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text" and p.get("text"):
            out.append({"type": "text", "text": p["text"]})
        elif p.get("type") == "image_url":
            url = (p.get("image_url") or {}).get("url", "")
            d = _data_uri(url)
            if d:
                out.append({"type": "image", "source": {
                    "type": "base64", "media_type": d[0], "data": d[1]}})
            elif url:
                out.append({"type": "image", "source": {"type": "url", "url": url}})
    return out


def to_anthropic(messages: list[dict], keep_thinking: bool = True) -> tuple[str, list[dict]]:
    """OpenAI-shaped history -> (system, messages). Consecutive same-role turns
    merge (tool results become one user turn, as parallel tool use needs);
    a turn this adapter produced replays its original blocks unchanged."""
    system: list[str] = []
    out: list[dict] = []

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role")
        if role == "system":
            t = _text_of(m.get("content"))
            if t:
                system.append(t)
        elif role == "user":
            push("user", _anthropic_user_blocks(m.get("content"))
                 or [{"type": "text", "text": "(empty)"}])
        elif role == "assistant":
            pb = _carried(m, "anthropic")
            if pb and pb.get("content"):
                blocks = copy.deepcopy(pb["content"])
                if not keep_thinking:
                    blocks = [b for b in blocks
                              if b.get("type") not in ("thinking", "redacted_thinking")]
            else:
                blocks = []
                text = _text_of(m.get("content"))
                if text:
                    blocks.append({"type": "text", "text": text})
                for tc in m.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": tc.get("id") or "call",
                                   "name": (tc.get("function") or {}).get("name", ""),
                                   "input": _args(tc)})
            push("assistant", blocks)
        elif role == "tool":
            content = m.get("content")
            result = _anthropic_user_blocks(content) if isinstance(content, list) \
                else (content or "")
            push("user", [{"type": "tool_result",
                           "tool_use_id": m.get("tool_call_id") or "call",
                           "content": result}])
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
    return "\n\n".join(system), out


def anthropic_tools(tools: list[dict] | None) -> list[dict]:
    out = []
    for t in tools or []:
        fn = t.get("function") or t
        out.append({"name": fn.get("name", ""),
                    "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters")
                    or {"type": "object", "properties": {}}})
    return out


def _anthropic_usage(start: dict, delta: dict) -> dict:
    u = {**start, **{k: v for k, v in delta.items() if v is not None}}
    fresh = u.get("input_tokens") or 0
    read = u.get("cache_read_input_tokens") or 0
    write = u.get("cache_creation_input_tokens") or 0
    return {"prompt_tokens": fresh + read + write,
            "completion_tokens": u.get("output_tokens") or 0,
            "prompt_cache_hit_tokens": read,
            "prompt_cache_miss_tokens": fresh + write}


async def _anthropic_once(route, payload: dict) -> AsyncIterator[dict]:
    blocks: dict[int, dict] = {}
    start_usage: dict = {}
    delta_usage: dict = {}
    stop = None
    headers = {**providers.auth_headers({"kind": "anthropic"}, route.key),
               "content-type": "application/json"}
    async with client() as c:
        async with c.stream("POST", f"{route.base_url}/messages",
                            headers=headers, json=payload) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode(errors="replace")
                raise http_error(resp, body, "anthropic")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                ev = json.loads(line[5:].strip() or "{}")
                t = ev.get("type")
                if t == "message_start":
                    start_usage = (ev.get("message") or {}).get("usage") or {}
                elif t == "content_block_start":
                    b = dict(ev.get("content_block") or {})
                    if b.get("type") == "tool_use":
                        b["_json"] = ""
                    blocks[ev.get("index", len(blocks))] = b
                elif t == "content_block_delta":
                    b = blocks.setdefault(ev.get("index", 0), {"type": "text", "text": ""})
                    d = ev.get("delta") or {}
                    dt = d.get("type")
                    if dt == "text_delta":
                        b["text"] = b.get("text", "") + d.get("text", "")
                        if d.get("text"):
                            yield {"type": "token", "text": d["text"]}
                    elif dt == "input_json_delta":
                        b["_json"] = b.get("_json", "") + d.get("partial_json", "")
                    elif dt == "thinking_delta":
                        b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
                        if d.get("thinking"):
                            yield {"type": "think", "text": d["thinking"]}
                    elif dt == "signature_delta":
                        b["signature"] = d.get("signature", "")
                elif t == "message_delta":
                    delta_usage = ev.get("usage") or {}
                    stop = (ev.get("delta") or {}).get("stop_reason") or stop
                elif t == "error":
                    err = ev.get("error") or {}
                    status = {"overloaded_error": 529,
                              "rate_limit_error": 429}.get(err.get("type"), 500)
                    raise ModelError(f"anthropic stream error: {err.get('message') or err}",
                                     status=status)
                elif t == "message_stop":
                    break

    content_blocks, texts, calls = [], [], []
    for i in sorted(blocks):
        b = blocks[i]
        if b.get("type") == "tool_use":
            raw = b.pop("_json", "")
            if raw:
                try:
                    b["input"] = json.loads(raw)
                except json.JSONDecodeError:
                    b["input"] = {"_raw": raw}
            b.setdefault("input", {})
            calls.append({"id": b.get("id", f"call_{i}"), "type": "function",
                          "function": {"name": b.get("name", ""),
                                       "arguments": json.dumps(b["input"])}})
        elif b.get("type") == "text":
            if not b.get("text"):
                continue          # the API rejects empty text blocks on replay
            texts.append(b["text"])
        content_blocks.append(b)
    content = "".join(texts)
    if stop == "refusal" and not content and not calls:
        content = "(the model declined this request)"
    yield {"type": "raw", "content": content, "tool_calls": calls,
           **({"finish_reason": "length"} if stop == "max_tokens" and (content or calls)
              else {}),
           "usage": _anthropic_usage(start_usage, delta_usage),
           "provider_blocks": {"kind": "anthropic", "model": route.model_id,
                               "content": content_blocks}}


async def anthropic_complete(route, messages: list[dict], tools: list[dict] | None,
                             temperature: float | None) -> AsyncIterator[dict]:
    """Stream a Messages API call as the gateway's event shape."""
    def payload(keep_thinking: bool) -> dict:
        system, msgs = to_anthropic(messages, keep_thinking)
        p = {"model": route.model, "max_tokens": _max_output(route),
             "messages": msgs, "stream": True}
        if system:
            p["system"] = system
        if tools:
            p["tools"] = anthropic_tools(tools)
        t = _temperature(route, temperature)
        if t is not None:
            p["temperature"] = t
        if route.provider == "anthropic":
            # automatic prompt caching: the ReAct loop re-sends a growing,
            # stable prefix every iteration
            p["cache_control"] = {"type": "ephemeral"}
        return p

    body = payload(True)
    try:
        async for ev in retrying(lambda: _anthropic_once(route, body), route.model_id):
            if ev["type"] in ("token", "think", "retry"):
                yield ev
            else:
                final = ev
    except ModelError as e:
        # Replayed thinking blocks are bound to the conversation prefix; CNTRL
        # edits history (compaction, rule injection), so a rejected block is
        # recovered the documented way: strip them all and retry once.
        msg = str(e)
        if e.status != 400 or not ("thinking" in msg or "signature" in msg) \
                or not any(_carried(m, "anthropic") for m in messages):
            raise
        body = payload(False)
        async for ev in retrying(lambda: _anthropic_once(route, body), route.model_id):
            if ev["type"] in ("token", "think", "retry"):
                yield ev
            else:
                final = ev
    yield {**final, "type": "message"}


# --- Google Gemini (generateContent) ------------------------------------------

# Gemini 3 requires the thought signature of every function call replayed in
# the current turn; a call that came from another provider (a mid-chat model
# switch) has none, and this is Google's documented placeholder for that case.
DUMMY_THOUGHT_SIGNATURE = "skip_thought_signature_validator"


def _gemini_parts(content) -> list[dict]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    out = []
    for p in content or []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text" and p.get("text"):
            out.append({"text": p["text"]})
        elif p.get("type") == "image_url":
            url = (p.get("image_url") or {}).get("url", "")
            d = _data_uri(url)
            out.append({"inlineData": {"mimeType": d[0], "data": d[1]}} if d
                       else {"text": f"[image: {url}]"})
    return out


def to_gemini(messages: list[dict]) -> tuple[str, list[dict]]:
    system: list[str] = []
    out: list[dict] = []
    names: dict[str, str] = {}

    def push(role: str, parts: list[dict]) -> None:
        if not parts:
            return
        if out and out[-1]["role"] == role:
            out[-1]["parts"].extend(parts)
        else:
            out.append({"role": role, "parts": list(parts)})

    for m in messages:
        role = m.get("role")
        for tc in m.get("tool_calls") or []:
            names[tc.get("id") or ""] = (tc.get("function") or {}).get("name", "")
        if role == "system":
            t = _text_of(m.get("content"))
            if t:
                system.append(t)
        elif role == "user":
            push("user", _gemini_parts(m.get("content")) or [{"text": "(empty)"}])
        elif role == "assistant":
            pb = _carried(m, "google")
            if pb and pb.get("parts"):
                parts = copy.deepcopy(pb["parts"])
            else:
                parts = _gemini_parts(_text_of(m.get("content")))
                for tc in m.get("tool_calls") or []:
                    parts.append({"functionCall": {
                        "name": (tc.get("function") or {}).get("name", ""),
                        "args": _args(tc)},
                        "thoughtSignature": DUMMY_THOUGHT_SIGNATURE})
            push("model", parts)
        elif role == "tool":
            cid = m.get("tool_call_id") or ""
            push("user", [{"functionResponse": {
                "name": names.get(cid) or m.get("name") or "tool",
                "response": {"result": _text_of(m.get("content"))}}}])
    if out and out[0]["role"] != "user":
        out.insert(0, {"role": "user", "parts": [{"text": "(continue)"}]})
    return "\n\n".join(system), out


def gemini_tools(tools: list[dict] | None) -> list[dict]:
    decls = []
    for t in tools or []:
        fn = t.get("function") or t
        decls.append({"name": fn.get("name", ""),
                      "description": fn.get("description") or "",
                      "parametersJsonSchema": fn.get("parameters")
                      or {"type": "object", "properties": {}}})
    return [{"functionDeclarations": decls}] if decls else []


def _gemini_usage(u: dict) -> dict:
    prompt = u.get("promptTokenCount") or 0
    cached = u.get("cachedContentTokenCount") or 0
    return {"prompt_tokens": prompt,
            "completion_tokens": (u.get("candidatesTokenCount") or 0)
            + (u.get("thoughtsTokenCount") or 0),
            "prompt_cache_hit_tokens": cached,
            "prompt_cache_miss_tokens": max(prompt - cached, 0)}


async def _gemini_once(route, payload: dict) -> AsyncIterator[dict]:
    parts: list[dict] = []
    usage: dict = {}
    finish = None
    headers = {**providers.auth_headers({"kind": "google"}, route.key),
               "content-type": "application/json"}
    url = f"{route.base_url}/models/{route.model}:streamGenerateContent"
    async with client() as c:
        async with c.stream("POST", url, params={"alt": "sse"},
                            headers=headers, json=payload) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode(errors="replace")
                raise http_error(resp, body, "gemini")
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                chunk = json.loads(line[5:].strip() or "{}")
                if chunk.get("error"):
                    err = chunk["error"]
                    raise ModelError(f"gemini stream error: {err.get('message') or err}",
                                     status=err.get("code") or 500,
                                     retry_after=retry_after({}, json.dumps(err)))
                usage = chunk.get("usageMetadata") or usage
                for cand in (chunk.get("candidates") or [])[:1]:
                    finish = cand.get("finishReason") or finish
                    for p in (cand.get("content") or {}).get("parts") or []:
                        parts.append(p)
                        if p.get("text") and not p.get("thought"):
                            yield {"type": "token", "text": p["text"]}

    texts, calls = [], []
    for i, p in enumerate(parts):
        if p.get("functionCall"):
            fc = p["functionCall"]
            calls.append({"id": fc.get("id") or f"call_{i}", "type": "function",
                          "function": {"name": fc.get("name", ""),
                                       "arguments": json.dumps(fc.get("args") or {})}})
        elif p.get("text") and not p.get("thought"):
            texts.append(p["text"])
    content = "".join(texts)
    cut = finish == "MAX_TOKENS" and bool(content or calls)
    if not content and not calls and finish not in (None, "STOP"):
        content = f"(the model stopped: {finish})"
    yield {"type": "raw", "content": content, "tool_calls": calls,
           **({"finish_reason": "length"} if cut else {}),
           "usage": _gemini_usage(usage),
           "provider_blocks": {"kind": "google", "model": route.model_id,
                               "parts": parts}}


async def google_complete(route, messages: list[dict], tools: list[dict] | None,
                          temperature: float | None) -> AsyncIterator[dict]:
    system, contents = to_gemini(messages)
    payload: dict = {"contents": contents}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        payload["tools"] = gemini_tools(tools)
    gen = {"maxOutputTokens": _max_output(route)}
    t = _temperature(route, temperature)
    if t is not None:
        gen["temperature"] = t
    payload["generationConfig"] = gen
    final = None
    async for ev in retrying(lambda: _gemini_once(route, payload), route.model_id):
        if ev["type"] in ("token", "think", "retry"):
            yield ev
        else:
            final = ev
    yield {**final, "type": "message"}
