from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field


@dataclass(slots=True)
class RequestMetrics:
    """Lightweight in-process request and decision counters."""

    requests_total: int = 0
    decisions: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)

    def record_success(self, decision: str) -> None:
        self.requests_total += 1
        self.decisions[decision] += 1

    def record_error(self, code: str) -> None:
        self.requests_total += 1
        self.errors[code] += 1
