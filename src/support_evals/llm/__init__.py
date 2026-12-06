"""LLM backends. `get_client()` picks one from SE_LLM_BACKEND (claude_cli | anthropic | replay | auto)."""

from __future__ import annotations

import os

from support_evals.llm.base import LLMClient, LLMError, LLMResponse, ReplayMiss
from support_evals.llm.cache import DiskCache

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"

_clients: dict[tuple[str, str], LLMClient] = {}


def backend_name() -> str:
    # The API key is a small shared budget: it is only used when explicitly requested (SE_LLM_BACKEND=anthropic).
    b = os.environ.get("SE_LLM_BACKEND", "auto")
    return "claude_cli" if b == "auto" else b


def get_client(model: str = HAIKU, backend: str | None = None) -> LLMClient:
    b = backend or backend_name()
    k = (b, model)
    if k not in _clients:
        cache = DiskCache()
        if b == "replay":
            from support_evals.llm.replay import ReplayClient
            _clients[k] = ReplayClient(model, cache)
        elif b == "anthropic":
            from support_evals.llm.anthropic_api import AnthropicClient
            from support_evals.llm.claude_cli import ClaudeCLIClient
            # SE_API_NO_FALLBACK=1: over the cap, fail (and stop the run) instead of silently switching to the CLI
            fb = None if os.environ.get("SE_API_NO_FALLBACK") == "1" else ClaudeCLIClient(model, cache=cache)
            _clients[k] = AnthropicClient(model, cache, fallback=fb)
        elif b == "claude_cli":
            from support_evals.llm.claude_cli import ClaudeCLIClient
            _clients[k] = ClaudeCLIClient(model, cache=cache)
        else:
            raise ValueError(f"unknown SE_LLM_BACKEND {b}")
    return _clients[k]


def serving_client(model: str, backend: str, *, timeout_s: float, cache: bool) -> LLMClient:
    """The client the chat service uses. Unlike `get_client` (evaluation runs): the backend comes from the validated
    service config, never from an env default; there is no silent fallback to the subscription CLI when the API
    budget is reached (the call fails, the turn hands off); each call is bounded by the turn deadline so an abandoned
    call frees its worker; and with `cache=False` prompts and replies are not written to disk."""
    from support_evals.llm.cache import NullCache

    store: DiskCache | NullCache = DiskCache() if cache else NullCache()
    if backend == "anthropic":
        from support_evals.llm.anthropic_api import AnthropicClient
        return AnthropicClient(model, store, fallback=None, timeout_s=timeout_s, attempts=2)  # type: ignore[arg-type]
    if backend == "replay":
        from support_evals.llm.replay import ReplayClient
        return ReplayClient(model, store)  # type: ignore[arg-type]
    if backend == "claude_cli":  # demo mode only (config refuses it otherwise)
        from support_evals.llm.claude_cli import ClaudeCLIClient
        return ClaudeCLIClient(model, timeout_s=timeout_s, max_retries=0, cache=store)  # type: ignore[arg-type]
    raise ValueError(f"unknown service LLM backend {backend!r}")


__all__ = ["LLMClient", "LLMError", "LLMResponse", "ReplayMiss", "DiskCache", "get_client", "serving_client", "HAIKU", "SONNET"]
