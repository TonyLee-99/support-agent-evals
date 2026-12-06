"""The trace export is valid OTLP (parsed by the official opentelemetry-proto schema) and follows the GenAI
semantic conventions for model calls and tool executions."""

import base64
import json

from google.protobuf import json_format
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from support_evals.llm.base import LLMError
from support_evals.service.agent import Engine
from support_evals.service.otel import to_otlp

from .conftest import A_DELIVERED, A_ITEM, A_PM, A, say, tool


def _export(store, llm):
    eng = Engine(store)
    cid = eng.create_conversation(A)
    llm.push(tool("get_order_details", order_id=A_DELIVERED), tool("calculate", expression="1/0"),
             tool("return_delivered_order_items", order_id=A_DELIVERED, item_ids=[A_ITEM], payment_method_id=A_PM),
             say("Please confirm."))
    card = next(r for r in eng.user_message(cid, "return it") if r["role"] == "confirmation")
    eng.action_event(cid, card["action_id"], True, "k")

    def down(prompt):
        raise LLMError("backend unavailable")

    llm.push(down)
    eng.user_message(cid, "and the other order?")
    return cid, to_otlp(eng.trace(cid), "v3")


def _hex_ids_to_proto_json(doc):
    """OTLP/JSON encodes trace and span ids as hex (an exception to the proto3 JSON mapping, which uses base64);
    convert them as an OTLP receiver does before handing the document to the generic protobuf parser."""
    d = json.loads(json.dumps(doc))
    for s in d["resourceSpans"][0]["scopeSpans"][0]["spans"]:
        for k in ("traceId", "spanId", "parentSpanId"):
            if k in s:
                assert all(c in "0123456789abcdef" for c in s[k])
                s[k] = base64.b64encode(bytes.fromhex(s[k])).decode()
    return d


def test_export_parses_as_otlp(store, llm):
    _, doc = _export(store, llm)
    req = json_format.Parse(json.dumps(_hex_ids_to_proto_json(doc)), ExportTraceServiceRequest())  # strict schema
    spans = req.resource_spans[0].scope_spans[0].spans
    assert len(spans) == len(doc["resourceSpans"][0]["scopeSpans"][0]["spans"])
    ids = {s.span_id for s in spans}
    roots = [s for s in spans if not s.parent_span_id]
    assert len(roots) == 2  # one invoke_agent root per customer turn
    for s in spans:
        assert len(s.trace_id) == 16 and len(s.span_id) == 8
        assert not s.parent_span_id or s.parent_span_id in ids
        assert 0 < s.start_time_unix_nano <= s.end_time_unix_nano


def _attrs(s):
    return {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}


def test_genai_semantic_conventions(store, llm):
    cid, doc = _export(store, llm)
    spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    chats = [s for s in spans if s["name"].startswith("chat ")]
    tools_ = [s for s in spans if s["name"].startswith("execute_tool ")]
    root = next(s for s in spans if "parentSpanId" not in s)
    assert _attrs(root)["gen_ai.operation.name"] == "invoke_agent" and _attrs(root)["gen_ai.agent.version"] == "v3"
    ok_chat = _attrs(chats[0])
    assert ok_chat["gen_ai.operation.name"] == "chat" and ok_chat["gen_ai.provider.name"] == "anthropic"
    assert ok_chat["gen_ai.request.model"] == "claude-haiku-5-5" and ok_chat["gen_ai.usage.input_tokens"] == "1200"
    assert ok_chat["gen_ai.conversation.id"] == cid and chats[0]["kind"] == 3  # CLIENT
    assert {_attrs(t)["gen_ai.tool.name"] for t in tools_} >= {"get_order_details", "calculate", "confirm"}
    bad_tool = next(t for t in tools_ if _attrs(t)["gen_ai.tool.name"] == "calculate")
    assert bad_tool["status"]["code"] == 2 and "error.type" in _attrs(bad_tool)
    failed_chat = chats[-1]
    assert failed_chat["status"]["code"] == 2 and _attrs(failed_chat)["error.type"] == "llm_unavailable"


def test_trace_endpoint_otlp_format(client, hdr, llm):
    cid = client.post("/v1/conversations", json={}, headers=hdr()).json()["conversation_id"]
    client.post(f"/v1/conversations/{cid}/messages", json={"text": "hi"}, headers=hdr())
    doc = client.get(f"/v1/conversations/{cid}/trace?format=otlp", headers=hdr()).json()
    assert doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert client.get(f"/v1/conversations/{cid}/trace?format=otlp").status_code in (401, 404)


def test_root_span_carries_child_error(store, llm):
    """A turn whose model call failed must not look healthy at the root (it was always UNSET)."""
    _, doc = _export(store, llm)
    spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    roots = sorted((s for s in spans if "parentSpanId" not in s), key=lambda s: _attrs(s)["support.turn"])
    assert roots[-1]["status"]["code"] == 2  # turn 2: llm_unavailable
