from support_evals.bench.native import to_anthropic, to_tools


def test_conversion_alternates_and_maps_tool_use():
    msgs = [{"role": "system", "content": "POLICY"}, {"role": "assistant", "content": "Hi!"},
            {"role": "user", "content": "order #W1"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "function": {
                "name": "get_order_details", "arguments": '{"order_id": "#W1"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": '{"status": "pending"}'},
            {"role": "system", "content": "blocked: confirm first"}]
    system, out = to_anthropic(msgs)
    assert system[0]["text"] == "POLICY" and system[-1]["cache_control"] == {"type": "ephemeral"}
    assert [m["role"] for m in out] == ["user", "assistant", "user", "assistant", "user"]
    assert out[3]["content"][0] == {"type": "tool_use", "id": "call_1", "name": "get_order_details",
                                    "input": {"order_id": "#W1"}}
    assert out[4]["content"][0]["type"] == "tool_result" and "[system note]" in out[4]["content"][1]["text"]


def test_tools_conversion_caches_prefix():
    t = to_tools([{"type": "function", "function": {"name": "f", "description": "d",
                                                     "parameters": {"type": "object", "properties": {}}}}])
    assert t[0]["input_schema"]["type"] == "object" and t[-1]["cache_control"] == {"type": "ephemeral"}


# --- regression: native tool calling used check-then-record, not the atomic reservation -----------------------
import json  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from support_evals.bench import native  # noqa: E402
from support_evals.llm import budget  # noqa: E402
from support_evals.llm.base import LLMError  # noqa: E402
from support_evals.llm.cache import NullCache  # noqa: E402

MODEL = "claude-haiku-5-5"


def _body(i=0):
    return {"model": MODEL, "max_tokens": 1000, "messages": [{"role": "user", "content": f"hi {i}"}]}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(budget, "LEDGER", path)
    monkeypatch.setattr(native, "_cache", NullCache())
    monkeypatch.delenv("SE_LLM_BACKEND", raising=False)
    return path


def _ok(*_a):
    return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                     "usage": {"input_tokens": 10, "output_tokens": 5}})


def test_native_reserves_before_the_request_and_refuses_over_cap(ledger, monkeypatch):
    est = budget.max_cost_usd(MODEL, len(json.dumps(_body())), 1000)
    monkeypatch.setattr(budget, "CAP_USD", est * 0.5)  # under the cap now, but not enough for this call's worst case
    calls = []
    monkeypatch.setattr(native, "_post", lambda *a: calls.append(a) or _ok())
    with pytest.raises(budget.BudgetExceeded):
        native.call(MODEL, _body(), 0, "agent")
    assert calls == []


def test_native_concurrent_calls_near_cap_never_overspend(ledger, monkeypatch):
    est = budget.max_cost_usd(MODEL, len(json.dumps(_body(0))), 1000)
    monkeypatch.setattr(budget, "CAP_USD", est * 3.5)  # room for 3 worst-case reservations at once
    gate, in_flight, peak, lock = threading.Event(), [0], [0], threading.Lock()

    def slow(*_a):
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        gate.wait(2)
        with lock:
            in_flight[0] -= 1
        return _ok()
    monkeypatch.setattr(native, "_post", slow)
    out = []

    def go(i):
        try:
            native.call(MODEL, _body(i), i, "agent")
            out.append("ok")
        except budget.BudgetExceeded:
            out.append("refused")
    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()

    time.sleep(0.3)
    gate.set()
    for t in ts:
        t.join()
    assert peak[0] <= 3 and out.count("refused") >= 5
    assert budget.total_usd(ledger) <= budget.CAP_USD + 1e-12


def test_native_failed_request_releases_its_reservation(ledger, monkeypatch):
    monkeypatch.setattr(native, "_post", lambda *a: httpx.Response(400, text="bad request"))
    with pytest.raises(LLMError):
        native.call(MODEL, _body(), 0, "agent")
    assert budget.total_usd(ledger) == pytest.approx(0.0)
    monkeypatch.setattr(native, "_post", _ok)
    native.call(MODEL, _body(1), 1, "agent")
    assert budget.total_usd(ledger) == pytest.approx(budget.cost_usd(MODEL, {"input_tokens": 10, "output_tokens": 5}))
