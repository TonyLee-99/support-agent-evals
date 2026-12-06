# Runbook

## Run locally
```
docker compose up                                   # service + widget, SE_ENV=demo, replay backend, no key needed
open http://localhost:8000/widget                   # ?debug adds the trace button

# or without Docker:
make init                      # tau2 at pinned commit, uv sync, widget deps
SE_ENV=demo SE_DB=data/service.sqlite uv run uvicorn --factory support_evals.service.app:create_app --port 8000
```
Configuration is validated at startup (`service/config.py`); the process exits instead of serving with unsafe
settings. `SE_ENV=demo` is the only mode with built-in dev secrets and the demo login. Any other value (default
`prod`) requires `SE_SESSION_SECRET` (>= 32 random chars), `SE_OPS_TOKEN` (>= 16), `SE_DEMO_LOGIN` unset, a real
model backend (`SE_LLM_BACKEND=anthropic`; `claude_cli` is refused for serving) and explicit `SE_CORS_ORIGINS`.
Session tokens expire after `SE_SESSION_TTL_S` (default 8 h). `SE_TURN_DEADLINE_S` (default 30) bounds one
customer turn: at the deadline the customer gets the human-handoff reply and the conversation is queued.
Probes: `/healthz` (process up), `/readyz` (database schema and model backend configured; 503 otherwise).

## Deploy / rollback
Single container, one SQLite file on a volume (move to Postgres before multi-instance). Deploy = new image +
`make check` in CI. Rollback = previous image; the schema is additive (`CREATE TABLE IF NOT EXISTS`). Agent prompt
versions are code: rolling back the image rolls back the prompt; `agent_version` is stored per conversation.

## Alerts and first response
| alert | first check | action |
|---|---|---|
| server-blocked writes spike | `GET /v1/conversations/{id}/trace` for recent chats; look for `guard` spans | if injection campaign: kill switch (below); add scenarios |
| handoff rate spike | handoff tickets `reason` field (`llm_timeout`, `llm_unavailable`, limits) | provider outage -> wait/handoffs absorb it; prompt regression -> roll back the image |
| LLM errors / latency | `llm` spans with `error` and `latency_ms`; provider status | already degraded safely: the turn hands off with a fixed reply at the deadline |
| 409 rate on messages | client double submits (one turn per conversation) | expected at low rates; a spike means a widget retry loop |
| budget ledger near cap | `results/ledger_summary.json`, `~/.agent-budget/anthropic_ledger.jsonl` | API backend refuses at cap and falls back |

## Kill switch (all writes, without a restart)
```
curl -X POST localhost:8000/v1/ops/writes -H "X-Ops-Token: $SE_OPS_TOKEN" -H "X-Ops-Actor: <your name>" \
     -H 'content-type: application/json' -d '{"enabled": false, "reason": "injection campaign"}'
```
Takes effect on the next request, including cards already on screen (confirm returns 409, nothing is written);
the agent tells the customer changes are paused and offers a human. Every flip is in the `ops_audit` table.
`SE_WRITES_ENABLED=0` in the environment is a second, deploy-time switch; writes need both to be on.

## Traces
`GET /v1/conversations/{id}/trace?format=otlp` returns the conversation as OTLP/JSON with the OpenTelemetry GenAI
semantic conventions (`invoke_agent` per turn, `chat <model>` with token usage, `execute_tool <tool>`, errors as
span status). `make trace-demo` writes an example to `results/traces/demo_otlp.jsonl`. Tool arguments in spans
are redacted (emails, card numbers and similar are hashed) before they are stored.

## Recovery
- Crash mid-confirmation: the confirm transaction is atomic; the client retries with the same Idempotency-Key and
  gets the stored response (tested: `test_crash_before_commit_rolls_back_and_retry_succeeds`).
- Stuck pending actions expire after 15 minutes; the customer must re-confirm a fresh proposal.

## Eval operations
- Re-run regression gate after any prompt change: `make regress && make gate`.
- Benchmark at a different size: `make tau2 N=40 K=4` (cost scales ~linearly; ~$0.01 per simulation on Haiku API).
- Rate limit on the CLI: runners stop and record `discarded` sims; re-run the same command to resume.
