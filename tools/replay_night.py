#!/usr/bin/env python3
"""Replay a Night Watch practice/recording JSON against a live URL or in-process app."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx2


def compare_values(expected: Any, actual: Any, path: str = "$") -> list[str]:
    """Compare expected and actual JSON values field by field, ignoring explanation wording."""

    mismatches: list[str] = []

    if path == "$.explanation":
        if not isinstance(actual, str) or not actual.strip():
            mismatches.append(f"{path}: expected non-empty string, got {actual!r}")
        return mismatches

    if type(expected) is not type(actual):
        mismatches.append(
            f"{path}: type mismatch expected {type(expected).__name__} ({expected!r}), "
            f"got {type(actual).__name__} ({actual!r})"
        )
        return mismatches

    if isinstance(expected, dict):
        exp_keys = set(expected.keys())
        act_keys = set(actual.keys())
        for missing in sorted(exp_keys - act_keys):
            mismatches.append(f"{path}.{missing}: missing key (expected {expected[missing]!r})")
        for extra in sorted(act_keys - exp_keys):
            mismatches.append(f"{path}.{extra}: unexpected extra key ({actual[extra]!r})")
        for key in sorted(exp_keys & act_keys):
            mismatches.extend(compare_values(expected[key], actual[key], f"{path}.{key}"))
        return mismatches

    if isinstance(expected, list):
        if len(expected) != len(actual):
            mismatches.append(
                f"{path}: list length mismatch expected {len(expected)} ({expected!r}), "
                f"got {len(actual)} ({actual!r})"
            )
            return mismatches
        for idx, (e_item, a_item) in enumerate(zip(expected, actual, strict=True)):
            mismatches.extend(compare_values(e_item, a_item, f"{path}[{idx}]"))
        return mismatches

    if expected != actual:
        mismatches.append(f"{path}: expected {expected!r}, got {actual!r}")
    return mismatches


async def replay_night(
    night_path: Path,
    base_url: str | None,
    stagger_ms: int,
) -> int:
    with night_path.open() as f:
        night = json.load(f)

    deliveries: list[dict[str, Any]] = night["deliveries"]

    if base_url:
        client_cm = httpx2.AsyncClient(base_url=base_url.rstrip("/"), timeout=10.0)
    else:
        backend_dir = Path(__file__).resolve().parents[1] / "backend"
        if str(backend_dir) not in sys.path:
            sys.path.insert(0, str(backend_dir))
        from app.main import create_app

        client_cm = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=create_app()),
            base_url="http://in-process",
            timeout=10.0,
        )

    async with client_cm as client:
        idx = 0
        while idx < len(deliveries):
            d = deliveries[idx]
            if d.get("wave") == "ooo":
                block_id = d.get("block")
                wave_items: list[dict[str, Any]] = []
                while (
                    idx < len(deliveries)
                    and deliveries[idx].get("wave") == "ooo"
                    and deliveries[idx].get("block") == block_id
                ):
                    wave_items.append(deliveries[idx])
                    idx += 1

                async def _send_staggered(
                    item: dict[str, Any], offset: int
                ) -> tuple[dict[str, Any], httpx2.Response]:
                    if offset > 0 and stagger_ms > 0:
                        await asyncio.sleep((offset * stagger_ms) / 1000.0)
                    resp = await client.post("/decide", json=item["event"])
                    return item, resp

                results = await asyncio.gather(
                    *(_send_staggered(item, pos) for pos, item in enumerate(wave_items))
                )
                for item, resp in results:
                    _assert_delivery(item, resp)
            else:
                resp = await client.post("/decide", json=d["event"])
                _assert_delivery(d, resp)
                idx += 1

    print(f"PASS: {night['night']} ({len(deliveries)} deliveries matched)")
    return 0


def _assert_delivery(delivery: dict[str, Any], resp: httpx2.Response) -> None:
    seq = delivery["event"].get("seq")
    exp_status = delivery["status"]
    if resp.status_code != exp_status:
        raise AssertionError(
            f"seq={seq} status mismatch: expected {exp_status}, got {resp.status_code} "
            f"body={resp.text}"
        )
    actual_body = resp.json()
    mismatches = compare_values(delivery["body"], actual_body)
    if mismatches:
        raise AssertionError(f"seq={seq} body mismatch:\n  " + "\n  ".join(mismatches))


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a Night Watch night JSON file.")
    parser.add_argument(
        "--file",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "problem_set" / "Night_Watch_Night_0.json",
    )
    parser.add_argument("--base-url", type=str, default=None)
    parser.add_argument("--stagger-ms", type=int, default=40)
    args = parser.parse_args()
    return asyncio.run(replay_night(args.file, args.base_url, args.stagger_ms))


if __name__ == "__main__":
    raise SystemExit(main())
