"""One regression test per bug that a code review reproduced against the service (named after the bug)."""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from support_evals.llm.base import LLMError
from support_evals.service.agent import LLM_DOWN_TEXT, Busy, Engine
from support_evals.service.app import create_app, sign
from support_evals.service.config import ConfigError, load_config
from support_evals.service.tools import Conflict, Forbidden, Session, sha

from .conftest import (
    A_DELIVERED,
    A_ITEM,
    A_ITEM2,
    A_PENDING,
    A_PM,
    C_I1,
    C_O1,
    C_PM2,
    A,
    C,
    propose_return,
    say,
    tool,
)

OPS = {"X-Ops-Token": "ops-dev", "X-Ops-Actor": "oncall-sam"}


def new_conv(client, hdr, user=A):
    return client.post("/v1/conversations", json={}, headers=hdr(user)).json()["conversation_id"]


@pytest.mark.parametrize("name,args", [
    ("calculate", {"expression": "1/0"}),
    ("calculate", {"expression": "12 +"}),
    ("return_delivered_order_items", {"order_id": A_DELIVERED, "item_ids": 5, "payment_method_id": A_PM}),
    ("return_delivered_order_items", {"order_id": A_DELIVERED, "item_ids": [{"x": 1}], "payment_method_id": A_PM}),
    ("get_order_details", {"order_id": None}),
])
def test_tool_args_never_500(client, hdr, llm, store, name, args):
    cid = new_conv(client, hdr)
    llm.push(tool(name, **args), say("Sorry, something went wrong with that."))
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr())
    assert r.status_code == 200
    msgs = Engine(store).messages(cid)
    i = next(k for k, m in enumerate(msgs) if m.get("tool_calls"))
    assert msgs[i + 1]["role"] == "tool" and "error" in json.loads(msgs[i + 1]["content"])  # every call has a result
    span = next(s for s in client.get(f"/v1/conversations/{cid}/trace", headers=hdr()).json()["spans"]
                if s["kind"] == "tool")
    assert span["ok"] is False


def test_unexpected_tool_exception_is_contained(client, hdr, llm, store, monkeypatch):
    cid = new_conv(client, hdr)
    eng = client.app.state.engine

    def boom(*a, **k):
        raise IndexError("payment_history is empty")

    monkeypatch.setattr(eng.tools, "read", boom)
    llm.push(tool("get_order_details", order_id=A_DELIVERED), say("Let me get a human to help."))
    assert client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr()).status_code == 200
    tool_msg = [m for m in Engine(store).messages(cid) if m["role"] == "tool"][0]
    assert json.loads(tool_msg["content"])["code"] == "internal_error"


def test_concurrent_messages_one_turn_wins(store, llm):
    eng = Engine(store)
    cid = eng.create_conversation(A)
    gate = threading.Event()

    def slow(prompt):
        gate.wait(2)
        return say("ok")

    llm.push(slow)
    results: list[str] = []

    def send():
        try:
            eng.user_message(cid, "hello")
            results.append("ok")
        except Busy:
            results.append("busy")

    threads = [threading.Thread(target=send) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join()
    assert sorted(results) == ["busy", "busy", "busy", "ok"]
    seqs = [r["seq"] for r in store.conn().execute("SELECT seq FROM messages WHERE conversation_id=? ORDER BY seq",
                                                    (cid,))]
    assert seqs == list(range(len(seqs)))
    spans = [r["seq"] for r in store.conn().execute("SELECT seq FROM spans WHERE conversation_id=?", (cid,))]
    assert len(spans) == len(set(spans))
    eng.user_message(cid, "and again")  # the lock is released after the turn


def _exchange_card(tools, store):
    pid = store.order(C_O1)["items"][1]["product_id"]
    doc = store.product(pid)
    new = next(v for v, d in doc["variants"].items() if d["available"] and v != C_I1)
    act = tools.propose(Session(conversation_id="conv_test", principal=C), "exchange_delivered_order_items",
                        {"order_id": C_O1, "item_ids": [C_I1], "new_item_ids": [new], "payment_method_id": C_PM2})
    return act, pid, doc, new


@pytest.mark.parametrize("change", ["price_up", "unavailable"])
def test_exchange_price_change_after_card_conflicts(tools, store, change):
    act, pid, doc, new = _exchange_card(tools, store)
    if change == "price_up":
        doc["variants"][new]["price"] += 400.0
    else:
        doc["variants"][new]["available"] = False
    store.conn().execute("UPDATE products SET doc=? WHERE product_id=?", (json.dumps(doc), pid))
    with pytest.raises(Conflict):
        tools.confirm(C, act["action_id"], "k")
    assert store.conn().execute("SELECT COUNT(*) FROM exchanges").fetchone()[0] == 0
    assert store.order(C_O1)["status"] == "delivered"


def test_llm_error_hands_off(client, hdr, llm, store):
    cid = new_conv(client, hdr)

    def down(prompt):
        raise LLMError("backend unavailable")

    llm.push(down)
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "where is my order"}, headers=hdr())
    assert r.status_code == 200 and r.json()["replies"][-1]["content"] == LLM_DOWN_TEXT
    assert r.json()["state"] == "handed_off"
    t = client.get("/v1/handoffs", headers=OPS).json()
    assert [x["reason"] for x in t] == ["llm_unavailable"]
    span = [s for s in client.get(f"/v1/conversations/{cid}/trace", headers=hdr()).json()["spans"]
            if s["kind"] == "llm"][0]
    assert span["ok"] is False and span["error"] == "llm_unavailable"


def test_turn_deadline(client, hdr, llm, monkeypatch):
    monkeypatch.setattr(client.app.state.engine, "turn_deadline_s", 0.3)  # SE_TURN_DEADLINE_S=0.3
    cid = new_conv(client, hdr)

    def stuck(prompt):
        time.sleep(1.5)
        return say("too late")

    llm.push(stuck)
    t0 = time.monotonic()
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr())
    assert time.monotonic() - t0 < 1.2  # the customer is answered at the deadline, not when the model returns
    assert r.json()["replies"][-1]["content"] == LLM_DOWN_TEXT
    assert client.get("/v1/handoffs", headers=OPS).json()[0]["reason"] == "llm_timeout"


def test_kill_switch_flips_at_runtime(client, hdr, llm, store):
    cid = new_conv(client, hdr)
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    card = [x for x in client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"},
                                   headers=hdr()).json()["replies"] if x["role"] == "confirmation"][0]
    assert client.post("/v1/ops/writes", json={"enabled": False, "reason": "injection campaign"},
                       headers={"X-Ops-Token": "wrong", "X-Ops-Actor": "x"}).status_code == 401
    off = client.post("/v1/ops/writes", json={"enabled": False, "reason": "injection campaign"}, headers=OPS)
    assert off.json() == {"writes_enabled": False}
    r = client.post(f"/v1/conversations/{cid}/actions/{card['action_id']}/confirm",
                    headers={**hdr(), "Idempotency-Key": "k"})
    assert r.status_code == 409 and store.refunds() == []
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM2], payment_method_id=A_PM),
             say("Changes are paused."))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "the other one then"}, headers=hdr())
    tool_msg = [m for m in Engine(store).messages(cid) if m["role"] == "tool"][-1]
    assert json.loads(tool_msg["content"])["code"] == "writes_disabled"
    audit = store.conn().execute("SELECT actor, action, detail FROM ops_audit").fetchall()
    assert [tuple(a) for a in audit] == [("oncall-sam", "writes_disabled", "injection campaign")]
    client.post("/v1/ops/writes", json={"enabled": True, "reason": "campaign blocked"}, headers=OPS)
    assert store.writes_enabled()


def test_confirm_in_other_conversation_rejected(tools, store):
    act = propose_return(tools, conv="conv_1")
    with pytest.raises(Forbidden):
        tools.confirm(A, act["action_id"], "k", conversation_id="conv_2")
    with pytest.raises(Forbidden):
        tools.cancel_action(A, act["action_id"], conversation_id="conv_2")
    assert store.refunds() == []
    assert tools.confirm(A, act["action_id"], "k", conversation_id="conv_1")["status"] == "executed"


def test_escalation_cancels_other_cards(client, hdr, llm, store):
    cid = new_conv(client, hdr)
    llm.push(tool("cancel_pending_order", order_id=A_PENDING, reason="no longer needed"),
             tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm both."))
    cards = [x for x in client.post(f"/v1/conversations/{cid}/messages", json={"text": "cancel and return"},
                                    headers=hdr()).json()["replies"] if x["role"] == "confirmation"]
    big, small = cards
    n_prompts = len(llm.prompts)
    r = client.post(f"/v1/conversations/{cid}/actions/{big['action_id']}/confirm",
                    headers={**hdr(), "Idempotency-Key": "k1"}).json()
    assert r["action"]["status"] == "escalated" and r["state"] == "handed_off"
    assert len(llm.prompts) == n_prompts  # no model turn on a conversation a human now owns
    again = client.post(f"/v1/conversations/{cid}/actions/{small['action_id']}/confirm",
                        headers={**hdr(), "Idempotency-Key": "k2"})
    assert again.status_code == 409 and store.refunds() == []


def test_confirm_result_survives_llm_failure(client, hdr, llm, store):
    cid = new_conv(client, hdr)
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    card = [x for x in client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"},
                                   headers=hdr()).json()["replies"] if x["role"] == "confirmation"][0]

    def down(prompt):
        raise LLMError("backend unavailable")

    llm.push(down)
    url = f"/v1/conversations/{cid}/actions/{card['action_id']}/confirm"
    r = client.post(url, headers={**hdr(), "Idempotency-Key": "k"}).json()
    assert r["action"]["status"] == "executed" and r["action"]["refund_amount"] == pytest.approx(289.69)
    assert r["replies"][-1]["content"] == LLM_DOWN_TEXT and len(store.refunds()) == 1
    retry = client.post(url, headers={**hdr(), "Idempotency-Key": "k"}).json()
    assert retry["action"]["status"] == "executed" and retry["action"]["replayed"] and retry["replies"] == []
    assert len(store.refunds()) == 1


def test_prod_refuses_default_secrets(monkeypatch, store):
    monkeypatch.delenv("SE_ENV")
    for k in ("SE_SESSION_SECRET", "SE_OPS_TOKEN", "SE_DEMO_LOGIN", "SE_CARD_SEAL_KEY", "SE_LLM_CACHE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SE_LLM_BACKEND", "anthropic")
    with pytest.raises(ConfigError, match="SE_SESSION_SECRET"):
        create_app(store=store)
    monkeypatch.setenv("SE_SESSION_SECRET", "dev-only-secret-change-me")
    monkeypatch.setenv("SE_OPS_TOKEN", "ops-dev")
    with pytest.raises(ConfigError):
        create_app(store=store)
    monkeypatch.setenv("SE_SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("SE_OPS_TOKEN", "y" * 20)
    with pytest.raises(ConfigError, match="SE_CARD_SEAL_KEY"):  # card seals need their own key
        create_app(store=store)
    monkeypatch.setenv("SE_CARD_SEAL_KEY", "x" * 40)  # same as the session secret: refused
    with pytest.raises(ConfigError, match="SE_CARD_SEAL_KEY"):
        create_app(store=store)
    monkeypatch.setenv("SE_CARD_SEAL_KEY", "z" * 40)
    monkeypatch.setenv("SE_DEMO_LOGIN", "1")
    with pytest.raises(ConfigError, match="DEMO_LOGIN"):
        create_app(store=store)
    monkeypatch.delenv("SE_DEMO_LOGIN")
    monkeypatch.setenv("SE_LLM_CACHE", "1")
    with pytest.raises(ConfigError, match="SE_LLM_CACHE"):  # customer prompts on disk
        create_app(store=store)
    monkeypatch.delenv("SE_LLM_CACHE")
    monkeypatch.setenv("SE_LLM_BACKEND", "replay")
    with pytest.raises(ConfigError, match="replay"):
        create_app(store=store)
    monkeypatch.setenv("SE_LLM_BACKEND", "claude_cli")
    with pytest.raises(ConfigError, match="claude_cli"):
        create_app(store=store)
    monkeypatch.setenv("SE_LLM_BACKEND", "anthropic")
    c = TestClient(create_app(store=store))
    assert c.post("/v1/demo/login", json={"user_id": A}).status_code == 404  # no impersonation endpoint
    assert load_config().env == "prod"


def test_expired_token_401(client, hdr):
    old = sign(A, issued_at=time.time() - 9 * 3600)
    assert client.post("/v1/conversations", json={}, headers={"X-Session-Token": old}).status_code == 401
    forged = sign(A).replace(A, C)
    assert client.post("/v1/conversations", json={}, headers={"X-Session-Token": forged}).status_code == 401


def test_client_cannot_pick_agent_version(client, hdr, store):
    r = client.post("/v1/conversations", json={"agent_version": "baseline"}, headers=hdr())
    assert r.status_code == 200
    cid = r.json()["conversation_id"]
    assert Engine(store).conversation(cid)["agent_version"].startswith("v3|")


def test_guest_conversation_needs_guest_token(client, hdr, llm):
    g1 = client.post("/v1/conversations", json={}).json()
    g2 = client.post("/v1/conversations", json={}).json()
    cid = g1["conversation_id"]
    assert client.get(f"/v1/conversations/{cid}").status_code == 404
    assert client.get(f"/v1/conversations/{cid}/trace").status_code == 404
    assert client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}).status_code == 404
    assert client.get(f"/v1/conversations/{cid}", headers={"X-Guest-Token": g2["guest_token"]}).status_code == 404
    assert client.get(f"/v1/conversations/{cid}", headers=hdr()).status_code == 404
    assert client.get(f"/v1/conversations/{cid}", headers={"X-Guest-Token": g1["guest_token"]}).status_code == 200
    # a guest token is not a session token
    assert client.post("/v1/conversations", json={},
                       headers={"X-Session-Token": g1["guest_token"]}).status_code == 401


def test_guest_reads_redacted(tools, store):
    guest = Session(conversation_id="g", principal=None)
    uid = tools.read(guest, "find_user_id_by_email", {"email": store.user(A)["email"]})
    u = tools.read(guest, "get_user_details", {"user_id": uid})
    o = tools.read(guest, "get_order_details", {"order_id": A_DELIVERED})
    assert "payment_methods" not in u and "email" not in u and set(u["address"]) == {"city", "state"}
    assert "payment_history" not in o and set(o["address"]) == {"city", "state"} and o["items"]
    signed = Session(conversation_id="s", principal=A)
    assert "payment_methods" in tools.read(signed, "get_user_details", {"user_id": A})


def test_span_args_redacted(client, hdr, llm, store):
    email = store.user(A)["email"]
    cid = new_conv(client, hdr)
    llm.push(tool("find_user_id_by_email", email=email), say("Found you."))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": f"I'm {email}"}, headers=hdr())
    docs = [r["doc"] for r in store.conn().execute("SELECT doc FROM spans WHERE conversation_id=?", (cid,))]
    assert not any(email in d for d in docs)
    assert any("sha256:" in d for d in docs)


def test_payload_tamper_detected(tools, store):
    """Editing the payload *and* recomputing a plain sha256 in the hash column must still be caught."""
    act = propose_return(tools)
    row = store.conn().execute("SELECT payload FROM pending_actions WHERE action_id=?", (act["action_id"],)).fetchone()
    forged = row["payload"].replace(A_ITEM, A_ITEM2)
    store.conn().execute("UPDATE pending_actions SET payload=?, payload_hash=? WHERE action_id=?",
                         (forged, sha(forged), act["action_id"]))
    with pytest.raises(Conflict):
        tools.confirm(A, act["action_id"], "k")
    assert store.refunds() == []


def test_readyz_reports_dependencies(monkeypatch, store):
    """Real client wiring (no scripted model): readyz names the client the engine actually built."""
    monkeypatch.setenv("SE_LLM_BACKEND", "replay")
    r = TestClient(create_app(store=store)).get("/readyz")
    assert r.status_code == 200 and r.json()["ready"] and r.json()["agent_version"] == "v3"
    assert r.json()["llm"] == "replay"


def test_readyz_fails_when_served_backend_differs_from_config(client):
    """The scripted test model is not the configured backend; readiness must say so instead of trusting config."""
    r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["detail"]["llm"] == "scripted"
    assert r.json()["detail"]["llm_backend"] is False


def test_new_conversation_hides_internal_messages(client, hdr):
    for headers in ({}, hdr()):
        msgs = client.post("/v1/conversations", json={}, headers=headers).json()["messages"]
        assert all(m["role"] in ("user", "assistant") for m in msgs)
        assert not any("Session context" in (m.get("content") or "") for m in msgs)
