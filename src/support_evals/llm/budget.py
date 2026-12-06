"""Hard spend guard for the Anthropic API backend, shared by every project on this machine.

The ledger is one JSON line per API call at ~/.agent-budget/anthropic_ledger.jsonl (flock-protected). Before
every call a worst-case cost is *reserved* under an exclusive lock (check and append are one critical section, so
parallel workers cannot all pass the check at $3.49 and overshoot); a call that would cross the cap is refused
(BudgetExceeded) and callers fall back to the subscription CLI. After the call the actual cost is recorded and the
reservation released (a negative row), so the ledger sum stays exact. A crash between the two leaves the
reservation in place, which errs on the side of spending less. The API key itself is never written anywhere.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any

from support_evals.llm.base import LLMError

LEDGER = Path(os.environ.get("SE_BUDGET_LEDGER", str(Path.home() / ".agent-budget" / "anthropic_ledger.jsonl")))
CAP_USD = float(os.environ.get("SE_BUDGET_CAP_USD", "3.50"))  # round 3 needed no API test run (dev gate NO-GO)
PROJECT = "support-agent-evals"

# Claude Haiku 5.5 list prices, USD per million tokens (Anthropic pricing table, prompts <= 100K tokens):
# input $0.10, output $0.50; prompt-cache write (5 min TTL) = 1.25x input; cache read = 0.1x input.
PRICES = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
}


class BudgetExceeded(LLMError):
    """Shared API budget is exhausted; use the claude-cli backend."""


def cost_usd(model: str, usage: dict[str, Any]) -> float:
    p = PRICES[model]
    return (usage.get("input_tokens", 0) * p["input"] + usage.get("output_tokens", 0) * p["output"]
            + usage.get("cache_creation_input_tokens", 0) * p["cache_write"]
            + usage.get("cache_read_input_tokens", 0) * p["cache_read"]) / 1e6


def total_usd(path: Path | None = None) -> float:
    path = path or LEDGER
    if not path.exists():
        return 0.0
    with open(path) as fh:
        fcntl.flock(fh, fcntl.LOCK_SH)
        tot = _sum(fh)
        fcntl.flock(fh, fcntl.LOCK_UN)
    return tot


def _sum(fh: Any) -> float:
    tot = 0.0
    for line in fh:
        if line.strip():
            try:
                tot += float(json.loads(line).get("usd", 0.0))
            except (json.JSONDecodeError, ValueError):
                continue
    return tot


def is_call(row: dict[str, Any]) -> bool:
    """Reservation and release rows are bookkeeping, not API calls."""
    return row.get("kind", "call") == "call"


def project_usd(path: Path | None = None) -> tuple[float, int]:
    path = path or LEDGER
    if not path.exists():
        return 0.0, 0
    usd, n = 0.0, 0
    for line in path.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            if r.get("project") == PROJECT:
                usd += float(r.get("usd", 0.0))
                n += is_call(r)
    return usd, n


def reserve(est_usd: float, path: Path | None = None, cap: float | None = None) -> str:
    """Atomically check the cap and reserve `est_usd`; returns the reservation id for `record(..., reservation=)`."""
    path = path or LEDGER
    cap = cap if cap is not None else CAP_USD
    path.parent.mkdir(parents=True, exist_ok=True)
    rid = f"r{os.getpid()}_{time.time_ns()}"
    with open(path, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            t = _sum(fh)
            if t + est_usd > cap:
                raise BudgetExceeded(f"shared Anthropic budget reached: ${t:.4f} + ${est_usd:.4f} > ${cap:.2f}")
            fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "project": PROJECT, "kind": "reserve",
                                 "id": rid, "usd": round(est_usd, 8)}) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return rid


def max_cost_usd(model: str, prompt_chars: int, max_tokens: int) -> float:
    """Upper bound for one call: every prompt token billed as a cache write (~3 chars per token, generous)."""
    p = PRICES[model]
    return (prompt_chars / 3 * p["cache_write"] + max_tokens * p["output"]) / 1e6


def check(path: Path | None = None, cap: float | None = None) -> float:
    t = total_usd(path)
    if t >= (cap if cap is not None else CAP_USD):
        raise BudgetExceeded(f"shared Anthropic budget reached: ${t:.4f} >= ${cap or CAP_USD:.2f}")
    return t


def record(model: str, usage: dict[str, Any], path: Path | None = None, reservation: tuple[str, float] | None = None
           ) -> float:
    path = path or LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    usd = cost_usd(model, usage)
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "project": PROJECT, "model": model,
           "input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
           "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
           "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0), "usd": round(usd, 8)}
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps(rec) + "\n")
        if reservation is not None:
            fh.write(json.dumps({"ts": rec["ts"], "project": PROJECT, "kind": "release", "id": reservation[0],
                                 "usd": -round(reservation[1], 8)}) + "\n")
        fcntl.flock(fh, fcntl.LOCK_UN)
    return usd


def release(reservation: tuple[str, float], path: Path | None = None) -> None:
    """Give back a reservation for a call that never reached the API (network error, refused request)."""
    path = path or LEDGER
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "project": PROJECT, "kind": "release",
                             "id": reservation[0], "usd": -round(reservation[1], 8)}) + "\n")
        fcntl.flock(fh, fcntl.LOCK_UN)


def key_from_keychain() -> str | None:
    """Read the API key at runtime from the macOS keychain (never persisted by this code)."""
    import subprocess

    try:
        out = subprocess.run(["security", "find-generic-password", "-s", "anthropic-api-key", "-w"],
                             capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    k = out.stdout.strip()
    return k or None
