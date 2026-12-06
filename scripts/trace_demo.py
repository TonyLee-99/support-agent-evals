"""Run one short conversation through the real service stack and export its trace as OTLP/JSON.

The model replies are scripted (no LLM call, $0, deterministic); everything else is the production path: the
Engine loop, tool validation, ownership checks, the confirmation card, the refund transaction, guards and spans.
The last model call is made to fail, to show an error span and the handoff.

  make trace-demo   -> results/traces/demo_otlp.jsonl (+ a span tree on stdout)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from support_evals.llm.base import LLMError, LLMResponse
from support_evals.service import agent as agent_mod
from support_evals.service.agent import Engine
from support_evals.service.otel import to_otlp
from support_evals.service.store import Store, load_seed

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.environ.get("SE_TRACE_OUT") or ROOT / "results" / "traces" / "demo_otlp.jsonl")
USER, ORDER, ITEM, PM = "aarav_santos_2259", "#W8528674", "4716977452", "paypal_7664977"


class Scripted:
    backend, model = "scripted", "claude-haiku-5-5"

    def __init__(self, replies: list[Any]):
        self.replies = replies

    def complete(self, system: str, prompt: str, **kw: Any) -> LLMResponse:
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return LLMResponse(text=json.dumps(r), model=self.model, structured=r, input_tokens=1800 + len(prompt) // 4,
                           output_tokens=45, cost_usd=0.0, latency_s=0.0)


def call(name: str, **args: Any) -> dict[str, Any]:
    return {"action": "tool_call", "tool_call": {"name": name, "arguments": args}}


def main() -> int:
    script = Scripted([
        call("get_order_details", order_id=ORDER),
        call("return_delivered_order_items", order_id=ORDER, item_ids=[ITEM], payment_method_id=PM),
        {"action": "message", "message": "I've prepared the return. Please confirm the card above."},
        {"action": "message", "message": "Done: the refund is on its way to your PayPal account."},
        LLMError("backend unavailable"),  # the next turn's model call fails -> error span + handoff
    ])
    agent_mod.get_client = lambda model, backend=None, **kw: script  # type: ignore[assignment]
    with tempfile.TemporaryDirectory() as d:
        eng = Engine(Store(Path(d) / "demo.sqlite", seed=load_seed()))
        cid = eng.create_conversation(USER)
        replies = eng.user_message(cid, f"Hi, I'd like to return the item from order {ORDER}.")
        card = next(r for r in replies if r["role"] == "confirmation")
        res, _ = eng.action_event(cid, card["action_id"], True, "demo-key")
        # a smoke test as well as a demo (CI runs it inside the container): the flow must change state exactly once
        store = eng.store
        assert res["status"] == "executed", res
        assert [r["amount"] for r in store.refunds()] == [289.69], store.refunds()
        assert (store.order(ORDER) or {})["status"] == "return requested"
        assert eng.action_event(cid, card["action_id"], True, "demo-key")[0]["replayed"]
        assert len(store.refunds()) == 1
        eng.user_message(cid, "Thanks. Can you also check when my other order ships?")
        doc = to_otlp(eng.trace(cid), "v3")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc) + "\n")
    spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for root in (s for s in spans if "parentSpanId" not in s):
        print(root["name"], _turn(root))
        for s in (c for c in spans if c.get("parentSpanId") == root["spanId"]):
            attrs = {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}
            dur = (int(s["endTimeUnixNano"]) - int(s["startTimeUnixNano"])) / 1e6
            extra = {k: v for k, v in attrs.items() if k.startswith(("gen_ai.usage", "gen_ai.tool.name", "error"))}
            print(f"  {s['name']:<42} {dur:8.2f} ms  {extra}")
    print(f"-> {OUT} ({len(spans)} spans)")
    return 0


def _turn(root: dict[str, Any]) -> str:
    return next(f"turn {a['value']['intValue']}" for a in root["attributes"] if a["key"] == "support.turn")


if __name__ == "__main__":
    sys.exit(main())
