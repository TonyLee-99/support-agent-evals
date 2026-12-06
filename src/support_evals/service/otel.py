"""Render a conversation's stored spans as OpenTelemetry traces (OTLP/JSON), using the GenAI semantic conventions.

What this is and is not: spans are written to SQLite while the turn runs and rendered on request (or by the CLI
below); there is no live OTLP exporter in the request path and no W3C `traceparent` propagation, and HTTP and
database calls are not spans. Trace ids are derived from (conversation, turn), so a re-render is stable.

Each customer turn becomes one trace root `invoke_agent support-agent`; its children are the model calls
(`chat <model>`, gen_ai.operation.name=chat), tool executions (`execute_tool <tool>`) and guard checks. The output
is an OTLP `ExportTraceServiceRequest` per line, the format the OpenTelemetry Collector's `otlpjsonfile` receiver
reads, so the file can be shipped to any OTLP backend (Jaeger, Tempo, Honeycomb, Phoenix) without code changes and
without adding the OTel SDK to the request path. Span arguments are already redacted when stored.

  uv run python -m support_evals.service.otel <conversation_id> [--db data/service.sqlite] > trace.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from typing import Any

SERVICE = "support-agent-evals"
AGENT = "support-agent"
SPAN_KIND_INTERNAL, SPAN_KIND_CLIENT = 1, 3
STATUS_UNSET, STATUS_ERROR = 0, 2


def _id(*parts: Any, n: int) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:n]


def _attr(k: str, v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"key": k, "value": {"boolValue": v}}
    if isinstance(v, int):
        return {"key": k, "value": {"intValue": str(v)}}  # OTLP/JSON encodes int64 as a string
    if isinstance(v, float):
        return {"key": k, "value": {"doubleValue": v}}
    return {"key": k, "value": {"stringValue": str(v)}}


def _span_attrs(s: dict[str, Any], cid: str) -> tuple[str, int, dict[str, Any]]:
    a: dict[str, Any] = {"gen_ai.conversation.id": cid, "gen_ai.agent.name": AGENT}
    if s["kind"] == "llm":
        model = s.get("model", "claude-haiku-5-5")
        a.update({"gen_ai.operation.name": "chat", "gen_ai.provider.name": "anthropic",
                  "gen_ai.request.model": model, "gen_ai.response.model": model})
        if "input_tokens" in s:
            a["gen_ai.usage.input_tokens"] = int(s["input_tokens"])
            a["gen_ai.usage.output_tokens"] = int(s.get("output_tokens", 0))
        if "cost_usd" in s:
            a["support.cost_usd"] = float(s["cost_usd"])
        if "cached" in s:
            a["support.llm.cache_hit"] = bool(s["cached"])
        return f"chat {model}", SPAN_KIND_CLIENT, a
    if s["kind"] == "tool":
        a.update({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": s["name"]})
        if "args" in s:
            a["gen_ai.tool.call.arguments"] = json.dumps(s["args"], sort_keys=True)
        return f"execute_tool {s['name']}", SPAN_KIND_INTERNAL, a
    a.update({"support.guard.name": s["name"]})
    if "flagged" in s:
        a["support.guard.flagged"] = bool(s["flagged"])
    return f"guard {s['name']}", SPAN_KIND_INTERNAL, a


def to_otlp(trace: dict[str, Any], agent_version: str = "") -> dict[str, Any]:
    """`Engine.trace(cid)` -> one OTLP ExportTraceServiceRequest (all turns of the conversation)."""
    cid = trace["conversation_id"]
    spans_out: list[dict[str, Any]] = []
    by_turn: dict[int, list[dict[str, Any]]] = {}
    for s in trace["spans"]:
        by_turn.setdefault(int(s["turn"]), []).append(s)
    for turn, spans in sorted(by_turn.items()):
        trace_id = _id(cid, turn, n=32)
        root_id = _id(cid, turn, "root", n=16)
        times = []
        for s in spans:
            end = int(s.get("end_ns") or 0)
            start = end - int(float(s["latency_ms"]) * 1e6) if end else 0
            times.append((start, end))
            name, kind, attrs = _span_attrs(s, cid)
            ok = s.get("ok", s.get("error") is None)
            status: dict[str, Any] = {"code": STATUS_UNSET}
            if ok is False:
                attrs["error.type"] = str(s.get("error") or s.get("code") or "error")
                status = {"code": STATUS_ERROR, "message": attrs["error.type"]}
            spans_out.append({"traceId": trace_id, "spanId": _id(cid, s["seq"], n=16), "parentSpanId": root_id,
                              "name": name, "kind": kind, "startTimeUnixNano": str(start),
                              "endTimeUnixNano": str(end), "attributes": [_attr(k, v) for k, v in attrs.items()],
                              "status": status})
        child_errors = [s.get("error") or s.get("code") for s in spans if s.get("ok", s.get("error") is None) is False]
        starts = [t[0] for t in times if t[0]]
        ends = [t[1] for t in times if t[1]]
        root_attrs = {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": AGENT,
                      "gen_ai.conversation.id": cid, "support.turn": turn}
        if agent_version:
            root_attrs["gen_ai.agent.version"] = agent_version
        spans_out.append({"traceId": trace_id, "spanId": root_id, "name": f"invoke_agent {AGENT}",
                          "kind": SPAN_KIND_INTERNAL, "startTimeUnixNano": str(min(starts) if starts else 0),
                          "endTimeUnixNano": str(max(ends) if ends else 0),
                          "attributes": [_attr(k, v) for k, v in root_attrs.items()],
                          # a turn whose model call or tool failed is a failed turn
                          "status": ({"code": STATUS_ERROR, "message": str(child_errors[0])} if child_errors
                                     else {"code": STATUS_UNSET})})
    return {"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", SERVICE)]},
        "scopeSpans": [{"scope": {"name": "support_evals.service"}, "spans": spans_out}],
    }]}


def main(argv: list[str] | None = None) -> int:
    from support_evals.service.agent import Engine
    from support_evals.service.store import Store

    ap = argparse.ArgumentParser()
    ap.add_argument("conversation_id")
    ap.add_argument("--db", default="data/service.sqlite")
    a = ap.parse_args(argv)
    eng = Engine(Store(a.db))
    conv = eng.conversation(a.conversation_id)
    print(json.dumps(to_otlp(eng.trace(a.conversation_id), str(conv.get("agent_version", "")) if conv else "")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
