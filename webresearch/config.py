"""
Configuration management for the web research agent.
Loads API keys and settings lazily so importing the package never triggers
OS Keychain prompts or freezes stale credentials before setup runs.
"""

import os
from typing import Dict, Optional
from dotenv import load_dotenv

from .credentials import get_credential

# Load environment variables from .env file in CWD if present
load_dotenv()

_UNSET = object()


class Config:
    """Configuration class for managing API keys and runtime settings."""

    def __init__(self):
        self._overrides: Dict[str, Optional[str]] = {}

        # Agent settings (env var or package default — never persisted to keyring)
        self.max_iterations: int = int(os.getenv("MAX_ITERATIONS", "20"))
        self.sub_iterations: int = int(os.getenv("SUB_ITERATIONS", "10"))
        self.max_tool_output_length: int = int(
            os.getenv("MAX_TOOL_OUTPUT_LENGTH", "8000")
        )
        self.temperature: float = float(os.getenv("TEMPERATURE", "0.1"))
        self.model_name: str = os.getenv("MODEL_NAME", "gemini-2.5-flash")

        # Opt-in code execution gate (security hardening: disabled unless explicitly opted in)
        self.allow_code_execution: bool = os.getenv(
            "ALLOW_CODE_EXECUTION", "false"
        ).lower() in ("1", "true", "yes")

        # Logging / verbosity
        self.log_level: str = os.getenv("LOG_LEVEL", "WARNING").upper()
        self.quiet_fallback: bool = (
            os.getenv("QUIET_FALLBACK", "false").lower() == "true"
        )

        # Timeout settings
        self.web_request_timeout: int = int(os.getenv("WEB_REQUEST_TIMEOUT", "30"))
        self.code_execution_timeout: int = int(
            os.getenv("CODE_EXECUTION_TIMEOUT", "60")
        )

    def _read_cred(self, env_key: str) -> Optional[str]:
        if env_key in self._overrides:
            return self._overrides[env_key]
        return get_credential(env_key)

    @property
    def gemini_api_key(self) -> Optional[str]:
        return self._read_cred("GEMINI_API_KEY")

    @gemini_api_key.setter
    def gemini_api_key(self, value: Optional[str]) -> None:
        self._overrides["GEMINI_API_KEY"] = value

    @property
    def serper_api_key(self) -> Optional[str]:
        return self._read_cred("SERPER_API_KEY")

    @serper_api_key.setter
    def serper_api_key(self, value: Optional[str]) -> None:
        self._overrides["SERPER_API_KEY"] = value

    @property
    def groq_api_key(self) -> Optional[str]:
        return self._read_cred("GROQ_API_KEY")

    @groq_api_key.setter
    def groq_api_key(self, value: Optional[str]) -> None:
        self._overrides["GROQ_API_KEY"] = value

    @property
    def openrouter_api_key(self) -> Optional[str]:
        return self._read_cred("OPENROUTER_API_KEY")

    @openrouter_api_key.setter
    def openrouter_api_key(self, value: Optional[str]) -> None:
        self._overrides["OPENROUTER_API_KEY"] = value

    @property
    def ollama_base_url(self) -> Optional[str]:
        return self._read_cred("OLLAMA_BASE_URL")

    @ollama_base_url.setter
    def ollama_base_url(self, value: Optional[str]) -> None:
        self._overrides["OLLAMA_BASE_URL"] = value

    def validate(self) -> None:
        """Validate that required API keys are present."""
        if not self.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY is required. Set it in your environment, .env file, or via `webresearch`."
            )
        if not self.serper_api_key:
            raise ValueError(
                "SERPER_API_KEY is required. Set it in your environment, .env file, or via `webresearch`."
            )


# Global lazy config instance (performs zero Keychain I/O at import time)
config = Config()
