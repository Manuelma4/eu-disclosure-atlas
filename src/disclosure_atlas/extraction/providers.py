"""LLM providers behind one small interface: JSON in a given schema, from a system prompt and a document.

Configuration comes from the environment, and none is required:

- ``ATLAS_LLM_PROVIDER``: ``anthropic``, ``ollama`` or ``none``. When unset, ``anthropic`` is used if
  ``ANTHROPIC_API_KEY`` is set, else ``ollama`` if ``OLLAMA_HOST`` is set, else no provider.
- ``ATLAS_LLM_MODEL``: overrides the model (defaults: ``claude-opus-5-5`` and ``qwen3:14b``).
- ``OLLAMA_HOST``: Ollama base URL (default ``http://localhost:11434``).

Sending a document to a hosted model sends the declarant's name with it. That is why the fallback is opt-in
and why a local model (Ollama) is a first-class option; see docs/sources/fr_amf_pdmr.md.
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import Any, Protocol, runtime_checkable

import httpx

PROVIDER_ENV = "ATLAS_LLM_PROVIDER"
MODEL_ENV = "ATLAS_LLM_MODEL"
DEFAULT_CLAUDE_MODEL = "claude-opus-5-5"
DEFAULT_OLLAMA_MODEL = "qwen3:14b"
DEFAULT_OLLAMA_HOST = "http://localhost:11434"


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ProviderError("duplicate field in model answer")
    return fields


def _finite_number(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ProviderError("non-finite number in model answer")
    return value


def _check_json_tree(value: Any, depth: int = 0) -> None:
    # The filing schema is shallow. Bound nesting even if the host raised
    # Python's recursion limit, and reject lone surrogates from JSON escapes.
    if depth > 64:
        raise ProviderError("model answer exceeds the nesting limit")
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, child in value.items():
            key.encode("utf-8")
            _check_json_tree(child, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json_tree(item, depth + 1)


def parse_json_object(text: str) -> dict[str, Any]:
    """The JSON object in a model's answer, tolerating Markdown fences or text around it."""
    text = text.strip()
    candidates = [text]
    # Keep every object in the same candidate, even across Markdown
    # fences. Selecting the first block could discard a correction.
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        # Permit numeric citations in the surrounding prose. Other square
        # brackets can enclose an array whose only object is the filing.
        surrounding = (text[:start], text[end + 1:])
        if all(re.fullmatch(r"(?:[^\[\]]|\[[0-9]+\])*", part) for part in surrounding):
            candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(
                candidate, object_pairs_hook=_unique_fields, parse_float=_finite_number, parse_constant=_finite_number
            )
            _check_json_tree(value)
        except json.JSONDecodeError:
            continue
        except (ValueError, RecursionError):
            raise ProviderError("model answer cannot be decoded safely") from None
        # A complete array is not prose surrounding a single filing.
        if not isinstance(value, dict):
            raise ProviderError("expected one JSON object")
        return value
    raise ProviderError("the answer contains no JSON object")


class ProviderError(RuntimeError):
    """The provider could not return a usable answer (refusal, truncation, transport error)."""


@runtime_checkable
class LLMProvider(Protocol):
    @property
    def model(self) -> str: ...

    def complete_json(self, system: str, document: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Return a JSON object conforming to ``schema`` (validation is the caller's job)."""


@runtime_checkable
class ReportsModel(Protocol):
    def complete_json_with_model(
        self, system: str, document: str, schema: dict[str, Any]
    ) -> tuple[dict[str, Any], str]:
        """Return the answer and its model identifier from the same response."""


class AnthropicProvider:
    """Claude API with JSON-schema structured outputs (``output_config.format``)."""

    def __init__(self, model: str = DEFAULT_CLAUDE_MODEL, client: Any | None = None, effort: str = "medium") -> None:
        if client is None:
            import anthropic  # optional dependency: pip install -e '.[llm]'

            client = anthropic.Anthropic()
        self._client = client
        self._model = model
        self.effort = effort

    @property
    def model(self) -> str:
        return self._model

    def complete_json(self, system: str, document: str, schema: dict[str, Any]) -> dict[str, Any]:
        return self.complete_json_with_model(system, document, schema)[0]

    def complete_json_with_model(
        self, system: str, document: str, schema: dict[str, Any]
    ) -> tuple[dict[str, Any], str]:
        # Server-side fallback: if a safety classifier declines, the API retries on a fallback model.
        with self._client.beta.messages.stream(
            model=self._model,
            max_tokens=32000,
            system=system,
            messages=[{"role": "user", "content": document}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            response = stream.get_final_message()
        # This request has no tools or custom stop sequences. A paused
        # turn can already contain a parseable but incomplete filing.
        reason = getattr(response, "stop_reason", None)
        if reason != "end_turn":
            # The connector logs the failure. Keep arbitrary response text out of it.
            if reason not in ("max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal",
                              "model_context_window_exceeded"):
                raise ProviderError(f"{self._model} returned an unknown stop reason")
            raise ProviderError(f"{self._model} stopped with {reason}")
        # Only the assistant's final text can supply a filing. Thinking
        # blocks carry no filing text, and this request offers no tools.
        content = getattr(response, "content", None)
        if getattr(response, "role", "assistant") != "assistant" or not isinstance(content, list):
            raise ProviderError(f"{self._model} returned an unexpected response block or role")
        parts = []
        for block in content:
            kind = getattr(block, "type", None)
            if kind in ("thinking", "redacted_thinking"):
                continue
            if kind != "text":
                raise ProviderError(f"{self._model} returned an unexpected response block")
            text = getattr(block, "text", None)
            if not isinstance(text, str):
                raise ProviderError(f"{self._model} returned invalid text")
            parts.append(text)
        reported = getattr(response, "model", None)
        if reported is None:
            reported = "unreported"
        elif not isinstance(reported, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", reported):
            raise ProviderError("Invalid response model identifier")
        return parse_json_object("".join(parts)), reported


def _ollama_tag(name: str) -> str:
    # A registry port is part of the host, not a model tag.
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


class OllamaProvider:
    """A local model served by Ollama, constrained by the JSON schema through ``format``."""

    def __init__(self, model: str = DEFAULT_OLLAMA_MODEL, host: str | None = None, timeout: float = 600.0) -> None:
        self._model = model
        self.host = (host or os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST).rstrip("/")
        if "://" not in self.host:
            self.host = f"http://{self.host}"
        self.timeout = timeout

    @property
    def model(self) -> str:
        return self._model

    def complete_json(self, system: str, document: str, schema: dict[str, Any]) -> dict[str, Any]:
        # Not every local model honours ``format`` strictly, so the schema is also spelled out in the prompt.
        # Thinking is off: reasoning models otherwise spend the output budget before writing the answer.
        system = f"{system}\nAnswer with one JSON object that validates against this JSON schema:\n{json.dumps(schema)}"
        payload = {
            "model": self._model,
            "stream": False,
            "think": False,
            "format": schema,
            "options": {"temperature": 0, "num_ctx": 32768},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": document}],
        }
        try:
            response = httpx.post(f"{self.host}/api/chat", json=payload, timeout=self.timeout)
            response.raise_for_status()
            envelope = response.json(object_pairs_hook=_unique_fields)
        except (httpx.HTTPError, ValueError, RecursionError) as exc:
            raise ProviderError(f"ollama {self._model}: invalid chat response") from exc
        # A truncated generation can still contain a valid subset of the filing.
        if (not isinstance(envelope, dict) or envelope.get("error") is not None
                or envelope.get("done", True) is not True or envelope.get("done_reason", "stop") != "stop"):
            raise ProviderError(f"ollama {self._model}: incomplete chat response")
        reported = envelope.get("model", self._model)
        if not isinstance(reported, str) or _ollama_tag(reported) != _ollama_tag(self._model):
            raise ProviderError(f"ollama {self._model}: unexpected response model")
        message = envelope.get("message")
        # No tools were offered. A tool request or an echoed prompt
        # cannot serve as the extracted filing, even if its JSON parses.
        if (not isinstance(message, dict) or message.get("role", "assistant") != "assistant"
                or message.get("tool_calls", []) != []):
            raise ProviderError(f"ollama {self._model}: expected a final assistant message")
        content = message.get("content")
        if not isinstance(content, str):
            raise ProviderError(f"ollama {self._model}: expected message content as text")
        return parse_json_object(content)


def provider_from_env(env: dict[str, str] | None = None) -> LLMProvider | None:
    """The configured provider, or None when no LLM is configured (the default)."""
    env = dict(os.environ) if env is None else env
    choice = (env.get(PROVIDER_ENV) or "").strip().casefold()
    if not choice:
        choice = "anthropic" if env.get("ANTHROPIC_API_KEY") else "ollama" if env.get("OLLAMA_HOST") else "none"
    model = env.get(MODEL_ENV) or None
    if choice == "none":
        return None
    if choice == "anthropic":
        return AnthropicProvider(model=model or DEFAULT_CLAUDE_MODEL)
    if choice == "ollama":
        return OllamaProvider(model=model or DEFAULT_OLLAMA_MODEL, host=env.get("OLLAMA_HOST"))
    raise ValueError(f"unknown {PROVIDER_ENV}={choice!r}; expected anthropic, ollama or none")
