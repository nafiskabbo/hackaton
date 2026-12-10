from __future__ import annotations

import logging
import sys


def configure_logging(level: str = "INFO") -> None:
    """Configure process logging once.

    An invalid level falls back to INFO instead of failing startup.
    """

    resolved = str(level).upper()
    if resolved not in logging.getLevelNamesMapping():
        resolved = "INFO"

    root = logging.getLogger()
    if root.handlers:
        root.setLevel(resolved)
        return

    logging.basicConfig(
        level=resolved,
        stream=sys.stdout,
        format="%(asctime)s level=%(levelname)s logger=%(name)s %(message)s",
    )
