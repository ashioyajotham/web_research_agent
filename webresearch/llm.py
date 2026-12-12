"""
LLM interface for interacting with Google Gemini models via the `google-genai` SDK.
Supports both single-prompt `.generate()` and structured multi-turn native function
calling via `.generate_turn()`, preserving Gemini thinking parts and signatures.
"""

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    """Provider-neutral representation of an LLM tool invocation."""

    name: str
    args: Dict[str, Any]
    id: Optional[str] = None


@dataclass
class LLMResponse:
    """Provider-neutral response from a single LLM turn (text, reasoning, and/or tool calls)."""

    text: str = ""
    thought: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    raw_content: Any = None


class LLMInterface:
    """Interface for interacting with Google Gemini models (`google-genai` SDK)."""

    supports_native_tools: bool = True

    def __init__(
        self,
        api_key: str,
        model_name: str = "gemini-2.5-flash",
        temperature: float = 0.1,
    ):
        self._api_key = api_key or "missing-api-key"
        self.model_name = model_name
        self.temperature = temperature
        self.provider_name = f"Gemini ({model_name})"
        self._client = genai.Client(api_key=self._api_key)

        self.safety_settings = [
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
                threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
                threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
            ),
            types.SafetySetting(
                category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
                threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH,
            ),
        ]

        logger.info("Initialized Gemini google-genai client with model: %s", model_name)

    @staticmethod
    def _parse_retry_delay(error: Exception) -> Optional[float]:
        """Extract retry_delay seconds from a Gemini 429 error message, if present."""
        err = str(error)
        match = re.search(r"retry_delay\s*\{\s*seconds:\s*(\d+)", err)
        if match:
            return float(match.group(1))
        match = re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+)", err)
        if match:
            return float(match.group(1))
        match = re.search(r"retry in\s+([\d.]+)s", err, re.IGNORECASE)
        if match:
            return float(match.group(1))
        return None

    @staticmethod
    def _is_daily_quota(error: Exception) -> bool:
        return "PerDay" in str(error)

    def _friendly_quota_message(self, error: Exception) -> str:
        err = str(error)
        limit_match = re.search(r"quota_value['\"]?\s*:\s*['\"]?(\d+)", err)
        limit = limit_match.group(1) if limit_match else "unknown"
        if "PerDay" in err:
            return (
                f"Daily request quota exhausted for {self.model_name} "
                f"(free tier limit: {limit} requests/day). "
                "Try again tomorrow, or enable billing at https://ai.dev/rate-limit to increase your quota."
            )
        delay = self._parse_retry_delay(error)
        wait = f"{int(delay)}" if delay is not None else "~60"
        return (
            f"Per-minute rate limit hit for {self.model_name} (free tier: {limit} RPM). "
            f"Waiting {wait}s as requested by API before retry..."
        )

    @staticmethod
    def _build_gemini_tools(
        tool_schemas: Optional[List[Dict[str, Any]]],
    ) -> Optional[List[types.Tool]]:
        if not tool_schemas:
            return None
        declarations = [
            types.FunctionDeclaration(
                name=schema["name"],
                description=schema["description"],
                parameters_json_schema=schema["parameters"],
            )
            for schema in tool_schemas
        ]
        return [types.Tool(function_declarations=declarations)]

    @staticmethod
    def _build_gemini_contents(messages: List[Dict[str, Any]]) -> List[types.Content]:
        """
        Convert provider-neutral conversation turns into `google.genai.types.Content`.
        Reuses native `raw_content` on Gemini-authored turns to preserve thinking
        parts and `thought_signature` metadata, and groups consecutive tool results.
        """
        contents: List[types.Content] = []
        idx = 0
        n = len(messages)

        while idx < n:
            msg = messages[idx]
            role = msg.get("role")

            if role == "user":
                text_part = types.Part.from_text(text=str(msg.get("content", "")))
                if contents and contents[-1].role == "user" and contents[-1].parts is not None:
                    contents[-1].parts.append(text_part)
                else:
                    contents.append(types.Content(role="user", parts=[text_part]))
                idx += 1

            elif role == "assistant":
                raw = msg.get("raw_content")
                if isinstance(raw, types.Content):
                    contents.append(raw)
                else:
                    parts: List[types.Part] = []
                    txt = msg.get("content") or msg.get("thought") or ""
                    if txt:
                        parts.append(types.Part.from_text(text=str(txt)))
                    for tc in msg.get("tool_calls") or []:
                        parts.append(
                            types.Part.from_function_call(
                                name=tc.name,
                                args=dict(tc.args or {}),
                            )
                        )
                    if parts:
                        contents.append(types.Content(role="model", parts=parts))
                idx += 1

            elif role == "tool":
                fn_parts: List[types.Part] = []
                while idx < n and messages[idx].get("role") == "tool":
                    t_msg = messages[idx]
                    fn_parts.append(
                        types.Part.from_function_response(
                            name=str(t_msg.get("name", "tool")),
                            response={"result": str(t_msg.get("content", ""))},
                        )
                    )
                    idx += 1
                contents.append(types.Content(role="user", parts=fn_parts))

            else:
                idx += 1

        return contents

    @staticmethod
    def _parse_gemini_response(response: Any) -> LLMResponse:
        candidates = getattr(response, "candidates", None) or []
        if not candidates or not getattr(candidates[0], "content", None):
            prompt_fb = getattr(response, "prompt_feedback", None)
            if prompt_fb:
                logger.warning("Response blocked: %s", prompt_fb)
            raise ValueError("Empty response from Gemini model")

        raw_content = candidates[0].content
        parts = getattr(raw_content, "parts", None) or []

        thought_chunks: List[str] = []
        text_chunks: List[str] = []
        tool_calls: List[ToolCall] = []

        for idx, part in enumerate(parts):
            is_thought = bool(getattr(part, "thought", False))
            fc = getattr(part, "function_call", None)
            part_text = getattr(part, "text", None)

            if is_thought and part_text:
                thought_chunks.append(part_text.strip())
            elif fc is not None and getattr(fc, "name", None):
                call_id = getattr(fc, "id", None) or f"gemini_call_{idx}"
                raw_args = getattr(fc, "args", None) or {}
                tool_calls.append(
                    ToolCall(
                        name=str(fc.name),
                        args=dict(raw_args),
                        id=str(call_id),
                    )
                )
            elif part_text:
                text_chunks.append(part_text)

        combined_text = "".join(text_chunks).strip()
        combined_thought = "\n".join(t for t in thought_chunks if t).strip()

        # When tool calls are present alongside visible pre-call explanation text,
        # surface that text as the step's thought if no separate thought part was returned.
        if tool_calls and combined_text and not combined_thought:
            combined_thought = combined_text
            combined_text = ""

        if not combined_text and not tool_calls and not combined_thought:
            raise ValueError("Empty response parts from Gemini model")

        return LLMResponse(
            text=combined_text,
            thought=combined_thought,
            tool_calls=tool_calls,
            raw_content=raw_content,
        )

    def generate_turn(
        self,
        messages: List[Dict[str, Any]],
        system_instruction: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> LLMResponse:
        """Execute a structured multi-turn chat / native tool-calling request."""
        contents = self._build_gemini_contents(messages)
        gemini_tools = self._build_gemini_tools(tools)

        cfg_kwargs: Dict[str, Any] = {
            "temperature": self.temperature,
            "top_p": 0.95,
            "top_k": 40,
            "max_output_tokens": 8192,
            "safety_settings": self.safety_settings,
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(disable=True),
        }
        if system_instruction:
            cfg_kwargs["system_instruction"] = system_instruction
        if gemini_tools:
            cfg_kwargs["tools"] = gemini_tools
        if stop:
            cfg_kwargs["stop_sequences"] = stop

        gen_config = types.GenerateContentConfig(**cfg_kwargs)

        for attempt in range(max(1, retry_count)):
            try:
                response = self._client.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=gen_config,
                )
                return self._parse_gemini_response(response)

            except Exception as e:
                if self._is_daily_quota(e):
                    raise Exception(self._friendly_quota_message(e))

                logger.warning("Attempt %d/%d failed: %s", attempt + 1, retry_count, e)
                if attempt < retry_count - 1:
                    delay = self._parse_retry_delay(e)
                    if delay is None:
                        delay = 2 ** (attempt + 1)
                    logger.info(self._friendly_quota_message(e))
                    time.sleep(delay)
                else:
                    raise Exception(
                        f"Failed to generate response after {retry_count} attempts: {str(e)}"
                    )

        raise RuntimeError("Unreachable")

    def generate(
        self,
        prompt: str,
        retry_count: int = 3,
        stop: Optional[List[str]] = None,
    ) -> str:
        """Generate a single-turn text completion (used by synthesis, decomposition, and legacy callers)."""
        turn = self.generate_turn(
            messages=[{"role": "user", "content": prompt}],
            retry_count=retry_count,
            stop=stop,
        )
        return turn.text or turn.thought
