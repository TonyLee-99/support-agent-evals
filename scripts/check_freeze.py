"""Refuse a preregistered run if the frozen agent / interface / metric files changed (results/agent_freeze_r4.json)."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(name: str = "agent_freeze_r4.json") -> int:
    freeze = json.loads((ROOT / "results" / name).read_text())
    bad = [f for f, h in freeze["sha256"].items() if hashlib.sha256((ROOT / f).read_bytes()).hexdigest() != h]
    print("FREEZE OK" if not bad else f"FREEZE BROKEN: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
