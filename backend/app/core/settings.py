from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings read once from the environment."""

    service_name: str
    version: str
    environment: str
    log_level: str

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            service_name=os.getenv("NIGHTWATCH_SERVICE_NAME", "night-watch"),
            version=os.getenv("NIGHTWATCH_VERSION", "0.1.0"),
            environment=os.getenv("NIGHTWATCH_ENVIRONMENT", "development"),
            log_level=os.getenv("NIGHTWATCH_LOG_LEVEL", "INFO"),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
