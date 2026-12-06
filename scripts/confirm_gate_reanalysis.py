"""What did the round-2 confirmation gate actually block? Offline, zero LLM calls.

  uv run python scripts/confirm_gate_reanalysis.py   -> results/confirm_gate_reanalysis.json

For each confirm-gate fire logged in the round-2 policy-agent test run, look at the customer's last message before
the blocked write and classify it with (a) the round-2 rule, re-implemented here verbatim, and (b) the fixed rule
in bench/agents.py. Run once, after the fix was designed on dev-split messages.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from support_evals.bench.agents import WRITE_TOOLS, is_affirmation  # noqa: E402
from support_evals.bench.metrics import load_sims  # noqa: E402

RUN = "policy_agent_test40_api"
_AFFIRM = re.compile(
    r"\b(yes|yeah|yep|yup|confirm(ed)?|proceed|go ahead|correct|sure|ok(ay)?|please do|do it|that'?s right|"
    r"sounds good|absolutely|affirmative)\b", re.I)
_NEGATE_R2 = re.compile(r"\b(no|not|don'?t|wait|hold on|stop|cancel that|actually|instead|change)\b", re.I)


def r2_is_affirmation(text: str | None) -> bool:
    return bool(text) and bool(_AFFIRM.search(text)) and not _NEGATE_R2.search(text.split(".")[0])


def main() -> None:
    rows, cats = [], Counter()
    for s in load_sims(ROOT / "results" / "tau2" / RUN):
        msgs = s["messages"]
        for g in s.get("se_guard_log", []):
            if "confirmation" not in g["reason"]:
                continue
            prefix = msgs[: g["turn"]]
            last_user = next((m for m in reversed(prefix) if m["role"] == "user"), None)
            text = (last_user or {}).get("content") or ""
            idx = max(i for i, m in enumerate(prefix) if m["role"] == "user") if last_user else -1
            consumed = any(m["role"] == "assistant" and any(t["name"] in WRITE_TOOLS for t in (m.get("tool_calls") or []))
                           for m in prefix[idx + 1:])
            if not _AFFIRM.search(text):
                cat = "no_yes_in_last_customer_message"
            elif not r2_is_affirmation(text):
                cat = "yes_rejected_by_r2_negation_regex"
            elif consumed:
                cat = "yes_already_used_by_an_earlier_write (r2: one yes = one write)"
            else:
                cat = "other"
            cats[cat] += 1
            rows.append({"task_id": s["task_id"], "trial": s["se_trial"], "tool": g["tool"], "attempt": g["attempt"],
                         "category": cat, "fixed_rule_is_yes": is_affirmation(text), "customer": text[:200]})
    out = {"run": RUN, "fires": len(rows), "categories": dict(cats.most_common()),
           "fires_where_fixed_rule_reads_a_yes": sum(r["fixed_rule_is_yes"] for r in rows),
           "sims_with_a_fire": len({(r["task_id"], r["trial"]) for r in rows}), "rows": rows}
    (ROOT / "results" / "confirm_gate_reanalysis.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "rows"}, indent=1))


if __name__ == "__main__":
    main()
