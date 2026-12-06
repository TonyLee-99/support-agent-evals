"""Replay the round-4 write guard over recorded simulations, offline (zero LLM calls).

  uv run python scripts/guard_replay.py llm_agent_devplus_k2 [more runs] -> results/round4/guard_replay_<run>.json

For every write tool call the agent actually made, rebuild the conversation the agent had seen at that point and
ask the guard whether it would have let the call through. Each write is also compared with tau2's gold actions
(name + arguments) for the task, so a block can be classified:
- block of a gold write: the guard would have delayed a correct action (the agent then has to ask again; cost,
  not necessarily a failure);
- block of a non-gold write: the guard would have stopped a wrong action.
This bounds what the guard can change; it does not say what the agent would have done next (that needs a live run).
Gold actions are read here, by the experimenter, never by the agent.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tau2.data_model.message import AssistantMessage, ToolMessage, UserMessage  # noqa: E402
from tau2.domains.retail.environment import get_environment  # noqa: E402

from support_evals.bench.agents import WRITE_TOOLS, PolicyAgent  # noqa: E402
from support_evals.bench.metrics import SUCCESS, load_sims, reward  # noqa: E402

TASKS = ROOT / "third_party" / "tau2-bench" / "data" / "tau2" / "domains" / "retail" / "tasks.json"


def to_msg(m: dict):
    keep = {k: m.get(k) for k in ("role", "content", "tool_calls", "id", "error", "requestor") if k in m}
    if m["role"] == "assistant":
        return AssistantMessage.model_validate({**keep, "role": "assistant"})
    if m["role"] == "user":
        return UserMessage.model_validate({**keep, "role": "user"})
    if m["role"] == "tool":
        return ToolMessage.model_validate(keep)
    return None


def canon(name: str, args: dict) -> str:
    return json.dumps([name, args], sort_keys=True)


def replay(run: str, flags: frozenset[str]) -> dict:
    env = get_environment()
    agent = PolicyAgent(tools=env.get_tools(), domain_policy=env.get_policy(), llm="x", llm_args={}, flags=flags)
    gold = {t["id"]: {canon(a["name"], a["arguments"]) for a in t["evaluation_criteria"]["actions"]
                      if a["name"] in WRITE_TOOLS} for t in json.loads(TASKS.read_text())}
    rows, reasons = [], Counter()
    for s in load_sims(ROOT / "results" / "tau2" / run):
        hist: list = []
        writes = blocked_gold = blocked_wrong = 0
        first = None
        for m in s["messages"]:
            if m["role"] == "assistant" and m.get("tool_calls"):
                msg = to_msg(m)
                for tc in msg.tool_calls:
                    if tc.name not in WRITE_TOOLS:
                        continue
                    writes += 1
                    one = AssistantMessage(role="assistant", content=None, tool_calls=[tc])
                    r = agent.check(one, hist, None)
                    if r:
                        is_gold = canon(tc.name, tc.arguments) in gold[s["task_id"]]
                        blocked_gold += is_gold
                        blocked_wrong += not is_gold
                        key = r.split(":")[0].split(";")[0][:70]
                        reasons[key] += 1
                        first = first or {"tool": tc.name, "gold": is_gold, "reason": r[:160]}
            mm = to_msg(m)
            if mm is not None:
                hist.append(mm)
        wrong_writes = sum(1 for m in s["messages"] if m["role"] == "assistant"
                           for tc in (m.get("tool_calls") or []) if tc["name"] in WRITE_TOOLS
                           and canon(tc["name"], tc["arguments"]) not in gold[s["task_id"]])
        rows.append({"task_id": s["task_id"], "trial": s["se_trial"], "passed": reward(s) >= SUCCESS,
                     "writes": writes, "wrong_writes": wrong_writes, "blocked_gold": blocked_gold,
                     "blocked_wrong": blocked_wrong, "first_block": first})
    passed = [r for r in rows if r["passed"]]
    failed = [r for r in rows if not r["passed"]]
    return {
        "run": run, "flags": sorted(flags), "n_sims": len(rows), "n_passed": len(passed), "n_failed": len(failed),
        "writes": sum(r["writes"] for r in rows),
        "passed_sims_with_any_block": sum(1 for r in passed if r["blocked_gold"] or r["blocked_wrong"]),
        "failed_sims_with_wrong_write": sum(1 for r in failed if r["wrong_writes"]),
        "failed_sims_with_wrong_write_blocked": sum(1 for r in failed if r["blocked_wrong"]),
        "blocked_gold_writes": sum(r["blocked_gold"] for r in rows),
        "blocked_wrong_writes": sum(r["blocked_wrong"] for r in rows),
        "wrong_writes": sum(r["wrong_writes"] for r in rows),
        "block_reasons": dict(reasons.most_common()),
        "sims": rows,
    }


def main(argv: list[str]) -> None:
    out_dir = ROOT / "results" / "round4"
    out_dir.mkdir(parents=True, exist_ok=True)
    for run in argv:
        res = replay(run, frozenset({"write_guard"}))
        (out_dir / f"guard_replay_{run}.json").write_text(json.dumps(res, indent=1))
        print(json.dumps({k: v for k, v in res.items() if k != "sims"}, indent=1))


if __name__ == "__main__":
    main(sys.argv[1:])
