"""
Model fallback chain.

Wraps an ordered list of LLM interfaces (Gemini, Groq, OpenRouter, Ollama, …)
and tries each in turn when the active provider hits a quota or transient error.
When fallback providers are available behind the active provider, quota failures
rotate immediately (retry_count=1) instead of stalling inside per-provider sleeps.
"""

import logging
import re
import threading
import time
from typing import Callable, List, Optional, Union

from .llm import LLMInterface
from .llm_compat import OpenAICompatibleLLMInterface

logger = logging.getLogger(__name__)

AnyLLM = Union[LLMInterface, OpenAICompatibleLLMInterface]

_QUOTA_SIGNALS = (
    "quota",
    "rate limit",
    "rate-limit",
    "rate_limit",
    "ratelimit",
    "rate-limited",
    "too many requests",
    "daily request quota",
    "per-minute rate limit",
)

_TRANSIENT_SIGNALS = (
    "timed out",
    "timeout",
    "connection",
    "read timeout",
    "connect timeout",
    "service unavailable",
)


def _is_quota_error(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 429:
        return True
    low = str(exc).lower()
    if any(signal in low for signal in _QUOTA_SIGNALS):
        return True
    return bool(re.search(r"\b429\b", low))


def _is_transient_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (502, 503, 504):
        return True
    low = str(exc).lower()
    if any(signal in low for signal in _TRANSIENT_SIGNALS):
        return True
    return bool(re.search(r"\b(?:502|503|504)\b", low))


def _invoke_llm(llm: AnyLLM, prompt: str, retry_count: int, stop: Optional[List[str]]) -> str:
    """Call llm.generate forwarding retry_count and stop if supported."""
    try:
        return llm.generate(prompt, retry_count=retry_count, stop=stop)
    except TypeError:
        try:
            return llm.generate(prompt, stop=stop)  # type: ignore[call-arg]
        except TypeError:
            return llm.generate(prompt)


class ModelFallbackChain:
    """Ordered chain of LLM interfaces with fast automatic fallback on quota errors."""

    def __init__(
        self,
        interfaces: List[AnyLLM],
        switch_callback: Optional[Callable[[str, str], None]] = None,
    ):
        if not interfaces:
            raise ValueError("ModelFallbackChain requires at least one interface.")
        self.interfaces = interfaces
        self.switch_callback = switch_callback
        self._current_index = 0
        self._lock = threading.Lock()
        self._last_switch_time: float = 0.0
        # Allow true concurrency (up to 4 parallel workers) on the primary provider,
        # while serializing free-tier fallback providers (Groq, OpenRouter) at 1.
        self._provider_semaphores = [
            threading.Semaphore(4 if idx == 0 else 1)
            for idx in range(len(interfaces))
        ]

    @property
    def current(self) -> AnyLLM:
        return self.interfaces[self._current_index]

    @property
    def current_name(self) -> str:
        llm = self.current
        return getattr(llm, "provider_name", None) or getattr(llm, "model_name", str(llm))

    def generate(
        self,
        prompt: str,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> str:
        """
        Generate a response, rotating immediately to fallback providers on quota/transient errors.
        """
        with self._lock:
            if self._current_index > 0 and (time.time() - self._last_switch_time) > 60.0:
                logger.info("Auto-resetting to primary provider after cooldown.")
                self._current_index = 0

        n_providers = len(self.interfaces)
        for i in range(n_providers):
            with self._lock:
                if i < self._current_index:
                    continue

            llm = self.interfaces[i]
            name = getattr(llm, "provider_name", None) or getattr(llm, "model_name", "unknown")

            if i > 0:
                prev_name = (
                    getattr(self.interfaces[i - 1], "provider_name", None)
                    or getattr(self.interfaces[i - 1], "model_name", "unknown")
                )
                with self._lock:
                    if self._current_index < i:
                        logger.warning("Falling back from %s to %s", prev_name, name)
                        if self.switch_callback:
                            self.switch_callback(prev_name, name)
                        self._current_index = i
                        self._last_switch_time = time.time()

            # Fail fast (1 attempt) if another fallback provider exists behind this one;
            # only spend multi-attempt backoff sleeps on the final provider in the chain.
            has_next_fallback = i < n_providers - 1
            attempts = 1 if has_next_fallback else retry_count

            with self._provider_semaphores[i]:
                try:
                    return _invoke_llm(llm, prompt, retry_count=attempts, stop=stop)
                except Exception as e:
                    is_fallback = _is_quota_error(e) or _is_transient_error(e)
                    if is_fallback and has_next_fallback:
                        reason = "quota error" if _is_quota_error(e) else "transient error"
                        logger.warning("[%s] %s, rotating immediately: %s", name, reason, str(e)[:100])
                        continue
                    raise

        raise RuntimeError("ModelFallbackChain exhausted all providers.")

    def reset(self) -> None:
        """Reset to the primary provider."""
        with self._lock:
            self._current_index = 0
