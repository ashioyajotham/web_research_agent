"""
OpenAI-compatible LLM interface with native function calling support.

Covers any provider that exposes the OpenAI chat-completions API shape:
  - Groq          (https://api.groq.com/openai/v1)
  - OpenRouter    (https://openrouter.ai/api/v1)
  - DeepSeek      (https://api.deepseek.com/v1)
  - Ollama local  (http://localhost:11434/v1)

Requires the `openai` package:  pip install "web-research-agent[providers]"
"""

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

from .llm import LLMResponse, ToolCall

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
    Wrapper around any OpenAI-compatible chat-completions endpoint supporting
    both `.generate()` and structured native function calling via `.generate_turn()`.
    """

    supports_native_tools: bool = True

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
                'Install it with:  pip install "web-research-agent[providers]"'
            )
        self.model_name = model_name
        self.provider_name = provider_name or base_url
        self.temperature = temperature
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        logger.info("Initialised %s interface (%s)", self.provider_name, model_name)

    @staticmethod
    def _parse_retry_after(err_str: str) -> Optional[float]:
        m = re.search(r"try again in\s+([\d.]+)s", err_str, re.IGNORECASE)
        if m:
            return float(m.group(1)) + 1.0
        m = re.search(r"retry.{0,10}after\s+([\d.]+)\s*s", err_str, re.IGNORECASE)
        if m:
            return float(m.group(1)) + 1.0
        return None

    @staticmethod
    def _build_openai_tools(
        tool_schemas: Optional[List[Dict[str, Any]]],
    ) -> Optional[List[Dict[str, Any]]]:
        if not tool_schemas:
            return None
        return [
            {
                "type": "function",
                "function": {
                    "name": s["name"],
                    "description": s["description"],
                    "parameters": s["parameters"],
                },
            }
            for s in tool_schemas
        ]

    @staticmethod
    def _build_openai_messages(
        messages: List[Dict[str, Any]],
        system_instruction: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        oai_msgs: List[Dict[str, Any]] = []
        if system_instruction:
            oai_msgs.append({"role": "system", "content": system_instruction})

        for msg in messages:
            role = msg.get("role")
            if role == "user":
                oai_msgs.append({"role": "user", "content": str(msg.get("content", ""))})
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                content = msg.get("content") or msg.get("thought") or ""
                if tcs:
                    oai_msgs.append(
                        {
                            "role": "assistant",
                            "content": str(content) if content else None,
                            "tool_calls": [
                                {
                                    "id": tc.id or f"call_{i}",
                                    "type": "function",
                                    "function": {
                                        "name": tc.name,
                                        "arguments": json.dumps(tc.args or {}),
                                    },
                                }
                                for i, tc in enumerate(tcs)
                            ],
                        }
                    )
                else:
                    oai_msgs.append({"role": "assistant", "content": str(content)})
            elif role == "tool":
                oai_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(msg.get("tool_call_id") or "call_0"),
                        "content": str(msg.get("content", "")),
                    }
                )
        return oai_msgs

    @staticmethod
    def _parse_openai_response(response: Any) -> LLMResponse:
        choice_msg = response.choices[0].message
        text = (getattr(choice_msg, "content", None) or "").strip()
        thought = (
            getattr(choice_msg, "reasoning_content", None)
            or getattr(choice_msg, "reasoning", None)
            or ""
        ).strip()

        tool_calls: List[ToolCall] = []
        raw_tcs = getattr(choice_msg, "tool_calls", None) or []
        for idx, rtc in enumerate(raw_tcs):
            fn = getattr(rtc, "function", None)
            if not fn or not getattr(fn, "name", None):
                continue
            raw_args = getattr(fn, "arguments", None) or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
            except Exception:
                parsed_args = {}
            tool_calls.append(
                ToolCall(
                    name=str(fn.name),
                    args=parsed_args,
                    id=str(getattr(rtc, "id", None) or f"call_{idx}"),
                )
            )

        if tool_calls and text and not thought:
            thought = text
            text = ""

        return LLMResponse(text=text, thought=thought, tool_calls=tool_calls)

    def generate_turn(
        self,
        messages: List[Dict[str, Any]],
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> LLMResponse:
        oai_messages = self._build_openai_messages(messages, system_instruction)
        oai_tools = self._build_openai_tools(tools)

        kwargs: Dict[str, Any] = {
            "model": self.model_name,
            "messages": oai_messages,
            "temperature": self.temperature,
            "max_tokens": 4096,
        }
        if oai_tools:
            kwargs["tools"] = oai_tools
            kwargs["tool_choice"] = "auto"
        if stop:
            kwargs["stop"] = stop

        for attempt in range(max(1, retry_count)):
            try:
                response = self._client.chat.completions.create(**kwargs)
                return self._parse_openai_response(response)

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

        raise RuntimeError("Unreachable")

    def generate(
        self,
        prompt: str,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> str:
        turn = self.generate_turn(
            messages=[{"role": "user", "content": prompt}],
            retry_count=retry_count,
            stop=stop,
        )
        return turn.text or turn.thought
