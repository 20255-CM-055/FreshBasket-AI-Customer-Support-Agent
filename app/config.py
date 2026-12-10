"""Application configuration loaded from environment variables."""

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"

# Load variables from a local .env file if present (no-op in cloud environments).
load_dotenv(ENV_PATH)
_DOTENV_VALUES = dotenv_values(ENV_PATH) if ENV_PATH.exists() else {}


def _get_env(key: str, default: str = "") -> str:
    """Return non-empty process env value, falling back to .env and default."""
    env_val = os.getenv(key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    dotenv_val = _DOTENV_VALUES.get(key)
    if dotenv_val is not None and dotenv_val.strip():
        return dotenv_val.strip()
    return default


def _get_positive_float(key: str, default: float) -> float:
    raw = _get_env(key, str(default))
    try:
        parsed = float(raw)
        return parsed if parsed > 0 else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """Centralized settings and policy constants for the FreshBasket API."""

    llm_base_url: str = _get_env("LLM_BASE_URL")
    llm_model: str = _get_env("LLM_MODEL")
    llm_api_key: str = _get_env("LLM_API_KEY")
    llm_timeout_seconds: float = _get_positive_float("LLM_TIMEOUT_SECONDS", 45.0)

    database_path: Path = Path(
        _get_env("DATABASE_PATH", str(BASE_DIR / "freshbasket.db"))
    )
    orders_file_path: Path = BASE_DIR / "orders.json"

    # Guardrails and business-rule thresholds
    max_tool_calls: int = 5  # Total tool executions allowed per customer message
    max_message_length: int = 1000
    refund_auto_approve_limit: int = 500


settings = Settings()
