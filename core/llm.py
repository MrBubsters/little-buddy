"""Language-model backends behind one small interface.

    reply = await llm.chat(messages, tools=..., model=..., temperature=...)
    reply.content, reply.tool_calls  # [{"id", "name", "arguments": dict}]

Messages use one neutral format and each provider converts it:
    {"role": "system" | "user" | "assistant" | "tool", "content": str}
    assistant turns may carry "tool_calls"; tool turns carry "tool_call_id" and "name".

Add a backend by subclassing Provider and registering it in PROVIDERS.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field

import config


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    prompt_tokens: int | None = None      # prompt size as the server reports it (Ollama includes cached tokens)
    completion_tokens: int | None = None
    prompt_seconds: float | None = None   # time spent reading the prompt (when the server reports it)
    gen_seconds: float | None = None      # time spent writing the reply
    truncated: bool = False               # the reply hit the token limit before the model finished


_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.S)


def _clean(text: str | None) -> str:
    return _THINK_BLOCK.sub("", text or "").strip()


class Provider:
    name = "base"

    async def chat(self, messages: list[dict], tools: list[dict] | None = None, *, model: str,
                   temperature: float, max_tokens: int | None, think: bool | None,
                   schema: dict | None = None) -> Reply:
        """`schema`, when given, is a JSON schema the reply text must follow (structured output)."""
        raise NotImplementedError

    async def embed(self, texts: list[str], model: str) -> list[list[float]]:
        raise NotImplementedError

    async def status(self) -> str:
        return f"✓ {self.name} provider, model '{config.LLM_MODEL}'"


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, base_url: str | None = None):
        from ollama import AsyncClient
        self.base_url = base_url or config.LLM_BASE_URL
        self.client = AsyncClient(host=self.base_url, timeout=config.LLM_TIMEOUT)

    @staticmethod
    def _convert(m: dict) -> dict:
        out = {"role": m["role"], "content": m.get("content") or ""}
        if m.get("tool_calls"):
            out["tool_calls"] = [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in m["tool_calls"]]
        if m["role"] == "tool":
            out["tool_name"] = m.get("name", "")
        return out

    async def chat(self, messages, tools=None, *, model, temperature, max_tokens, think, schema=None):
        options = {"num_ctx": config.LLM_CONTEXT, "temperature": temperature}
        if max_tokens:
            options["num_predict"] = max_tokens
        kwargs = {"model": model, "messages": [self._convert(m) for m in messages],
                  "keep_alive": _keep_alive(), "options": options}
        if tools:
            kwargs["tools"] = tools
        if think is not None:
            kwargs["think"] = think
        if schema:
            kwargs["format"] = schema  # Ollama turns the schema into a grammar: the output can't stray from it
        r = await self.client.chat(**kwargs)
        calls = [{"id": f"call_{i}", "name": c.function.name, "arguments": dict(c.function.arguments or {})}
                 for i, c in enumerate(r.message.tool_calls or [])]
        ns = lambda v: v / 1e9 if v else None  # noqa: E731
        return Reply(_clean(r.message.content), calls, r.prompt_eval_count, r.eval_count,
                     ns(r.prompt_eval_duration), ns(r.eval_duration),
                     truncated=getattr(r, "done_reason", None) == "length" and not calls)

    async def embed(self, texts, model):
        r = await self.client.embed(model=model, input=texts, keep_alive=_keep_alive())
        return [list(v) for v in r.embeddings]

    async def status(self) -> str:
        """Check Ollama is reachable and the model exists, and load it into memory."""
        model = config.LLM_MODEL
        try:
            models = {m.model for m in (await self.client.list()).models}
        except Exception as e:
            return f"✗ Ollama not reachable at {self.base_url} ({e.__class__.__name__}). Is it running?"
        # With SUMMARIZER_LLM_URL set, the fast model lives on that server and is checked there below.
        needed = {model, config.EMBED_MODEL} | ({config.LLM_FAST_MODEL} if not config.SUMMARIZER_LLM_URL else set())
        missing = self._missing(needed, models)
        if missing:
            return f"✗ Model(s) not downloaded: {', '.join(missing)}. Run: ollama pull <name>"
        # An empty prompt makes Ollama load the model without generating anything.
        await self.client.generate(model=model, prompt="", keep_alive=_keep_alive(),
                                   options={"num_ctx": config.LLM_CONTEXT})
        loaded = {m.model: m for m in (await self.client.ps()).models}
        m = loaded.get(model) or loaded.get(f"{model}:latest")
        if not m:
            return f"✓ Model '{model}' ready" + await self._side_note()
        vram = (m.size_vram or 0) / 1e9
        on_gpu = bool(m.size_vram and m.size_vram >= m.size)
        where = "100% GPU" if on_gpu else (f"{vram:.1f} GB on GPU, rest on CPU (slow! lower OLLAMA_NUM_CTX / "
                                           f"MAX_CONTEXT_TOKENS until it fits)")
        return (f"{'✓' if on_gpu else '⚠'} Model '{model}' loaded: {m.size / 1e9:.1f} GB, {where}, "
                f"context {config.LLM_CONTEXT} tokens" + await self._side_note())

    @staticmethod
    def _missing(wanted: set[str], models: set[str]) -> list[str]:
        return sorted(m for m in wanted - {""} if m not in models and f"{m}:latest" not in models)

    async def _side_note(self) -> str:
        """Check the summarizer model on the server that serves it (when that is a separate Ollama)."""
        side = side_provider()
        if side is self or not isinstance(side, OllamaProvider):
            return ""
        try:
            models = {m.model for m in (await side.client.list()).models}
        except Exception as e:  # noqa: BLE001
            return f"; ⚠ summarizer server {side.base_url} not reachable ({e.__class__.__name__})"
        if self._missing({config.LLM_FAST_MODEL}, models):
            return f"; ⚠ summarizer model '{config.LLM_FAST_MODEL}' not downloaded on {side.base_url}"
        return ""


# OpenAI's reasoning models (o1, o3, o4-mini, gpt-5 and later) take max_completion_tokens rather than max_tokens,
# count their hidden reasoning against it, and accept only their default temperature.
_REASONING_MODEL = re.compile(r"^(?:[\w.-]+/)?(?:o\d|gpt-(?:[5-9]|1\d)(?!\d))", re.I)
# "Unsupported parameter: 'max_tokens' ...", "Unsupported value: 'temperature' does not support 0.4 ...",
# "Unrecognized request argument supplied: reasoning_effort"
_REJECTED = re.compile(r"(?:unsupported (?:parameter|value)|unrecognized request argument|not supported|"
                       r"unknown (?:parameter|field)|extra inputs are not permitted)", re.I)


def is_reasoning_model(model: str) -> bool:
    if config.LLM_REASONING_MODEL is not None:
        return config.LLM_REASONING_MODEL
    return bool(_REASONING_MODEL.match(model or ""))


class OpenAIProvider(Provider):
    """Any server speaking the OpenAI chat-completions API, including every model on api.openai.com."""
    name = "openai"

    def __init__(self, base_url: str | None = None):
        import httpx
        self.base_url = (base_url or config.LLM_BASE_URL).rstrip("/")
        headers = {"Authorization": f"Bearer {config.LLM_API_KEY}"} if config.LLM_API_KEY else {}
        self.client = httpx.AsyncClient(base_url=self.base_url, headers=headers, timeout=config.LLM_TIMEOUT)
        self.dropped: dict[str, set[str]] = {}  # model -> request fields its server refused, left out from then on

    @staticmethod
    def _convert(m: dict) -> dict:
        out = {"role": m["role"], "content": m.get("content") or ""}
        if m.get("tool_calls"):
            out["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                 for c in m["tool_calls"]]
        if m["role"] == "tool":
            out["tool_call_id"] = m.get("tool_call_id", "")
        return out

    def _payload(self, messages, tools, *, model, temperature, max_tokens, think, schema) -> dict:
        payload = {"model": model, "messages": [self._convert(m) for m in messages]}
        if is_reasoning_model(model):
            if max_tokens:  # the limit covers the hidden reasoning too: leave room for it
                payload["max_completion_tokens"] = max_tokens + config.LLM_REASONING_TOKENS
            effort = config.LLM_REASONING_EFFORT or ("low" if think is False else "")
            if effort:
                payload["reasoning_effort"] = effort
        else:
            payload["temperature"] = temperature
            if max_tokens:
                payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = tools
        if schema:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "decision", "schema": schema, "strict": True}}
        for name in sorted(self.dropped.get(model, ()), key=lambda n: n != "max_tokens"):  # rename before removals
            if name == "max_tokens" and "max_tokens" in payload:  # some servers only know the newer name
                payload["max_completion_tokens"] = payload.pop("max_tokens")
            else:
                payload.pop(name, None)
        return payload

    def _refused_field(self, response, payload: dict) -> str | None:
        """The request field a 400 says the model doesn't take, if it names one we can do without."""
        if response.status_code != 400:
            return None
        try:
            err = response.json().get("error") or {}
            text = f"{err.get('param') or ''} {err.get('message') or ''}" if isinstance(err, dict) else str(err)
        except ValueError:
            text = response.text
        if not _REJECTED.search(text):
            return None
        for name in ("max_tokens", "temperature", "reasoning_effort", "max_completion_tokens"):
            if name in payload and re.search(rf"\b{name}\b", text):
                return name
        return None

    async def chat(self, messages, tools=None, *, model, temperature, max_tokens, think, schema=None):
        while True:
            payload = self._payload(messages, tools, model=model, temperature=temperature, max_tokens=max_tokens,
                                    think=think, schema=schema)
            r = await self.client.post("/chat/completions", json=payload)
            refused = self._refused_field(r, payload)
            if not refused or refused in self.dropped.get(model, set()):
                break
            how = "max_completion_tokens instead" if refused == "max_tokens" else "without it"
            print(f"[llm] {model} doesn't take '{refused}'; sending {how} from now on")
            self.dropped.setdefault(model, set()).add(refused)
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]
        msg = choice["message"]
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            raw = c["function"].get("arguments") or "{}"
            args = repair_json(raw) if isinstance(raw, str) else raw
            if not isinstance(args, dict):
                raise MalformedToolCall(f"tool call arguments for {c['function'].get('name')} aren't valid JSON: {raw!r:.200}")
            calls.append({"id": c.get("id") or f"call_{i}", "name": c["function"]["name"], "arguments": args})
        usage = data.get("usage") or {}
        return Reply(_clean(msg.get("content")), calls, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                     truncated=choice.get("finish_reason") == "length" and not calls)

    async def embed(self, texts, model):
        r = await self.client.post("/embeddings", json={"model": model, "input": texts})
        r.raise_for_status()
        return [d["embedding"] for d in r.json()["data"]]

    async def status(self) -> str:
        try:
            r = await self.client.get("/models")
            r.raise_for_status()
            ids = {m.get("id") for m in r.json().get("data", [])}
        except Exception as e:
            return f"✗ LLM server not reachable at {self.base_url} ({e.__class__.__name__})"
        note = "" if not ids or config.LLM_MODEL in ids else f" (server lists: {', '.join(sorted(ids)[:5])})"
        return f"✓ OpenAI-compatible server at {self.base_url}, model '{config.LLM_MODEL}'{note}"


PROVIDERS = {"ollama": OllamaProvider, "openai": OpenAIProvider}


class MalformedToolCall(ValueError):
    """The model produced a tool call that isn't valid JSON (worth asking again)."""


def repair_json(raw: str):
    """Parse JSON a model wrote, forgiving the usual slips: code fences, trailing commas, single quotes,
    a missing closing brace. Returns None when it can't be read."""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    for attempt in range(4):
        try:
            return json.loads(text)
        except ValueError:
            pass
        if attempt == 0:
            m = re.search(r"\{.*\}", text, re.S)
            text = m[0] if m else text
        elif attempt == 1:
            text = re.sub(r",\s*([}\]])", r"\1", text)
        elif attempt == 2:
            text = text + "}" * max(0, text.count("{") - text.count("}"))
        else:
            try:
                import ast
                value = ast.literal_eval(text)
                return value if isinstance(value, (dict, list)) else None
            except (ValueError, SyntaxError):
                return None
    return None


def _keep_alive():
    """OLLAMA_KEEP_ALIVE as Ollama wants it: a duration string ("30m") or a number (-1 = stay loaded)."""
    v = str(config.OLLAMA_KEEP_ALIVE).strip()
    try:
        return int(v)
    except ValueError:
        return v


_provider: Provider | None = None
_side: Provider | None = None
_slots = asyncio.Semaphore(max(1, config.LLM_CONCURRENCY))
STATS = {"requests": 0, "last_prompt_tokens": None, "retries": 0, "errors": 0, "last_latency": None,
         "last_error": None}


def tokens(text: str) -> int:
    """Rough token count (deliberately on the high side, so budgets don't overflow)."""
    return len(text) // 3 + 1


def provider() -> Provider:
    global _provider
    if _provider is None:
        if config.LLM_PROVIDER not in PROVIDERS:
            raise ValueError(f"Unknown LLM_PROVIDER '{config.LLM_PROVIDER}'. Options: {', '.join(PROVIDERS)}")
        _provider = PROVIDERS[config.LLM_PROVIDER]()
    return _provider


def side_provider() -> Provider:
    """The endpoint for side jobs (SUMMARIZER_LLM_URL): a second GPU or machine. Defaults to the router's."""
    global _side
    if not config.SUMMARIZER_LLM_URL:
        return provider()
    if _side is None:
        kind = "openai" if config.SUMMARIZER_LLM_URL.rstrip("/").endswith("/v1") else "ollama"
        _side = PROVIDERS[kind](config.SUMMARIZER_LLM_URL)
    return _side


def set_provider(p: Provider) -> None:
    """Swap the backend (tests use a scripted fake)."""
    global _provider
    _provider = p


def _retryable(e: Exception) -> bool:
    """Worth sending again: the connection dropped, the server hiccupped, or the model garbled a tool call."""
    if isinstance(e, (MalformedToolCall, ConnectionError, asyncio.TimeoutError, TimeoutError)):
        return True
    name = e.__class__.__name__
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if name == "ResponseError":  # ollama: 5xx, or 4xx/5xx "error parsing tool call"
        return bool(status and status >= 500) or "tool call" in str(e).lower()
    if name == "HTTPStatusError":
        return bool(status and (status >= 500 or status == 429))
    return name in ("ConnectError", "ReadError", "RemoteProtocolError", "ReadTimeout", "ConnectTimeout",
                    "WriteError", "PoolTimeout", "TransportError")


async def chat(messages: list[dict], tools: list[dict] | None = None, *, model: str | None = None,
               temperature: float | None = None, max_tokens: int | None = None,
               think: bool | None = None, schema: dict | None = None, side: bool = False) -> Reply:
    """One model request. `side=True` sends it to the summarizer profile (LLM_FAST_MODEL / SUMMARIZER_LLM_URL)."""
    import time
    think = config.LLM_THINK if think is None else (think if config.LLM_THINK is not None else None)
    backend = side_provider() if side else provider()
    model = model or (config.LLM_FAST_MODEL if side else config.LLM_MODEL)
    temperature = config.LLM_TEMPERATURE if temperature is None else temperature
    kwargs = {"model": model, "max_tokens": max_tokens, "think": think}
    if schema:
        kwargs["schema"] = schema
    attempt = 0
    while True:
        started = time.monotonic()
        try:
            async with _slots:
                reply = await backend.chat(messages, tools, temperature=temperature, **kwargs)
            break
        except Exception as e:  # noqa: BLE001
            STATS["last_error"] = f"{e.__class__.__name__}: {e}"[:200]
            if attempt >= config.LLM_RETRIES or not _retryable(e):
                STATS["errors"] += 1
                raise
            attempt += 1
            STATS["retries"] += 1
            print(f"[llm] {e.__class__.__name__}: {str(e)[:160]} — retry {attempt}/{config.LLM_RETRIES}")
            if isinstance(e, MalformedToolCall) or "tool call" in str(e).lower():
                temperature = 0.0  # a garbled tool call: ask again without randomness
            else:
                await asyncio.sleep(min(1.5 * attempt, 5))
    STATS["requests"] += 1
    STATS["last_latency"] = round(time.monotonic() - started, 2)
    if reply.prompt_tokens:
        STATS["last_prompt_tokens"] = reply.prompt_tokens
    return reply


async def embed(texts: list[str]) -> list[list[float]] | None:
    """Embeddings for texts, or None when no EMBED_MODEL is configured."""
    if not config.EMBED_MODEL or not texts:
        return None
    async with _slots:
        return await provider().embed(texts, config.EMBED_MODEL)


async def status() -> str:
    return await provider().status()


async def ping() -> dict:
    """Reachability and latency of the model endpoint, without generating anything (for /health)."""
    import time
    started = time.monotonic()
    try:
        # A short-lived connection of its own: the probe must not queue behind (or share the fate of) the
        # connection a long generation is using.
        p = provider()
        if isinstance(p, OllamaProvider):
            from ollama import AsyncClient
            probe = AsyncClient(host=p.base_url, timeout=5)
            loaded = {m.model for m in (await asyncio.wait_for(probe.ps(), 5)).models}
            extra = {"loaded": config.LLM_MODEL in loaded or f"{config.LLM_MODEL}:latest" in loaded}
        elif isinstance(p, OpenAIProvider):
            import httpx
            async with httpx.AsyncClient(base_url=p.base_url, headers=dict(p.client.headers), timeout=5) as probe:
                r = await probe.get("/models")
            r.raise_for_status()
            extra = {}
        else:
            extra = {}
        return {"ok": True, "latency_ms": round((time.monotonic() - started) * 1000), **extra}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{e.__class__.__name__}: {e}"[:200]}
