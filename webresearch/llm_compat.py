"""
OpenAI-compatible LLM interface.

Covers any provider that exposes the OpenAI chat-completions API shape:
  - Groq          (https://api.groq.com/openai/v1)
  - OpenRouter    (https://openrouter.ai/api/v1)
  - DeepSeek      (https://api.deepseek.com/v1)
  - Ollama local  (http://localhost:11434/v1)

Requires the `openai` package:  pip install openai
"""

import logging
import re
import time
from typing import List, Optional

logger = logging.getLogger(__name__)

try:
    from openai import APIStatusError, OpenAI, RateLimitError
    _OPENAI_AVAILABLE = True
except ImportError:
    RateLimitError = None  # type: ignore[assignment,misc]
    APIStatusError = None  # type: ignore[assignment,misc]
    _OPENAI_AVAILABLE = False


def openai_available() -> bool:
    return _OPENAI_AVAILABLE


# Well-known provider presets: (base_url, display_name, recommended_model)
PROVIDERS = {
    "groq": (
        "https://api.groq.com/openai/v1",
        "Groq",
        "llama-3.3-70b-versatile",
    ),
    "openrouter": (
        "https://openrouter.ai/api/v1",
        "OpenRouter",
        "meta-llama/llama-3.3-70b-instruct:free",
    ),
    "deepseek": (
        "https://api.deepseek.com/v1",
        "DeepSeek",
        "deepseek-chat",
    ),
    "ollama": (
        "http://localhost:11434/v1",
        "Ollama (local)",
        "llama3.3",
    ),
}

_RATE_LIMIT_PHRASES = (
    "rate limit",
    "rate-limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "quota",
)


def _is_rate_limit_error(exc: Exception) -> bool:
    """Detect genuine HTTP 429 / quota errors without matching words like 'generate'."""
    if _OPENAI_AVAILABLE and RateLimitError is not None and isinstance(exc, RateLimitError):
        return True
    if getattr(exc, "status_code", None) == 429:
        return True
    low = str(exc).lower()
    if any(phrase in low for phrase in _RATE_LIMIT_PHRASES):
        return True
    return bool(re.search(r"\b429\b", low))


class OpenAICompatibleLLMInterface:
    """
    Thin wrapper around any OpenAI-compatible chat-completions endpoint.
    Exposes the same .generate() interface as LLMInterface so it can be
    used interchangeably inside ModelFallbackChain.
    """

    def __init__(
        self,
        api_key: str,
        model_name: str,
        base_url: str,
        provider_name: str = "",
        temperature: float = 0.1,
    ):
        if not _OPENAI_AVAILABLE:
            raise ImportError(
                "The 'openai' package is required for non-Gemini providers. "
                "Install it with:  pip install openai"
            )
        self.model_name = model_name
        self.provider_name = provider_name or base_url
        self.temperature = temperature
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        logger.info("Initialised %s interface (%s)", self.provider_name, model_name)

    @staticmethod
    def _parse_retry_after(err_str: str) -> Optional[float]:
        """Extract retry-after seconds from a 429 error string if present."""
        m = re.search(r"try again in\s+([\d.]+)s", err_str, re.IGNORECASE)
        if m:
            return float(m.group(1)) + 1.0
        m = re.search(r"retry.{0,10}after\s+([\d.]+)\s*s", err_str, re.IGNORECASE)
        if m:
            return float(m.group(1)) + 1.0
        return None

    def generate(
        self,
        prompt: str,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> str:
        kwargs = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
            "max_tokens": 4096,
        }
        if stop:
            kwargs["stop"] = stop

        for attempt in range(max(1, retry_count)):
            try:
                response = self._client.chat.completions.create(**kwargs)
                return response.choices[0].message.content or ""

            except Exception as e:
                err = str(e).lower()
                is_quota = _is_rate_limit_error(e)
                is_timeout = "timed out" in err or "timeout" in err

                if not is_quota and not is_timeout:
                    raise

                logger.warning(
                    "[%s] attempt %d/%d failed: %s",
                    self.provider_name,
                    attempt + 1,
                    retry_count,
                    str(e)[:120],
                )

                if attempt < retry_count - 1:
                    if is_timeout:
                        delay = 5.0
                    else:
                        hint = self._parse_retry_after(str(e))
                        delay = hint if hint else max(10.0, 2 ** (attempt + 2))
                    logger.warning(
                        "[%s] waiting %.0fs before retry (attempt %d/%d)",
                        self.provider_name,
                        delay,
                        attempt + 1,
                        retry_count,
                    )
                    time.sleep(delay)
                else:
                    label = "timed out" if is_timeout else "rate-limited"
                    raise Exception(
                        f"[{self.provider_name}] {label} after {retry_count} attempts."
                    )
