"""
Model fallback chain supporting both single-prompt `.generate()` and structured
multi-turn native tool calling via `.generate_turn()`.
"""

import logging
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Union

from .llm import LLMInterface, LLMResponse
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
    try:
        return llm.generate(prompt, retry_count=retry_count, stop=stop)
    except TypeError:
        try:
            return llm.generate(prompt, stop=stop)  # type: ignore[call-arg]
        except TypeError:
            return llm.generate(prompt)


def _invoke_llm_turn(
    llm: AnyLLM,
    messages: List[Dict[str, Any]],
    system_instruction: Optional[str],
    tools: Optional[List[Dict[str, Any]]],
    retry_count: int,
    stop: Optional[List[str]],
) -> LLMResponse:
    return llm.generate_turn(
        messages=messages,
        system_instruction=system_instruction,
        tools=tools,
        retry_count=retry_count,
        stop=stop,
    )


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
        self._provider_semaphores = [
            threading.Semaphore(4 if idx == 0 else 1)
            for idx in range(len(interfaces))
        ]

    @property
    def supports_native_tools(self) -> bool:
        return all(
            getattr(iface, "supports_native_tools", False) is True
            for iface in self.interfaces
        )

    @property
    def current(self) -> AnyLLM:
        return self.interfaces[self._current_index]

    @property
    def current_name(self) -> str:
        llm = self.current
        return getattr(llm, "provider_name", None) or getattr(llm, "model_name", str(llm))

    def _run_with_fallback(self, fn: Callable[[AnyLLM, int], Any], retry_count: int) -> Any:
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

            has_next_fallback = i < n_providers - 1
            attempts = 1 if has_next_fallback else retry_count

            with self._provider_semaphores[i]:
                try:
                    return fn(llm, attempts)
                except Exception as e:
                    is_fallback = _is_quota_error(e) or _is_transient_error(e)
                    if is_fallback and has_next_fallback:
                        reason = "quota error" if _is_quota_error(e) else "transient error"
                        logger.warning(
                            "[%s] %s, rotating immediately: %s", name, reason, str(e)[:100]
                        )
                        continue
                    raise

        raise RuntimeError("ModelFallbackChain exhausted all providers.")

    def generate(
        self,
        prompt: str,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> str:
        return self._run_with_fallback(
            lambda llm, attempts: _invoke_llm(llm, prompt, attempts, stop),
            retry_count=retry_count,
        )

    def generate_turn(
        self,
        messages: List[Dict[str, Any]],
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> LLMResponse:
        return self._run_with_fallback(
            lambda llm, attempts: _invoke_llm_turn(
                llm, messages, system_instruction, tools, attempts, stop
            ),
            retry_count=retry_count,
        )

    def reset(self) -> None:
        with self._lock:
            self._current_index = 0
