"""Fail unless tau2-bench is at the pinned commit, MIT-licensed, and its code and retail data are unmodified.

Two checks: (1) git itself: no tracked file under src/ or data/tau2/domains/retail differs from the pinned commit
(this compares with upstream's own objects, not with a list recorded here); (2) sha256 of the files the
benchmark result depends on most (tools, tasks, policy, evaluator, NL grader, orchestrator, registry), so a reader
without the git checkout can still compare. What is replaced at runtime, not in files: the NL grader's model and
the LLM transport (docs/EVAL.md).
"""

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAU2 = ROOT / "third_party" / "tau2-bench"
PINNED = "c06b07dd7c4d4ec61ba6ff9bcdf0b15dd7ef36d4"


def main() -> int:
    if not TAU2.exists():
        print("third_party/tau2-bench missing; run make init")
        return 1
    head = subprocess.run(["git", "-C", str(TAU2), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    ok = head == PINNED
    print(f"commit {head} pinned={ok}")
    lic = (TAU2 / "LICENSE").read_text().splitlines()[0].strip()
    ok &= lic == "MIT License"
    print(f"license: {lic}")
    clean = subprocess.run(["git", "-C", str(TAU2), "diff", "--quiet", "HEAD", "--", "src",
                            "data/tau2/domains/retail"]).returncode == 0
    ok &= clean
    print(f"git: src/ and retail data identical to {PINNED[:12]}: {clean}")
    for line in (ROOT / "scripts" / "tau2_pristine.sha256").read_text().splitlines():
        rel, digest = line.split()
        actual = hashlib.sha256((TAU2 / rel).read_bytes()).hexdigest()
        same = actual == digest
        ok &= same
        print(f"{'OK ' if same else 'MODIFIED'} {rel}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
