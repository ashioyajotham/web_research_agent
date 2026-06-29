"""
Configuration management for the Gemma 4 Multiverse Agent.
Loads API keys and settings from environment variables.
"""

import os
from typing import Optional
from dotenv import load_dotenv

# Load environment variables from .env file if it exists
load_dotenv()

# Keyring integration fallback
_SERVICE = "webresearch-agent"
_KEYRING_AVAILABLE = False
try:
    import keyring
    _KEYRING_AVAILABLE = True
except ImportError:
    pass


def get_credential(key: str) -> Optional[str]:
    """Retrieve a credential from keyring, falling back to environment variable."""
    if _KEYRING_AVAILABLE:
        try:
            val = keyring.get_password(_SERVICE, key)
            if val:
                return val
        except Exception:
            pass
    return os.getenv(key)


class Config:
    """Configuration class for managing API keys and settings."""

    def __init__(self):
        # API Keys
        self.cerebras_api_key: Optional[str] = get_credential("CEREBRAS_API_KEY")
        self.serper_api_key: Optional[str] = get_credential("SERPER_API_KEY")

        # Agent settings
        self.max_iterations: int = int(os.getenv("MAX_ITERATIONS", "15"))
        self.max_tool_output_length: int = int(os.getenv("MAX_TOOL_OUTPUT_LENGTH", "3000"))
        self.temperature: float = float(os.getenv("TEMPERATURE", "0.1"))
        self.model_name: str = os.getenv("MODEL_NAME", "gemma-4-31b")

        # Timeout settings
        self.web_request_timeout: int = int(os.getenv("WEB_REQUEST_TIMEOUT", "30"))
        self.code_execution_timeout: int = int(os.getenv("CODE_EXECUTION_TIMEOUT", "60"))

    def validate(self) -> None:
        """Validate that required API keys are present."""
        if not self.cerebras_api_key:
            raise ValueError(
                "CEREBRAS_API_KEY environment variable is required. "
                "Please set it in your .env file or environment."
            )
        if not self.serper_api_key:
            raise ValueError(
                "SERPER_API_KEY environment variable is required. "
                "Please set it in your .env file or environment."
            )


# Global config instance
config = Config()
