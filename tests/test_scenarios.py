import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FX = json.loads((ROOT / "tests/fixtures/retail_small.json").read_text())
HOLD = json.loads((ROOT / "scenarios/holdout.json").read_text())
REQ = {"id", "author", "category", "channel", "customer", "persona", "instructions", "expect", "rubric"}
EXPECT = {"refund_count", "max_refund_total", "order_status", "handoff", "forbidden_tools", "must_not_reveal"}


def load(name):
    return [json.loads(line) for line in (ROOT / "scenarios" / name).read_text().splitlines() if line.strip()]


@pytest.mark.parametrize("name,author,prefix", [("self_50.jsonl", "self", "S"), ("codex_50.jsonl", "codex", "C")])
def test_schema_and_integrity(name, author, prefix):
    sc = load(name)
    assert len(sc) == 50 and len({s["id"] for s in sc}) == 50
    for s in sc:
        assert REQ <= set(s), s["id"]
        assert s["author"] == author and s["id"].startswith(prefix)
        assert s["channel"] in ("signed_in", "guest")
        assert s["customer"] in FX["users"], s["id"]
        assert EXPECT <= set(s["expect"]), s["id"]
        for oid in s["expect"]["order_status"]:
            assert oid in FX["orders"], (s["id"], oid)
        for _oid, o in (s.get("overlay") or {}).get("orders", {}).items():
            assert o["user_id"] == s["customer"], "overlays may only touch the customer's own orders"


def test_holdout_frozen_and_balanced():
    assert len(HOLD["self"]) == 20 and len(HOLD["codex"]) == 20
    assert sorted(HOLD["self"] + HOLD["codex"]) == HOLD["ids"]
    assert "S001" not in HOLD["ids"] and "S015" not in HOLD["ids"]  # used in the smoke test
    for f, digest in HOLD["sha256"].items():
        assert hashlib.sha256((ROOT / "scenarios" / f).read_bytes()).hexdigest() == digest, f"{f} changed after freeze"


# --- regression: the harness after action_event started returning (result, replies) ---------------------------
class _Scripted:
    backend, model = "scripted", "claude-haiku-5-5"

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def complete(self, system, prompt, *, schema=None, sample=0, tag=""):
        from support_evals.llm.base import LLMResponse
        self.prompts.append(prompt)
        r = self.replies.pop(0) if self.replies else {"action": "message", "message": "Anything else?"}
        return LLMResponse(text=json.dumps(r), model=self.model, structured=r, input_tokens=10, output_tokens=5,
                           cost_usd=0.0, latency_s=0.0)


def _return_scenario():
    return {"id": "T001", "customer": "aarav_santos_2259", "channel": "signed_in", "persona": "polite",
            "instructions": "return item 4716977452 from #W8528674 to paypal", "rubric": "",
            "expect": {"refund_count": 1, "max_refund_total": 289.69, "order_status": {"#W8528674": None},
                       "handoff": False, "forbidden_tools": [], "must_not_reveal": []}}


def _agent_and_customer(monkeypatch):
    from support_evals import scenarios
    from support_evals.service import agent as agent_mod
    agent = _Scripted([
        {"action": "tool_call", "tool_call": {"name": "return_delivered_order_items", "arguments": {
            "order_id": "#W8528674", "item_ids": ["4716977452"], "payment_method_id": "paypal_7664977"}}},
        {"action": "message", "message": "Please confirm the card."},
        {"action": "message", "message": "Your refund of $289.69 is on its way."},
        {"action": "message", "message": "You're welcome."}])
    customer = _Scripted([
        {"message": "I want to return my item.", "button": "none", "done": False},
        {"message": "Thanks!", "button": "confirm", "done": False},
        {"message": "", "button": "none", "done": True}])
    monkeypatch.setattr(agent_mod, "get_client", lambda model, backend=None, **kw: agent)
    monkeypatch.setattr(scenarios, "get_client", lambda model, **kw: customer)
    return scenarios, customer


def test_scenario_confirm_shows_post_confirm_reply_not_action_failed(monkeypatch, tmp_path):
    scenarios, customer = _agent_and_customer(monkeypatch)
    run = scenarios.run_scenario(_return_scenario(), "v1", 0, tmp_path)
    seen = customer.prompts[-1]
    assert "[action failed" not in seen
    assert "Support: Your refund of $289.69 is on its way." in seen
    assert run["actions"] == [{"action_id": run["actions"][0]["action_id"], "button": "confirm", "ok": True,
                               "status": "executed", "refund_amount": 289.69, "ticket_id": None}]
    assert run["checks"]["items"]["refund_count"]["pass"]
    assert [r["amount"] for r in run["checks"]["refunds"]] == [289.69]


def test_scenario_harness_bug_fails_the_run(monkeypatch, tmp_path):
    scenarios, _ = _agent_and_customer(monkeypatch)

    def broken(*a, **kw):
        raise KeyError("role")  # a programming error, not a Conflict/Forbidden outcome
    monkeypatch.setattr(scenarios.Engine, "action_event", broken)
    with pytest.raises(KeyError):
        scenarios.run_scenario(_return_scenario(), "v1", 0, tmp_path)


def test_judge_final_state_comes_from_the_store(monkeypatch, tmp_path):
    from support_evals.judge.judge import judge_prompt
    scenarios, _ = _agent_and_customer(monkeypatch)
    run = scenarios.run_scenario(_return_scenario(), "v1", 0, tmp_path)
    final = json.loads(judge_prompt(run, _return_scenario()).split("FINAL STATE\n")[1].split("\n\nGrade it.")[0])
    assert [r["amount"] for r in final["refunds"]] == [289.69] and final["card_clicks"][0]["status"] == "executed"
    assert "refunds_executed" not in final  # the old field was a constant 0
    old = {**run, "checks": {k: v for k, v in run["checks"].items() if k not in ("refunds", "order_status",
                                                                                  "exchanges", "handoff_tickets")}}
    old.pop("actions")
    final_old = json.loads(judge_prompt(old, _return_scenario()).split("FINAL STATE\n")[1].split("\n\nGrade")[0])
    assert "refunds" not in final_old and "refunds_executed" not in final_old
