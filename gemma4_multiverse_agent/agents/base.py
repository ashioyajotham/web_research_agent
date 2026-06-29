"""
BaseAgent implementation wrapping AsyncOpenAI for Cerebras.
Tracks metrics like latency and tokens/sec.
"""

import time
import logging
from dataclasses import dataclass
from typing import List, Dict, Optional, Any
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


@dataclass
class CerebrasResponse:
    text: str
    prompt_tokens: int
    completion_tokens: int
    tokens_per_sec: float


class BaseAgent:
    MODEL = "gemma-4-31b"
    BASE_URL = "https://api.cerebras.ai/v1"

    def __init__(self, api_key: str, model_name: Optional[str] = None):
        self.client = AsyncOpenAI(
            base_url=self.BASE_URL,
            api_key=api_key
        )
        if model_name:
            self.MODEL = model_name

    async def complete(
        self,
        messages: List[Dict[str, Any]],
        schema: Optional[Dict[str, Any]] = None,
        temperature: float = 0.1,
    ) -> CerebrasResponse:
        """
        Request completion from Cerebras API.
        Enforces JSON schema output format if schema is provided.
        """
        kwargs = {
            "model": self.MODEL,
            "messages": messages,
            "max_tokens": 4096,
            "temperature": temperature,
        }

        if schema:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "output",
                    "strict": True,
                    "schema": schema
                }
            }

        t_start = time.time()
        response = await self.client.chat.completions.create(**kwargs)
        t_elapsed = time.time() - t_start

        # Extract tokens and speed
        usage = response.usage
        prompt_tokens = usage.prompt_tokens if usage else 0
        completion_tokens = usage.completion_tokens if usage else 0

        # Attempt to read tokens/sec from Cerebras custom time_info response headers/metadata
        tps = 0.0
        time_info = getattr(response, "time_info", None)
        if time_info:
            if hasattr(time_info, "tokens_per_second"):
                tps = float(time_info.tokens_per_second)
            elif isinstance(time_info, dict) and "tokens_per_second" in time_info:
                tps = float(time_info["tokens_per_second"])
            elif hasattr(time_info, "total_time"):
                total_time = float(time_info.total_time)
                if total_time > 0 and completion_tokens > 0:
                    tps = completion_tokens / total_time
        
        # Fallback tokens/sec calculation if Cerebras headers are missing
        if tps <= 0.0 and completion_tokens > 0 and t_elapsed > 0:
            tps = completion_tokens / t_elapsed

        text = response.choices[0].message.content or ""

        return CerebrasResponse(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tokens_per_sec=tps
        )
