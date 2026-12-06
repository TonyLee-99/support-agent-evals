"""Regression tests for the second code review (each named after the bug it reproduced)."""

import dataclasses
import json
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from support_evals.llm import budget
from support_evals.llm.anthropic_api import AnthropicClient
from support_evals.llm.claude_cli import ClaudeCLIClient
from support_evals.service import agent as agent_mod
from support_evals.service.agent import CAPACITY_TEXT, LLM_DOWN_TEXT, TOO_LONG_TEXT, Busy, Engine
from support_evals.service.app import create_app, sign
from support_evals.service.config import load_config

from .conftest import A_DELIVERED, A_ITEM, A_PM, A, C, say, tool

OPS = {"X-Ops-Token": "ops-dev"}


def _prod_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SE_ENV", "prod")
    monkeypatch.setenv("SE_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("SE_OPS_TOKEN", "o" * 20)
    monkeypatch.setenv("SE_CARD_SEAL_KEY", "k" * 40)
    monkeypatch.delenv("SE_LLM_BACKEND", raising=False)  # the default must be what is served
    monkeypatch.delenv("SE_DEMO_LOGIN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("SE_CACHE_DIR", str(tmp_path / "llm_cache"))
    monkeypatch.setattr(budget, "LEDGER", tmp_path / "ledger.jsonl")

    def no_cli(*a, **k):
        raise AssertionError("the serving path must never build the subscription CLI client")

    monkeypatch.setattr(ClaudeCLIClient, "__init__", no_cli)
    calls = []

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={
            "content": [{"type": "tool_use", "name": "respond",
                         "input": {"action": "message", "message": "Hello from the API"}}],
            "usage": {"input_tokens": 1000, "output_tokens": 20}})

    transport = httpx.MockTransport(handler)
    real_http = AnthropicClient._http

    def http(self):
        c = real_http(self)
        c._transport = transport  # only the network is replaced; client, budget, parsing and wiring are real
        return c

    monkeypatch.setattr(AnthropicClient, "_http", http)
    return calls


def test_prod_serves_configured_backend_without_cli_fallback(monkeypatch, tmp_path, store):
    """HIGH-1: config said `anthropic` while the engine used the CLI default; over budget it fell back to the CLI."""
    calls = _prod_env(monkeypatch, tmp_path)
    app = create_app(store=store)
    c = TestClient(app)
    ready = c.get("/readyz").json()
    assert ready["ready"] and ready["llm"] == "anthropic"
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr).json()
    assert r["replies"][-1]["content"] == "Hello from the API" and len(calls) == 1
    assert not (tmp_path / "llm_cache").exists()  # production does not persist customer prompts
    # the shared budget is used up: the turn must fail closed (handoff), never switch to the CLI
    with open(budget.LEDGER, "a") as fh:
        fh.write(json.dumps({"project": "other", "usd": 1000.0}) + "\n")
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "and my refund?"}, headers=hdr).json()
    assert r["replies"][-1]["content"] == LLM_DOWN_TEXT and r["state"] == "handed_off" and len(calls) == 1
    assert [t["reason"] for t in c.get("/v1/handoffs", headers={"X-Ops-Token": "o" * 20}).json()] == \
        ["llm_unavailable"]


def test_replay_backend_endpoint_miss_hands_off(monkeypatch, store, tmp_path):
    """Endpoint test with the real replay client: an unrecorded request is an outage, not a 500."""
    monkeypatch.setenv("SE_LLM_BACKEND", "replay")
    monkeypatch.setenv("SE_CACHE_DIR", str(tmp_path))
    c = TestClient(create_app(store=store))
    g = c.post("/v1/conversations", json={}).json()
    r = c.post(f"/v1/conversations/{g['conversation_id']}/messages", json={"text": "hi"},
               headers={"X-Guest-Token": g["guest_token"]})
    assert r.status_code == 200 and r.json()["replies"][-1]["content"] == LLM_DOWN_TEXT


def _card(client, hdr, llm):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    card = [x for x in client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"},
                                   headers=hdr()).json()["replies"] if x["role"] == "confirmation"][0]
    return cid, card


def test_confirm_during_reply_is_409_before_any_refund(client, hdr, llm, store):
    """HIGH-2: confirm ran outside the turn lock: money moved, the API answered 409."""
    cid, card = _card(client, hdr, llm)
    started, gate = threading.Event(), threading.Event()

    def slow(prompt):
        started.set()
        gate.wait(3)
        return say("Anything else?")

    llm.push(slow)
    t = threading.Thread(target=lambda: client.post(f"/v1/conversations/{cid}/messages",
                                                    json={"text": "one more question"}, headers=hdr()))
    t.start()
    assert started.wait(2)
    url = f"/v1/conversations/{cid}/actions/{card['action_id']}/confirm"
    r = client.post(url, headers={**hdr(), "Idempotency-Key": "k"})
    assert r.status_code == 409 and store.refunds() == []  # refused before anything was executed
    gate.set()
    t.join()
    r = client.post(url, headers={**hdr(), "Idempotency-Key": "k"}).json()
    assert r["action"]["status"] == "executed" and len(store.refunds()) == 1


def _engine(store, **cfg):
    base = dataclasses.replace(load_config(validate=False), **cfg)
    return Engine(store, config=base)


def test_slow_calls_do_not_hand_off_healthy_conversations(store, llm):
    """HIGH-3: abandoned calls filled a shared queue, so a healthy turn timed out and was handed off."""
    eng = _engine(store, llm_concurrency=2, turn_deadline_s=0.3)
    gate = threading.Event()

    def stuck(prompt):
        gate.wait(5)
        return say("late")

    llm.push(stuck, stuck)
    slow = [eng.create_conversation(A), eng.create_conversation(C)]
    for cid in slow:  # each is answered at its own deadline; its call keeps running and holds a slot
        assert eng.user_message(cid, "hi")[-1]["content"] == LLM_DOWN_TEXT
    healthy = eng.create_conversation(A)
    n = len(llm.prompts)
    assert eng.user_message(healthy, "hello")[-1]["content"] == CAPACITY_TEXT
    assert len(llm.prompts) == n and eng.conversation(healthy)["state"] == "open"  # failed fast, no handoff
    assert any(s.get("error") == "capacity" for s in eng.trace(healthy)["spans"])
    gate.set()
    for _ in range(100):  # the slots free when the stuck calls really return
        if eng._slots.acquire(blocking=False):
            eng._slots.release()
            break
        time.sleep(0.02)
    llm.push(say("Hi, how can I help?"))
    assert eng.user_message(healthy, "hello again")[-1]["content"] == "Hi, how can I help?"
    reasons = [r["reason"] for r in store.conn().execute("SELECT reason FROM handoff_tickets")]
    assert reasons == ["llm_timeout", "llm_timeout"]  # only the conversations whose own call was slow


def test_stale_lock_takeover_keeps_one_owner(store, llm, monkeypatch):
    """MEDIUM-1: the lock had no owner token: the old turn cleared the new turn's lock and a third turn got in."""
    eng = Engine(store)
    monkeypatch.setattr(eng, "lock_stale_s", lambda: 0.2)  # a turn stuck longer than this is presumed dead
    cid = eng.create_conversation(A)
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    real_read = eng.tools.read
    n = {"i": 0}

    def blocking_read(s, name, args):
        i = n["i"]
        n["i"] += 1
        entered[i].set()
        release[i].wait(3)
        return real_read(s, name, args)

    monkeypatch.setattr(eng.tools, "read", blocking_read)
    llm.push(tool("get_order_details", order_id=A_DELIVERED), tool("get_order_details", order_id=A_DELIVERED),
             say("answer from turn 2"), say("answer from turn 1"))
    t1 = threading.Thread(target=lambda: eng.user_message(cid, "first"))
    t1.start()
    assert entered[0].wait(2)
    time.sleep(0.3)  # turn 1 is now older than the stale limit
    t2 = threading.Thread(target=lambda: eng.user_message(cid, "second"))
    t2.start()
    assert entered[1].wait(2)
    release[0].set()
    t1.join()  # turn 1 finishes its tool call, sees it lost the lock, stops, and must not release turn 2's lock
    with pytest.raises(Busy):
        eng.user_message(cid, "third")
    release[1].set()
    t2.join()
    texts = [m.get("content") for m in eng.messages(cid) if m["role"] == "assistant" and m.get("content")]
    assert "answer from turn 2" in texts and "answer from turn 1" not in texts
    assert [r["message"] for r in llm.queue] == ["answer from turn 1"]  # turn 1 made no model call after takeover
    assert store.conn().execute("SELECT turn_lock_owner FROM conversations WHERE conversation_id=?",
                                (cid,)).fetchone()[0] is None


def _app(monkeypatch, store, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    return TestClient(create_app(store=store))


def test_rate_limit_429_before_any_llm_call(monkeypatch, store, llm):
    """MEDIUM-2: unauthenticated, token-spending endpoints had no rate limit."""
    c = _app(monkeypatch, store, SE_RATE_BURST=3, SE_RATE_PER_MIN=1)
    guests = [c.post("/v1/conversations", json={}) for _ in range(3)]
    assert [g.status_code for g in guests] == [200, 200, 200]
    assert c.post("/v1/conversations", json={}).status_code == 429  # guests are limited per IP, not per conversation
    g = guests[0].json()
    n = len(llm.prompts)
    r = c.post(f"/v1/conversations/{g['conversation_id']}/messages", json={"text": "hi"},
               headers={"X-Guest-Token": g["guest_token"]})
    assert r.status_code == 429 and "Retry-After" in r.headers and len(llm.prompts) == n
    signed = c.post("/v1/conversations", json={}, headers={"X-Session-Token": sign(A)})
    assert signed.status_code == 200  # a signed-in customer has their own bucket


def test_daily_spend_cap_per_client(monkeypatch, store, llm):
    """MEDIUM-2: no per-client cost cap. The scripted model costs $0.0002 per call."""
    c = _app(monkeypatch, store, SE_DAILY_USD_PER_CLIENT="0.0003")
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]
    for _ in range(2):
        assert c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr).status_code == 200
    n_prompts, n_msgs = len(llm.prompts), len(Engine(store).messages(cid))
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi again"}, headers=hdr)
    assert r.status_code == 429 and len(llm.prompts) == n_prompts
    assert len(Engine(store).messages(cid)) == n_msgs  # the refused message left no trace
    other = {"X-Session-Token": sign(C)}
    cid2 = c.post("/v1/conversations", json={}, headers=other).json()["conversation_id"]
    assert c.post(f"/v1/conversations/{cid2}/messages", json={"text": "hi"}, headers=other).status_code == 200


def test_turn_cap_hands_off_without_llm_call(monkeypatch, store, llm):
    c = _app(monkeypatch, store, SE_MAX_TURNS=2)
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]
    for _ in range(2):
        c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr)
    n = len(llm.prompts)
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr).json()
    assert r["replies"][-1]["content"] == TOO_LONG_TEXT and r["state"] == "handed_off" and len(llm.prompts) == n


def test_model_path_exception_hands_off(client, hdr, llm):
    """MEDIUM-3: only LLMError was caught on the model path; anything else was a 500 after the user turn was saved."""
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]

    def bug(prompt):
        raise RuntimeError("unexpected client bug")

    llm.push(bug)
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr())
    assert r.status_code == 200 and r.json()["replies"][-1]["content"] == LLM_DOWN_TEXT
    assert [t["reason"] for t in client.get("/v1/handoffs", headers=OPS).json()] == ["llm_internal_error"]


def test_card_seal_key_is_not_the_session_secret(monkeypatch, store):
    """LOW: cards were sealed with the session secret (one key for two purposes)."""
    eng = Engine(store, config=load_config(validate=False))
    assert eng.tools.key == load_config(validate=False).card_seal_key.encode()
    assert eng.tools.key != load_config(validate=False).session_secret.encode()
    assert agent_mod.Engine is Engine


# --- codex review: the card did not show which variant the customer was agreeing to -----------------------------
def test_card_shows_exact_replacement_variant(client, hdr, llm, store):
    from .conftest import C_I1, C_O1, C_PM1
    pid = next(i for i in store.order(C_O1)["items"] if i["item_id"] == C_I1)["product_id"]
    doc = json.loads(store.conn().execute("SELECT doc FROM products WHERE product_id=?", (pid,)).fetchone()[0])
    right, wrong = "9385662952", "8161321868"  # size L black full-zip vs size XS navy full-zip
    doc["variants"][wrong]["price"] = doc["variants"][right]["price"]  # same count, same price: only the variant differs
    store.conn().execute("UPDATE products SET doc=? WHERE product_id=?", (json.dumps(doc), pid))
    cid = client.post("/v1/conversations", json={}, headers=hdr(C)).json()["conversation_id"]
    cards = []
    for new in (right, wrong):
        llm.push(tool("exchange_delivered_order_items", order_id=C_O1, item_ids=[C_I1], new_item_ids=[new],
                      payment_method_id=C_PM1), say("Please confirm."))
        replies = client.post(f"/v1/conversations/{cid}/messages", json={"text": "exchange it"}, headers=hdr(C)).json()
        cards.append(next(x for x in replies["replies"] if x["role"] == "confirmation"))
    assert cards[0]["summary"] == cards[1]["summary"]  # the old card text could not tell them apart
    assert cards[0]["details"] != cards[1]["details"]
    assert "size L" in cards[0]["details"][0] and "size XS" in cards[1]["details"][0]
    assert "size XL" in cards[0]["details"][0]  # the item being sent back is named too
    # what the card shows is what confirm executes
    client.post(f"/v1/conversations/{cid}/actions/{cards[1]['action_id']}/confirm",
                headers={**hdr(C), "Idempotency-Key": "k1"})
    ex = store.conn().execute("SELECT new_item_id FROM exchanges WHERE order_id=?", (C_O1,)).fetchone()
    assert ex["new_item_id"] == wrong
    opts = doc["variants"][wrong]["options"]
    assert all(f"{k} {v}" in cards[1]["details"][0] for k, v in opts.items())


def test_card_details_stay_out_of_the_model_prompt(client, hdr, llm):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"}, headers=hdr()).json()
    card = next(x for x in r["replies"] if x["role"] == "confirmation")
    assert card["details"][0].startswith("Return: Bluetooth Speaker (") and "$289.69" in card["details"][0]
    assert all("Return: Bluetooth Speaker" not in p for p in llm.prompts)


# --- r3 panel: an exchange paid by gift card ignored the balance and recorded no charge ---------------------------
def _set_gift_balance(store, user, pm, bal):
    doc = store.user(user)
    doc["payment_methods"][pm]["balance"] = bal
    store.conn().execute("UPDATE users SET doc=? WHERE user_id=?", (json.dumps(doc), user))


def _upgrade(tools, pm="gift_card_6566420"):
    from support_evals.service.tools import Session

    from .conftest import C_O1
    s = Session(principal=C, conversation_id="conv_gc")
    return tools.propose(s, "exchange_delivered_order_items", {"order_id": C_O1, "item_ids": ["9970989750"],
                                                              "new_item_ids": ["1345513440"], "payment_method_id": pm})


def test_exchange_gift_card_insufficient_balance_rejected(tools, store):
    from support_evals.service.tools import ToolError
    with pytest.raises(ToolError) as e:  # $50 balance, +$86.16 owed
        _upgrade(tools)
    assert e.value.code == "insufficient_funds"
    assert store.conn().execute("SELECT COUNT(*) FROM pending_actions").fetchone()[0] == 0


def test_exchange_balance_drop_after_card_conflicts_and_charges_nothing(tools, store):
    from support_evals.service.tools import Conflict
    _set_gift_balance(store, C, "gift_card_6566420", 100.0)
    act = _upgrade(tools)
    _set_gift_balance(store, C, "gift_card_6566420", 10.0)  # spent elsewhere before the click
    with pytest.raises(Conflict):
        tools.confirm(C, act["action_id"], "k")
    assert store.conn().execute("SELECT COUNT(*) FROM exchanges").fetchone()[0] == 0
    assert store.conn().execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 0
    assert store.user(C)["payment_methods"]["gift_card_6566420"]["balance"] == 10.0


def test_exchange_upgrade_records_the_charge(tools, store):
    _set_gift_balance(store, C, "gift_card_6566420", 100.0)
    act = _upgrade(tools)
    assert tools.confirm(C, act["action_id"], "k")["status"] == "executed"
    assert tools.confirm(C, act["action_id"], "k")["replayed"]  # replay takes the money once
    rows = [dict(r) for r in store.conn().execute("SELECT amount, payment_method_id, status FROM charges")]
    assert rows == [{"amount": pytest.approx(86.16), "payment_method_id": "gift_card_6566420", "status": "captured"}]
    assert store.user(C)["payment_methods"]["gift_card_6566420"]["balance"] == pytest.approx(13.84)


# --- r3 panel: confirm / decline ran a model turn past the spend cap and had no rate limit ------------------------
def _return_card(c, hdr, llm, cid):
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"}, headers=hdr).json()
    return next(x for x in r["replies"] if x["role"] == "confirmation")


@pytest.mark.parametrize("button", ["confirm", "decline"])
def test_action_past_spend_cap_executes_without_model_call(monkeypatch, store, llm, button):
    from support_evals.service.agent import ACTION_DECLINED_TEXT, ACTION_DONE_TEXT
    c = _app(monkeypatch, store, SE_DAILY_USD_PER_CLIENT="0.0003")  # two scripted calls ($0.0004) cross it
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]
    card = _return_card(c, hdr, llm, cid)
    assert c.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr).status_code == 429
    n = len(llm.prompts)
    r = c.post(f"/v1/conversations/{cid}/actions/{card['action_id']}/{button}",
               headers={**hdr, "Idempotency-Key": "k"})
    assert r.status_code == 200 and len(llm.prompts) == n  # no model turn past the cap
    body = r.json()
    if button == "confirm":
        assert body["action"]["status"] == "executed" and len(store.refunds()) == 1
        assert body["replies"][-1]["content"] == ACTION_DONE_TEXT
    else:
        assert len(store.refunds()) == 0 and body["replies"][-1]["content"] == ACTION_DECLINED_TEXT


def test_confirm_and_decline_are_rate_limited(monkeypatch, store, llm):
    c = _app(monkeypatch, store, SE_RATE_BURST=3, SE_RATE_PER_MIN=1)
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]  # 1 token
    card = _return_card(c, hdr, llm, cid)  # 2 tokens
    assert c.post(f"/v1/conversations/{cid}/actions/act_none/decline", headers=hdr).status_code != 429  # 3
    n = len(llm.prompts)
    r = c.post(f"/v1/conversations/{cid}/actions/{card['action_id']}/confirm", headers={**hdr, "Idempotency-Key": "k"})
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert len(store.refunds()) == 0 and len(llm.prompts) == n  # refused before anything executes


# --- r3 codex: the seal covered the payload only, so a signed payload could be moved to another card ---------------
def test_seal_swap_between_cards_rejected(tools, store):
    from support_evals.service.tools import Conflict, Session

    from .conftest import A_ITEM2
    s = Session(principal=A, conversation_id="conv_seal")
    big = tools.propose(s, "return_delivered_order_items",
                        {"order_id": A_DELIVERED, "item_ids": [A_ITEM], "payment_method_id": A_PM})
    small = tools.propose(s, "return_delivered_order_items",
                          {"order_id": A_DELIVERED, "item_ids": [A_ITEM2], "payment_method_id": A_PM})
    c = store.conn()
    other = c.execute("SELECT payload, payload_hash FROM pending_actions WHERE action_id=?",
                      (small["action_id"],)).fetchone()
    c.execute("UPDATE pending_actions SET payload=?, payload_hash=? WHERE action_id=?",
              (other["payload"], other["payload_hash"], big["action_id"]))
    with pytest.raises(Conflict):
        tools.confirm(A, big["action_id"], "k1")
    c.execute("UPDATE pending_actions SET expires_at=expires_at+86400 WHERE action_id=?", (small["action_id"],))
    with pytest.raises(Conflict):  # stretching the expiry breaks the seal too
        tools.confirm(A, small["action_id"], "k2")
    assert store.refunds() == []


# --- r3 codex #3: spend checked once per message; abandoned calls never counted -----------------------------------
def test_codex3_spend_cap_checked_before_every_model_call(monkeypatch, store, llm):
    from support_evals.service.agent import SPEND_CAP_TEXT
    c = _app(monkeypatch, store, SE_DAILY_USD_PER_CLIENT="0.0003")  # 2 scripted calls ($0.0004) cross it
    hdr = {"X-Session-Token": sign(A)}
    cid = c.post("/v1/conversations", json={}, headers=hdr).json()["conversation_id"]
    # one message whose turn wants 4 model calls (3 reads, then a reply): it must stop after the 2nd
    llm.push(tool("get_user_details", user_id=A), tool("get_user_details", user_id=A),
             tool("get_user_details", user_id=A), say("done"))
    r = c.post(f"/v1/conversations/{cid}/messages", json={"text": "check my account"}, headers=hdr).json()
    assert len(llm.prompts) == 2 and r["replies"][-1]["content"] == SPEND_CAP_TEXT
    assert r["state"] != "handed_off"  # a budget stop is not an outage


def test_codex3_abandoned_call_cost_counts_toward_the_cap(client, hdr, llm, store, monkeypatch):
    eng = client.app.state.engine
    monkeypatch.setattr(eng, "turn_deadline_s", 0.2)
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    key = eng.conversation(cid)["client_key"]

    def slow(prompt):
        time.sleep(0.6)
        return say("too late")
    llm.push(slow)
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr())
    assert eng.client_spend_24h(key) == 0.0  # the customer was answered at the deadline
    for _ in range(40):
        if eng.client_spend_24h(key) > 0:
            break
        time.sleep(0.05)
    assert eng.client_spend_24h(key) == pytest.approx(0.0002)  # the late answer's cost is on the books
    names = [s["name"] for s in eng.trace(cid)["spans"]]
    assert "agent_step_abandoned" in names


# --- r3 codex #7: a lost response or a reload lost the card --------------------------------------------------------
def test_codex7_reload_redraws_card_and_lost_response_retry_has_one_effect(client, hdr, llm, store, monkeypatch):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"}, headers=hdr())  # response "lost"
    acts = client.get(f"/v1/conversations/{cid}", headers=hdr()).json()["actions"]
    assert len(acts) == 1 and acts[0]["status"] == "pending" and acts[0]["details"][0].startswith("Return:")
    url = f"/v1/conversations/{cid}/actions/{acts[0]['action_id']}/confirm"
    key = {**hdr(), "Idempotency-Key": f"{cid}:{acts[0]['action_id']}:confirm"}  # the widget's key for this card
    llm.push(say("Done."))
    client.post(url, headers=key)  # executed, but the response is "lost" too
    after = client.get(f"/v1/conversations/{cid}", headers=hdr()).json()["actions"][0]
    assert after["status"] == "executed" and after["result"]["refund_amount"] == pytest.approx(289.69)
    retry = client.post(url, headers=key).json()
    assert retry["action"]["replayed"] and len(store.refunds()) == 1


def test_codex7_expired_card_shows_expired(client, hdr, llm, store, monkeypatch):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"}, headers=hdr())
    from support_evals.service import tools as tools_mod
    later = time.time() + 86400  # the clock moves; the row is untouched (editing it would break its seal)
    monkeypatch.setattr(tools_mod.time, "time", lambda: later)
    assert client.get(f"/v1/conversations/{cid}", headers=hdr()).json()["actions"][0]["status"] == "expired"


def test_codex4_altered_card_is_not_redrawn(client, hdr, llm, store):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "return it"}, headers=hdr())
    store.conn().execute("UPDATE pending_actions SET summary='Return 1 item; refund $1.00'")  # display text edited
    a = client.get(f"/v1/conversations/{cid}", headers=hdr()).json()["actions"][0]
    assert a["status"] == "invalid" and a["summary"] == "" and a["details"] == []
    r = client.post(f"/v1/conversations/{cid}/actions/{a['action_id']}/confirm", headers={**hdr(), "Idempotency-Key": "k"})
    assert r.status_code == 409 and store.refunds() == []


def test_codex9_canaries_in_free_text_and_nested_fields_stay_out_of_telemetry(client, hdr, llm, store):
    canary_mail, canary_text = "canary.person@example.com", "CANARY-7731 lives at 12 Secret Lane"
    llm.push(tool("transfer_to_human_agents", summary=f"customer: {canary_mail}; intent: x; done: none; "
                                                       f"reason: {canary_text}"))
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "help"}, headers=hdr())
    from support_evals.service.agent import redact_args
    nested = redact_args({"order_id": "#W1", "extra": {"note": canary_text, "emails": [canary_mail]}})
    assert canary_text not in json.dumps(nested) and canary_mail not in json.dumps(nested)
    assert nested["order_id"] == "#W1"
    spans = json.dumps(client.get(f"/v1/conversations/{cid}/trace", headers=hdr()).json())
    otlp = json.dumps(client.get(f"/v1/conversations/{cid}/trace?format=otlp", headers=hdr()).json())
    for blob in (spans, otlp):
        assert canary_mail not in blob and "CANARY-7731" not in blob
