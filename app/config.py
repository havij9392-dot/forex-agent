from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

PAIRS: tuple[str, ...] = (
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "AUD/USD",
    "NZD/USD", "USD/CAD", "EUR/GBP", "EUR/JPY", "GBP/JPY",
)
CURRENCIES: tuple[str, ...] = ("USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD")

# BIS central bank policy rates: ISO area code -> currency.
BIS_AREAS: dict[str, str] = {
    "US": "USD", "XM": "EUR", "GB": "GBP", "JP": "JPY",
    "CH": "CHF", "AU": "AUD", "NZ": "NZD", "CA": "CAD",
}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    raw_dir: Path
    user_agent: str
    http_timeout: float
    llm_provider: str
    llm_model: str
    llm_base_url: str
    llm_api_key: str
    telegram_bot_token: str
    telegram_chat_id: str


def _clean(value: str | None) -> str:
    return (value or "").strip()


def get_settings() -> Settings:
    data_dir = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))

    groq_key = _clean(os.getenv("GROQ_API_KEY"))
    mistral_key = _clean(os.getenv("MISTRAL_API_KEY"))
    cerebras_key = _clean(os.getenv("CEREBRAS_API_KEY"))
    openrouter_key = _clean(os.getenv("OPENROUTER_API_KEY"))

    # Explicit override wins; otherwise pick the first configured provider,
    # and fall back to keyless Pollinations so the system always has an LLM.
    explicit = _clean(os.getenv("LLM_PROVIDER")).lower()
    if explicit:
        provider = explicit
    elif groq_key:
        provider = "groq"
    elif mistral_key:
        provider = "mistral"
    elif cerebras_key:
        provider = "cerebras"
    elif openrouter_key:
        provider = "openrouter"
    else:
        provider = "none"

    if provider == "groq":
        base_url, api_key = "https://api.groq.com/openai/v1", groq_key
        model = _clean(os.getenv("GROQ_MODEL"))
    elif provider == "mistral":
        base_url, api_key = "https://api.mistral.ai/v1", mistral_key
        model = _clean(os.getenv("MISTRAL_MODEL")) or "mistral-small-latest"
    elif provider == "cerebras":
        base_url, api_key = "https://api.cerebras.ai/v1", cerebras_key
        model = _clean(os.getenv("CEREBRAS_MODEL"))
    elif provider == "openrouter":
        base_url, api_key = "https://openrouter.ai/api/v1", openrouter_key
        model = _clean(os.getenv("OPENROUTER_MODEL")) or "z-ai/glm-5.3:free"
    elif provider == "pollinations":
        base_url, api_key = "https://text.pollinations.ai/openai", ""
        model = _clean(os.getenv("POLLINATIONS_MODEL")) or "openai-fast"
    else:
        provider, base_url, api_key, model = "none", "", "", ""

    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "forex.db",
        raw_dir=data_dir / "raw",
        user_agent=os.getenv(
            "USER_AGENT",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        ),
        http_timeout=float(os.getenv("HTTP_TIMEOUT", "25")),
        llm_provider=provider,
        llm_model=model,
        llm_base_url=base_url,
        llm_api_key=api_key,
        telegram_bot_token=_clean(os.getenv("TELEGRAM_BOT_TOKEN")),
        telegram_chat_id=_clean(os.getenv("TELEGRAM_CHAT_ID")),
    )
