#!/usr/bin/env python3
"""Insert or replace the marker wrapped Night Watch block in a Caddyfile.

Usage: update_caddy.py <caddyfile> <snippet>

The other sites in the Caddyfile are left byte for byte unchanged.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

BEGIN = "# BEGIN nightwatch"
END = "# END nightwatch"
PATTERN = re.compile(r"# BEGIN nightwatch.*?# END nightwatch\n?", re.DOTALL)


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: update_caddy.py <caddyfile> <snippet>", file=sys.stderr)
        return 2

    caddyfile = Path(sys.argv[1])
    snippet = Path(sys.argv[2]).read_text(encoding="utf-8").strip() + "\n"

    if BEGIN not in snippet or END not in snippet:
        print("snippet is missing the nightwatch markers", file=sys.stderr)
        return 2

    original = caddyfile.read_text(encoding="utf-8")
    if PATTERN.search(original):
        updated = PATTERN.sub(lambda _: snippet + "\n", original, count=1)
    else:
        updated = original.rstrip() + "\n\n" + snippet

    if updated != original:
        caddyfile.write_text(updated, encoding="utf-8")
        print("caddyfile updated")
    else:
        print("caddyfile already current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
