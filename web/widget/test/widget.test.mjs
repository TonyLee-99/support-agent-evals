import assert from "node:assert/strict";
import { test } from "node:test";
import { Api, ApiError, cardClass, errorText, idempotencyKey, restoredCards, summarizeTrace } from "../dist/widget.mjs";

test("idempotency key is stable per action (double click reuses it)", () => {
  assert.equal(idempotencyKey("conv_1", "act_9"), idempotencyKey("conv_1", "act_9"));
  assert.notEqual(idempotencyKey("conv_1", "act_9"), idempotencyKey("conv_1", "act_8"));
});

test("trace summary shows latency, tokens and cost", () => {
  const s = summarizeTrace({ spans: [], totals: { llm_calls: 3, llm_ms: 4200, tool_calls: 2, tool_ms: 12,
    input_tokens: 9000, output_tokens: 300, cost_usd: 0.00123, guard_flags: 1 } });
  assert.match(s, /3 LLM calls · 4\.2 s model · 2 tools · 12 ms tools · 9300 tokens · \$0\.0012 · 1 guard flags/);
});

test("api sends session token and idempotency key headers", async () => {
  const seen = [];
  globalThis.fetch = async (url, init) => { seen.push({ url, init }); return { ok: true, json: async () => ({ replies: [], state: "open" }) }; };
  const api = new Api("http://x");
  api.token = "u.sig";
  await api.act("c1", "a1", true, "c1:a1:confirm");
  assert.equal(seen[0].url, "http://x/v1/conversations/c1/actions/a1/confirm");
  assert.equal(seen[0].init.headers["X-Session-Token"], "u.sig");
  assert.equal(seen[0].init.headers["Idempotency-Key"], "c1:a1:confirm");
});

test("server errors are shown as plain words, never the raw body", async () => {
  globalThis.fetch = async () => ({ ok: false, status: 500, text: async () => "Traceback: sqlite3.IntegrityError" });
  const api = new Api("http://x");
  let err;
  try { await api.send("c1", "hi"); } catch (e) { err = e; }
  assert.ok(err instanceof ApiError && err.status === 500);
  assert.doesNotMatch(errorText(err), /Traceback|sqlite/);
  assert.match(errorText(new ApiError(409)), /try again/);
  assert.match(errorText(new ApiError(401)), /sign in/);
});

test("guest token from conversation creation is sent on later requests", async () => {
  const seen = [];
  globalThis.fetch = async (url, init) => {
    seen.push(init.headers);
    return { ok: true, json: async () => ({ conversation_id: "c1", messages: [], guest_token: "guest:c1|1.mac" }) };
  };
  const api = new Api("http://x");
  await api.start();
  await api.send("c1", "hi");
  assert.equal(seen[1]["X-Guest-Token"], "guest:c1|1.mac");
  assert.equal(seen[1]["X-Session-Token"], undefined);
});

test("escalated confirmation gets its own card style", () => {
  assert.equal(cardClass(true, "executed"), "sw-card-done");
  assert.equal(cardClass(true, "escalated"), "sw-card-escalated");
  assert.equal(cardClass(false, undefined), "sw-card-declined");
});

test("codex7: after a reload only pending cards get buttons", () => {
  const r = restoredCards([
    { action_id: "a1", summary: "Return 1 item", status: "pending" },
    { action_id: "a2", summary: "Return 1 item", status: "executed" },
    { action_id: "a3", summary: "Cancel", status: "expired" },
  ]);
  assert.deepEqual(r.map((x) => x.done), [undefined, "sw-card-done", "sw-card-declined"]);
  assert.equal(r[0].reply.action_id, "a1");
  assert.equal(idempotencyKey("c1", "a1"), "c1:a1:confirm"); // same key as before the reload: no second effect
});
