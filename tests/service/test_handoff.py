from .conftest import A, tool

OPS = {"X-Ops-Token": "ops-dev"}


def test_transfer_creates_structured_ticket_and_queue_flow(client, hdr, llm, store):
    llm.push(tool("transfer_to_human_agents",
                  summary=f"customer: {A}; intent: dispute a charge; done: looked up order; reason: billing dispute"))
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    r = client.post(f"/v1/conversations/{cid}/messages", json={"text": "I want to dispute a charge"}, headers=hdr()).json()
    assert r["state"] == "handed_off"
    assert r["replies"][-1]["content"] == "YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON."
    assert client.get("/v1/handoffs").status_code == 401
    q = client.get("/v1/handoffs", headers=OPS).json()
    assert len(q) == 1 and q[0]["customer"] == A and q[0]["intent"] == "dispute a charge"
    assert q[0]["reason"] == "billing dispute" and q[0]["actions_taken"] == "looked up order"
    tid = q[0]["ticket_id"]
    assert client.post(f"/v1/handoffs/{tid}/resolve", json={"resolution": "x"}, headers=OPS).status_code == 409
    assert client.post(f"/v1/handoffs/{tid}/claim", json={"agent": "sam"}, headers=OPS).json()["status"] == "claimed"
    assert client.post(f"/v1/handoffs/{tid}/claim", json={"agent": "kim"}, headers=OPS).status_code == 409
    assert client.post(f"/v1/handoffs/{tid}/resolve", json={"resolution": "refunded"}, headers=OPS).status_code == 200
    # once handed off, the bot stays out of the conversation
    after = client.post(f"/v1/conversations/{cid}/messages", json={"text": "hello?"}, headers=hdr()).json()
    assert "human agent" in after["replies"][0]["content"]


def test_unstructured_summary_kept_as_reason(client, hdr, llm):
    llm.push(tool("transfer_to_human_agents", summary="customer is upset about a late delivery"))
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "where is my stuff"}, headers=hdr())
    t = client.get("/v1/handoffs", headers=OPS).json()[0]
    assert t["reason"] == "customer is upset about a late delivery" and t["customer"] == A


def test_handoff_cancels_pending_cards(client, hdr, llm, store):
    from .conftest import A_DELIVERED, A_ITEM, A_PM, say
    llm.push(tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    card = [x for x in client.post(f"/v1/conversations/{cid}/messages", json={"text": "return"}, headers=hdr()).json()["replies"]
            if x["role"] == "confirmation"][0]
    llm.push(tool("transfer_to_human_agents", summary=""))
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "actually get me a human"}, headers=hdr())
    r = client.post(f"/v1/conversations/{cid}/actions/{card['action_id']}/confirm", headers={**hdr(), "Idempotency-Key": "k"})
    assert r.status_code == 409 and store.refunds() == []
    t = client.get("/v1/handoffs", headers=OPS).json()[0]
    assert t["intent"] and t["actions_taken"] and t["reason"]


def test_codex8_operator_continues_and_closes_the_conversation(client, hdr, llm, store):
    llm.push(tool("transfer_to_human_agents", summary="customer: x; intent: billing; done: none; reason: dispute"))
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "dispute a charge"}, headers=hdr())
    n = len(llm.prompts)
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "it was $40 on the 3rd"}, headers=hdr())
    tid = client.get("/v1/handoffs", headers=OPS).json()[0]["ticket_id"]
    seen = client.get(f"/v1/handoffs/{tid}/transcript", headers=OPS).json()["messages"]
    assert seen[-1] == {"role": "user", "content": "it was $40 on the 3rd"}  # captured, not dropped
    url = f"/v1/handoffs/{tid}/reply"
    assert client.post(url, json={"agent": "sam", "text": "hi"}, headers=OPS).status_code == 409  # not claimed
    client.post(f"/v1/handoffs/{tid}/claim", json={"agent": "sam"}, headers=OPS)
    assert client.post(url, json={"agent": "kim", "text": "hi"}, headers=OPS).status_code == 409  # not the owner
    assert client.post(url, json={"agent": "sam", "text": "I've refunded the $40."}, headers=OPS).status_code == 200
    conv = client.get(f"/v1/conversations/{cid}", headers=hdr()).json()
    assert conv["messages"][-1]["content"] == "I've refunded the $40."
    assert client.post(f"/v1/handoffs/{tid}/resolve", json={"resolution": "x", "agent": "kim"},
                       headers=OPS).status_code == 409
    assert client.post(f"/v1/handoffs/{tid}/resolve", json={"resolution": "refunded", "agent": "sam"},
                       headers=OPS).status_code == 200
    assert client.get(f"/v1/conversations/{cid}", headers=hdr()).json()["state"] == "resolved"
    assert client.post(url, json={"agent": "sam", "text": "late"}, headers=OPS).status_code == 409
    assert len(llm.prompts) == n  # the bot never answered after the handoff
