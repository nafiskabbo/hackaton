from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _parse_models(models_raw: str, single_raw: str) -> tuple[str, ...]:
    if models_raw.strip():
        items = tuple(dict.fromkeys(m.strip() for m in models_raw.split(",") if m.strip()))
        if items:
            return items
    single = single_raw.strip()
    return (single,) if single else ()


def _parse_api_keys(keys_raw: str, single_raw: str) -> tuple[str, ...]:
    if keys_raw.strip():
        items = tuple(dict.fromkeys(k.strip() for k in keys_raw.split(",") if k.strip()))
        if items:
            return items
    single = single_raw.strip()
    return (single,) if single else ()


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings read once from the environment."""

    service_name: str
    version: str
    environment: str
    log_level: str
    llm_base_url: str
    llm_api_key: str
    llm_models: tuple[str, ...]
    llm_timeout_seconds: float
    llm_api_keys: tuple[str, ...] = ()
    openrouter_base_url: str = ""
    openrouter_api_keys: tuple[str, ...] = ()
    openrouter_models: tuple[str, ...] = ()

    @property
    def llm_model(self) -> str:
        return self.llm_models[0] if self.llm_models else ""

    @property
    def resolved_llm_api_keys(self) -> tuple[str, ...]:
        if self.llm_api_keys:
            return self.llm_api_keys
        return (self.llm_api_key,) if self.llm_api_key else ()

    @classmethod
    def from_env(cls) -> Settings:
        raw_timeout = os.getenv("NIGHTWATCH_LLM_TIMEOUT_SECONDS", "5.0")
        try:
            timeout_s = max(0.1, min(6.0, float(raw_timeout)))
        except ValueError:
            timeout_s = 5.0

        models = _parse_models(
            os.getenv("NIGHTWATCH_LLM_MODELS", ""),
            os.getenv("NIGHTWATCH_LLM_MODEL", ""),
        )
        api_keys = _parse_api_keys(
            os.getenv("NIGHTWATCH_LLM_API_KEYS", ""),
            os.getenv("NIGHTWATCH_LLM_API_KEY", ""),
        )
        or_keys = _parse_api_keys(
            os.getenv("NIGHTWATCH_OPENROUTER_API_KEYS", ""),
            os.getenv("NIGHTWATCH_OPENROUTER_API_KEY", ""),
        )
        or_models = _parse_models(
            os.getenv("NIGHTWATCH_OPENROUTER_MODELS", ""),
            os.getenv("NIGHTWATCH_OPENROUTER_MODEL", ""),
        )
        or_base_url = os.getenv("NIGHTWATCH_OPENROUTER_BASE_URL", "").rstrip("/")
        if not or_base_url and or_keys:
            or_base_url = "https://openrouter.ai/api/v1"

        return cls(
            service_name=os.getenv("NIGHTWATCH_SERVICE_NAME", "night-watch"),
            version=os.getenv("NIGHTWATCH_VERSION", "0.1.0"),
            environment=os.getenv("NIGHTWATCH_ENVIRONMENT", "development"),
            log_level=os.getenv("NIGHTWATCH_LOG_LEVEL", "INFO"),
            llm_base_url=os.getenv("NIGHTWATCH_LLM_BASE_URL", "").rstrip("/"),
            llm_api_key=api_keys[0] if api_keys else "",
            llm_models=models,
            llm_timeout_seconds=timeout_s,
            llm_api_keys=api_keys,
            openrouter_base_url=or_base_url,
            openrouter_api_keys=or_keys,
            openrouter_models=or_models,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
