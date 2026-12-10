from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def _parse_models(models_raw: str, single_raw: str) -> tuple[str, ...]:
    if models_raw.strip():
        items = tuple(m.strip() for m in models_raw.split(",") if m.strip())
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

    @property
    def llm_model(self) -> str:
        return self.llm_models[0] if self.llm_models else ""

    @classmethod
    def from_env(cls) -> Settings:
        raw_timeout = os.getenv("NIGHTWATCH_LLM_TIMEOUT_SECONDS", "3.0")
        try:
            timeout_s = max(0.1, min(6.0, float(raw_timeout)))
        except ValueError:
            timeout_s = 3.0

        models = _parse_models(
            os.getenv("NIGHTWATCH_LLM_MODELS", ""),
            os.getenv("NIGHTWATCH_LLM_MODEL", ""),
        )

        return cls(
            service_name=os.getenv("NIGHTWATCH_SERVICE_NAME", "night-watch"),
            version=os.getenv("NIGHTWATCH_VERSION", "0.1.0"),
            environment=os.getenv("NIGHTWATCH_ENVIRONMENT", "development"),
            log_level=os.getenv("NIGHTWATCH_LOG_LEVEL", "INFO"),
            llm_base_url=os.getenv("NIGHTWATCH_LLM_BASE_URL", "").rstrip("/"),
            llm_api_key=os.getenv("NIGHTWATCH_LLM_API_KEY", ""),
            llm_models=models,
            llm_timeout_seconds=timeout_s,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
