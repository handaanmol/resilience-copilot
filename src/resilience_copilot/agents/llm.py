"""Claude client wrapper: one place for model ids, prices, timeouts, retries, tracing and typed outputs.

Every agent calls Claude through `LLM`, so every call is measured the same way (tokens, latency, cost) and
appears in the trace printed by `rc ask --trace`.

Typed outputs: `LLM.structured()` uses structured outputs (`output_config.format` with a JSON schema made
from a Pydantic model), then validates the reply with Pydantic. Agents hand each other checked data, not
free text. (We first used forced tool calls; Sonnet 5.5 rejects `tool_choice` type "tool", see BRIEF.)

The API key is read by the Anthropic SDK from the ANTHROPIC_API_KEY environment variable. It is never
stored in the repo.

Used by: roles.py, pipeline.py, cli.py (`rc ask`). Tests inject a fake client.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"

# USD per million tokens (input, output), from the Claude models overview, Dec 2026.
# Haiku is listed as "from" $0.10 / $0.50; treat costs as estimates.
PRICES: dict[str, tuple[float, float]] = {
    HAIKU: (0.10, 0.50),
    SONNET: (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

# Cache pricing multipliers on the base input price (prompt-caching docs, Dec 2026):
# writes (5-minute TTL) cost 1.25x; reads cost 0.1x (Haiku) or 0.05x (Sonnet/Opus).
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = {HAIKU: 0.10, SONNET: 0.05, "claude-opus-5-5": 0.05}

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class Features:
    """Milestone-4 optimisations, each switchable so `rc bench` can measure before vs after on the same code.

    Attributes:
        cache: Prompt caching (top-level `cache_control`, automatic breakpoint) on every call. RC_CACHE.
        trim: Retrievers see compact documents (headings + previews), not full text. RC_TRIM.
        doc_cache: Documents fetched once per question and shared by all agents. RC_DOC_CACHE.
        planner: "v2" = distinct, short angles (fewer for simple questions); "v1" = milestone-3 prompt. RC_PLANNER.
    """

    cache: bool = True
    trim: bool = True
    doc_cache: bool = True
    planner: str = "v2"

    @classmethod
    def from_env(cls) -> "Features":
        """Read switches from environment variables ("0"/"off"/"false" disables).

        Returns:
            Features with defaults (all optimisations on) for unset variables.
        """
        import os

        def on(name: str) -> bool:
            """Whether a boolean switch is enabled.

            Args:
                name: Environment variable name.

            Returns:
                False only for "0", "off", "false", "no".
            """
            return os.environ.get(name, "1").strip().lower() not in {"0", "off", "false", "no"}

        return cls(cache=on("RC_CACHE"), trim=on("RC_TRIM"), doc_cache=on("RC_DOC_CACHE"),
                   planner=os.environ.get("RC_PLANNER", "v2"))


class AgentError(RuntimeError):
    """Raised when an agent can't finish (API unreachable, bad key, output never valid); one actionable line."""


@dataclass
class CallRecord:
    """One Claude API call, as recorded in the trace.

    Attributes:
        agent: Which agent made the call, e.g. "router" or "retriever[2]".
        model: Model id used.
        input_tokens: Prompt tokens billed.
        output_tokens: Completion tokens billed.
        ms: Wall-clock latency in milliseconds.
        cost_usd: Estimated cost from PRICES, including cache writes and reads.
        cache_write: Tokens written to the prompt cache (billed at 1.25x).
        cache_read: Tokens read from the prompt cache (billed at 0.05-0.1x).
    """

    agent: str
    model: str
    input_tokens: int
    output_tokens: int
    ms: int
    cost_usd: float
    cache_write: int = 0
    cache_read: int = 0


@dataclass
class Tracer:
    """Collects Claude calls and notable events (tool calls, review verdicts) for one question.

    Attributes:
        calls: Every Claude API call, in order.
        events: Human-readable lines such as "retriever[1] -> search_knowledge_base(...)".
    """

    calls: list[CallRecord] = field(default_factory=list)
    events: list[str] = field(default_factory=list)

    def event(self, agent: str, message: str) -> None:
        """Record one event line.

        Args:
            agent: Agent name.
            message: What happened.
        """
        self.events.append(f"{agent:<13} {message}")

    def totals(self) -> dict[str, float]:
        """Sum tokens and cost over all calls.

        Returns:
            {"calls", "input_tokens", "output_tokens", "cache_write", "cache_read", "cost_usd"}.
            input_tokens excludes cached tokens (as the API reports it).
        """
        return {
            "calls": len(self.calls),
            "input_tokens": sum(c.input_tokens for c in self.calls),
            "output_tokens": sum(c.output_tokens for c in self.calls),
            "cache_write": sum(c.cache_write for c in self.calls),
            "cache_read": sum(c.cache_read for c in self.calls),
            "cost_usd": round(sum(c.cost_usd for c in self.calls), 5),
        }


def assistant_content(msg: Any) -> list[dict]:
    """Turn a reply into the `content` of the assistant turn we send back, obeying the API's rules.

    The API rejects empty text blocks ("text content blocks must be non-empty"), but replies that call a
    tool can include one. Empty text blocks are dropped; a reply with nothing left becomes "(no output)".

    Args:
        msg: A Messages API reply (SDK object or test fake).

    Returns:
        A non-empty list of content-block dicts.
    """
    blocks = [block_to_param(b) for b in msg.content]
    blocks = [b for b in blocks if b["type"] != "text" or b["text"].strip()]
    return blocks or [{"type": "text", "text": "(no output)"}]


def block_to_param(block: Any) -> dict:
    """Convert a response content block into the dict form used to send it back in `messages`.

    Works for SDK objects and for the simple fakes used in tests.

    Args:
        block: A content block with `.type` "text" or "tool_use".

    Returns:
        {"type": "text", "text": ...} or {"type": "tool_use", "id": ..., "name": ..., "input": ...}.
    """
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    return {"type": "text", "text": getattr(block, "text", "")}


class LLM:
    """Async Claude client used by all agents."""

    def __init__(self, client: Any = None, tracer: Tracer | None = None, features: Features | None = None):
        """Create the wrapper.

        Args:
            client: An `anthropic.AsyncAnthropic` (or a test fake with `.messages.create`). None creates a
                real client with a 60 s timeout and 3 automatic retries (rate limits, 5xx, connection drops).
            tracer: Where calls are recorded; a new Tracer if None.
            features: Optimisation switches; read from the environment if None.
        """
        if client is None:
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(timeout=60.0, max_retries=3)
        self.client = client
        self.tracer = tracer or Tracer()
        self.features = features or Features.from_env()

    async def create(self, *, agent: str, model: str, system: str, messages: list[dict],
                     tools: list[dict] | None = None, tool_choice: dict | None = None,
                     output_config: dict | None = None, max_tokens: int = 2048, cache: bool = False) -> Any:
        """Call Claude once and record tokens, latency and cost.

        Args:
            agent: Agent name for the trace.
            model: Model id (HAIKU or SONNET).
            system: System prompt.
            messages: Conversation so far, in Messages API format.
            tools: Tool definitions (name, description, input_schema), if any.
            tool_choice: Optional tool choice. Avoid type "tool"/"any": some models reject it (400).
            output_config: e.g. {"format": {"type": "json_schema", "schema": {...}}} for structured output.
            cache: Request prompt caching for this call. Only worth it when the same prefix will be sent again
                (multi-turn agent loops): a cache write costs 1.25x and pays off only if read back. One-shot calls
                that set this would just pay the surcharge (measured: bench/results/optimized.json).
            max_tokens: Output token limit.

        Returns:
            The SDK Message (content blocks, stop_reason, usage).

        Raises:
            AgentError: If the API call fails after the SDK's own retries (auth, network, invalid request).
        """
        kwargs: dict[str, Any] = {"model": model, "system": system, "messages": messages, "max_tokens": max_tokens}
        if tools:
            kwargs["tools"] = tools
        if tool_choice:
            kwargs["tool_choice"] = tool_choice
        if output_config:
            kwargs["output_config"] = output_config
        if self.features.cache and cache:
            # Automatic caching: the breakpoint moves to the last cacheable block, so each turn of an agent loop
            # reuses the previous turn's prefix. Prompts under 512 tokens are simply not cached (no error).
            kwargs["cache_control"] = {"type": "ephemeral"}
        start = time.perf_counter()
        try:
            msg = await self.client.messages.create(**kwargs)
        except Exception as e:  # anthropic.APIError subclasses, httpx errors
            name = type(e).__name__
            hint = " Set ANTHROPIC_API_KEY (see docs/SETUP.md)." if "Authentication" in name or "api_key" in str(e) else ""
            raise AgentError(f"{agent}: Claude API call failed ({name}: {str(e)[:200]}).{hint}") from e
        ms = int((time.perf_counter() - start) * 1000)
        pin, pout = PRICES.get(model, (0.0, 0.0))
        u = msg.usage
        cw = getattr(u, "cache_creation_input_tokens", 0) or 0
        cr = getattr(u, "cache_read_input_tokens", 0) or 0
        cost = (u.input_tokens * pin + cw * pin * CACHE_WRITE_MULT + cr * pin * CACHE_READ_MULT.get(model, 0.1)
                + u.output_tokens * pout) / 1_000_000
        self.tracer.calls.append(CallRecord(agent=agent, model=model, input_tokens=u.input_tokens,
                                            output_tokens=u.output_tokens, ms=ms, cost_usd=cost,
                                            cache_write=cw, cache_read=cr))
        return msg

    async def structured(self, *, agent: str, model: str, system: str, user: str, schema: type[T],
                         tool_name: str, max_tokens: int = 2048) -> T:
        """Get a typed result using structured outputs (`output_config.format`, JSON schema), then validate.

        Claude's reply is constrained to `schema` (sent in strict form, see `strict_schema`), parsed as JSON and
        validated with Pydantic, which also enforces the limits the API schema can't carry (lengths, counts).
        If validation fails, the error is sent back once so Claude can correct itself.

        Why not a forced tool call: `tool_choice` type "tool"/"any" is rejected by some current models
        (Sonnet 5.5 returned 400), while `output_config` works on all models.

        Args:
            agent: Agent name for the trace.
            model: Model id.
            system: System prompt.
            user: User message.
            schema: Pydantic model describing the expected output.
            tool_name: Label used in trace/error messages (kept for readability, e.g. "submit_route").
            max_tokens: Output token limit.

        Returns:
            A validated instance of `schema`.

        Raises:
            AgentError: If the output is still invalid after one correction attempt.
        """
        output_config = {"format": {"type": "json_schema", "schema": strict_schema(schema)}}
        messages: list[dict] = [{"role": "user", "content": user}]
        error = ""
        for attempt in range(2):
            msg = await self.create(agent=agent, model=model, system=system, messages=messages,
                                    output_config=output_config, max_tokens=max_tokens)
            text = "".join(getattr(b, "text", "") for b in msg.content if b.type == "text")
            try:
                return schema.model_validate_json(text)
            except ValidationError as e:
                error = " ".join(str(e).split())[:800]  # one line: it ends up in a CLI error message
            if attempt == 0:
                self.tracer.event(agent, f"invalid {tool_name} output, asking for a fix: {error[:100]}")
                messages += [{"role": "assistant", "content": text or "(empty)"},
                             {"role": "user", "content": f"That output was invalid: {error}\nReturn corrected JSON only."}]
        raise AgentError(f"{agent}: output did not match {schema.__name__} after a retry: {error[:200]}")


_UNSUPPORTED_KEYS = {"title", "default", "minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum",
                     "exclusiveMaximum", "minItems", "maxItems", "pattern"}


def strict_schema(model: type[BaseModel]) -> dict:
    """Convert a Pydantic model's JSON schema into the strict form structured outputs accept.

    - `$ref`/`$defs` are inlined (one self-contained schema).
    - Every object gets `additionalProperties: false`.
    - Keywords the API may not support (lengths, counts, ranges, patterns, titles, defaults) are dropped;
      Pydantic still enforces them when the reply is validated.

    Args:
        model: The Pydantic model class.

    Returns:
        A plain JSON-schema dict.
    """
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node: Any) -> Any:
        """Recursively inline refs, drop unsupported keys and close objects.

        Args:
            node: Any part of the schema.

        Returns:
            The cleaned part.
        """
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return walk(defs[node["$ref"].split("/")[-1]])
        out = {k: walk(v) for k, v in node.items() if k not in _UNSUPPORTED_KEYS}
        if out.get("type") == "object":
            out["additionalProperties"] = False
        return out

    return walk(raw)
