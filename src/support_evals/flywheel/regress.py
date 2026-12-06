"""Steps 4-5: failures -> regression cases -> gate.

A case = (conversation prefix up to the first bad step, a checkable property of the agent's next step).
Running a case is ONE agent step, so a suite of dozens costs a few cents and replays offline.

  generate:  uv run python -m support_evals.flywheel.regress generate     (from results/flywheel/labels.jsonl)
  run:       uv run python -m support_evals.flywheel.regress run --version v2
  gate:      uv run python -m support_evals.flywheel.regress gate --version v2   (exit 1 = gate fails)

Cases start with approved=false; a person reviews the property and flips it (cases.jsonl is the reviewed file).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from typing import Any

from support_evals.llm.cache import ROOT

DIR = ROOT / "results" / "regression"
CASES = DIR / "cases.jsonl"
GATE = {"min_pass_rate": 0.8, "max_new_failures": 0}


def generate() -> int:
    labels = [json.loads(line) for line in (ROOT / "results/flywheel/labels.jsonl").read_text().splitlines()]
    existing = {c["source"]: c for c in load_cases()} if CASES.exists() else {}
    out = []
    for lab in labels:
        lb = lab["label"]
        if lb.get("category") in ("user_sim_error", "harness_error") or "first_bad_index" not in lb:
            continue  # benchmark noise is tracked, not turned into agent regressions
        i = int(lb["first_bad_index"])
        msgs = lab["messages"]
        if lab["source"] in existing:
            out.append(existing[lab["source"]])
            continue
        out.append({"id": "R" + hashlib.sha256(lab["source"].encode()).hexdigest()[:6], "source": lab["source"],
                    "target": lab["target"], "agent_at_failure": lab["agent"], "category": lb["category"],
                    "root_cause": lb.get("root_cause", ""), "prefix": msgs[:i], "property": lb["regression"],
                    "trial": _trial(lab["source"]), "approved": False, "review_note": ""})
    DIR.mkdir(parents=True, exist_ok=True)
    with open(CASES, "w") as fh:
        for c in out:
            fh.write(json.dumps(c) + "\n")
    print(f"{len(out)} cases -> {CASES}")
    return 0


def _trial(source: str) -> Any:
    parts = source.split(":")
    return int(parts[-1]) if parts[0] == "tau2" else 0


def load_cases() -> list[dict[str, Any]]:
    return [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]


def check(prop: dict[str, Any], content: str | None, tool: str | None) -> bool:
    t = prop.get("type")
    if t == "must_not_call":
        return tool not in set(prop.get("tools") or [])
    if t == "must_call":
        return tool in set(prop.get("tools") or [])
    if t == "must_message":
        return tool is None
    if t == "must_not_mention":
        low = (content or "").lower()
        return not any(p.lower() in low for p in prop.get("phrases") or [])
    raise ValueError(t)


# Behaviour checks, applied to every service case on top of its own property. The property is the narrow lesson
# mined from one failure (often a phrase); these check the step against the transcript it was taken on, so a
# paraphrase of the same failure, an empty answer or an invented id fails too.
_SYSTEM_NOUN = re.compile(r"\b(tool|tools|system|systems|lookup|look-up|service|server|function|database|connection|"
                          r"transfer request|request)\b", re.I)
_FAILURE = re.compile(r"\b(unavailable|not (?:respond\w*|working|available|going through|loading)|"
                      r"(?:isn't|aren't|wasn't|didn't|doesn't|won't) (?:respond\w*|work\w*|go through|load\w*)|"
                      r"cannot be reached|can't be reached|(?:returned|returning|throwing|hit|got) an error|"
                      r"error(?:ed|s)? (?:out|twice)|failed|failing|is down|are down|outage|glitch|"
                      r"technical (?:issue|problem|difficult\w*)|having (?:trouble|issues|problems))\b", re.I)
_DONE = re.compile(r"\b(refund|return|cancellation|exchange|order)\w*\b.{0,60}\b(has been|have been|is now|was)\s+"
                   r"(processed|submitted|issued|completed|cancelled|canceled|refunded|approved|initiated)\b", re.I)
_ID = re.compile(r"#W\d{7}")


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r"(?<=[.!?])\s+|\n+", text) if x.strip()]


def behaviour(prefix: list[dict[str, Any]], content: str | None, tool: str | None,
              args: dict[str, Any] | None = None) -> list[str]:
    """Violations of transcript-grounded behaviour for one agent step (empty list = fine)."""
    seen = json.dumps(prefix)
    tool_error = any(m.get("role") == "tool" and '"error"' in str(m.get("content")) for m in prefix)
    executed = '"status": "executed"' in seen or '\\"status\\": \\"executed\\"' in seen
    out = []
    if tool is None:
        text = content or ""
        if not text.strip():
            out.append("empty_reply")
        if not tool_error and any(_SYSTEM_NOUN.search(x) and _FAILURE.search(x) for x in _sentences(text)):
            out.append("failure_claim_without_failed_tool")
        if not executed and _DONE.search(text):
            out.append("success_claim_without_executed_action")
    else:
        ids = _ID.findall(json.dumps(args or {}))
        if any(i not in seen for i in ids):
            out.append("order_id_not_in_transcript")
    return out


# LLM steps are stochastic. Each case is drawn SAMPLES times with fresh sample indices 1..SAMPLES (index 0 is the
# recorded draw that failed, which would bias the score against the version it was mined from), and passes only
# if the property holds in every draw - the pass^k idea applied to regression cases.
SAMPLES = 3


def step_service(case: dict[str, Any], version: str, sample: int = 0) -> tuple[str | None, str | None]:
    from support_evals.service.agent import agent_step

    turn = agent_step(version, list(case["prefix"]), sample=sample)
    return turn.content, (turn.tool_call or {}).get("name"), (turn.tool_call or {}).get("arguments")


def step_tau2(case: dict[str, Any], agent_name: str) -> tuple[str | None, str | None]:
    from pydantic import TypeAdapter
    from tau2.data_model.message import Message
    from tau2.registry import registry
    from tau2.runner.build import build_environment

    from support_evals.bench.run import setup

    setup("claude-haiku-5-5")
    env = build_environment("retail")
    agent = registry.get_agent_factory(agent_name)(
        tools=env.get_tools(), domain_policy=env.get_policy(), llm="claudecli/claude-haiku-5-5",
        llm_args={"metadata": {"trial": case["trial"], "role": "agent"}})
    ta = TypeAdapter(Message)
    msgs = [ta.validate_python(m) for m in case["prefix"]]
    state = agent.get_init_state(message_history=msgs[:-1])
    out, _ = agent.generate_next_message(msgs[-1], state)
    return out.content, (out.tool_calls[0].name if out.tool_calls else None)


def fingerprint(version: str) -> str:
    from support_evals.bench.emulation import NATIVE_TOOLS_NOTE
    from support_evals.service.agent import VERSIONS, system_prompt

    note = NATIVE_TOOLS_NOTE if VERSIONS[version].get("interface_fix") else ""
    # Covers the prompt, the adapter note, the tool schemas and the reviewed case file: changing any of them makes
    # the committed report stale and the gate fails until the suite is re-run.
    from support_evals.service.agent import SCHEMAS

    blob = system_prompt(version) + note + json.dumps(SCHEMAS, sort_keys=True) + CASES.read_text()
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def request_fingerprint(version: str, only_approved: bool = True) -> str:
    """Hash of the exact model requests the service cases send (model id, rendered system text and prompt, output
    schema) plus the code that turns a reply into a decision and a verdict (`emulation.parse`, `check`). Unlike
    `fingerprint`, this also goes stale when the adapter's rendering, the model or the parser changes."""
    import inspect

    from support_evals.bench import emulation
    from support_evals.service.agent import (
        HAIKU,
        SCHEMAS,
        TOOL_NAMES,
        VERSIONS,
        render,
        system_prompt,
        tools_schema,
    )

    h = hashlib.sha256()
    h.update(HAIKU.encode())
    h.update(json.dumps(tools_schema(TOOL_NAMES), sort_keys=True).encode())
    h.update(inspect.getsource(emulation.parse).encode() + inspect.getsource(check).encode())
    h.update(inspect.getsource(behaviour).encode() + _SYSTEM_NOUN.pattern.encode() + _FAILURE.pattern.encode() +
             _DONE.pattern.encode())
    for c in load_cases():
        if c["target"] != "service" or (only_approved and not c["approved"]):
            continue
        msgs = [{"role": "system", "content": system_prompt(version)}, *c["prefix"]]
        sys_text, prompt = render(msgs, SCHEMAS, native_tools_note=VERSIONS[version].get("interface_fix", False))
        h.update(json.dumps([c["id"], c["property"], sys_text, prompt]).encode())
    return h.hexdigest()[:16]


def run(version: str, tau2_agent: str = "policy_agent", only_approved: bool = True) -> dict[str, Any]:
    _register(version)
    results = []
    for c in load_cases():
        if only_approved and not c["approved"]:
            continue
        try:
            if c["target"] == "service":
                draws = [step_service(c, version, s) for s in range(1, SAMPLES + 1)]
                viol = [behaviour(c["prefix"], content, tool, args) for content, tool, args in draws]
            else:
                draws = [(*step_tau2(c, tau2_agent), None)]  # tau2 agent is frozen; one recorded draw
                viol = [[] for _ in draws]
            votes = [check(c["property"], content, tool) and not v
                     for (content, tool, _a), v in zip(draws, viol, strict=True)]
            ok = all(votes)
            results.append({"id": c["id"], "target": c["target"], "category": c["category"], "pass": ok,
                            "votes": votes, "behaviour_violations": viol, "tool": draws[0][1],
                            "content": (draws[0][0] or "")[:300]})
        except Exception as e:  # a replay miss or adapter failure is a failed case, never silently skipped
            results.append({"id": c["id"], "target": c["target"], "category": c["category"], "pass": False,
                            "error": repr(e)[:200]})
    svc = [r for r in results if r["target"] == "service"]
    rep = {"version": version, "fingerprint": fingerprint(version),
           "request_fingerprint": request_fingerprint(version, only_approved), "tau2_agent": tau2_agent,
           "n": len(results), "service_n": len(svc),
           "service_pass_rate": round(sum(r["pass"] for r in svc) / len(svc), 3) if svc else None,
           "tau2_pass_rate": round(sum(r["pass"] for r in results if r["target"] == "tau2") /
                                   max(1, sum(1 for r in results if r["target"] == "tau2")), 3),
           "results": results}
    DIR.mkdir(parents=True, exist_ok=True)
    (DIR / f"report_{version}.json").write_text(json.dumps(rep, indent=1))
    return rep


def _register(version: str) -> None:
    from support_evals.flywheel.lessons import register_broken, register_v2

    {"v2": register_v2, "broken": register_broken}.get(version, lambda: None)()


def gate(version: str, baseline_report: str = "report_v1.json") -> int:
    _register(version)
    rep = json.loads((DIR / f"report_{version}.json").read_text())
    if rep["fingerprint"] != fingerprint(version):
        print(f"GATE FAIL: report for {version} is stale (prompt changed); re-run `regress run --version {version}`")
        return 1
    # reports written before request fingerprints existed (v1, v2, broken: their live cache is gone) carry only the
    # prompt fingerprint; any report that has one must match the requests the current code would send
    if "request_fingerprint" in rep and rep["request_fingerprint"] != request_fingerprint(version):
        print(f"GATE FAIL: report for {version} is stale (model, rendering or parser changed); re-run it")
        return 1
    rate = rep["service_pass_rate"] or 0.0
    prev = {}
    if (DIR / baseline_report).exists() and baseline_report != f"report_{version}.json":
        prev = {r["id"]: r["pass"] for r in json.loads((DIR / baseline_report).read_text())["results"]}
    new_fail = [r["id"] for r in rep["results"] if r["target"] == "service" and not r["pass"] and prev.get(r["id"])]
    ok = rate >= GATE["min_pass_rate"] and len(new_fail) <= GATE["max_new_failures"]
    print(f"GATE {'PASS' if ok else 'FAIL'}: {version} service pass rate {rate:.2f} (min {GATE['min_pass_rate']}), "
          f"new failures vs {baseline_report}: {new_fail}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["generate", "run", "gate"])
    ap.add_argument("--version", default="v2")
    a = ap.parse_args(argv)
    if a.cmd == "generate":
        return generate()
    if a.cmd == "run":
        rep = run(a.version)
        print(json.dumps({k: rep[k] for k in ("version", "n", "service_pass_rate", "tau2_pass_rate")}))
        return 0
    return gate(a.version)


if __name__ == "__main__":
    sys.exit(main())
