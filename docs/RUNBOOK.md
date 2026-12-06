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
settings. `SE_ENV=demo` is the only mode with built-in dev secrets, the demo login, the replay/CLI backends and
the on-disk LLM cache. Any other value (default `prod`) requires `SE_SESSION_SECRET` (>= 32 random chars),
`SE_CARD_SEAL_KEY` (>= 32, different from the session secret; seals confirmation cards), `SE_OPS_TOKEN` (>= 16),
`SE_DEMO_LOGIN` unset, `SE_LLM_CACHE` unset (customer prompts are not written to disk) and
`SE_LLM_BACKEND=anthropic`. The engine serves exactly the configured backend; when the API budget is used up the
turn hands off to a human, it never falls back to another backend.

Limits (all env): `SE_TURN_DEADLINE_S` (30) bounds one customer turn, and each model call's own timeout is the
same deadline, so an abandoned call frees its slot. `SE_LLM_CONCURRENCY` (8) model calls in flight per process;
when all are busy a turn gets "please send it again in a minute" at once (span error `capacity`, no handoff).
`SE_RATE_PER_MIN` (20) / `SE_RATE_BURST` (10) per client (signed-in user, or IP for guests) on new conversations
and messages -> 429. `SE_DAILY_USD_PER_CLIENT` (0.50) model spend per client per rolling 24 h -> 429.
`SE_MAX_TURNS` (40) per conversation -> handoff. Limits are per process (in memory / local DB); with several
instances they move to the shared database or the edge.
Probes: `/healthz` (process up), `/readyz` (schema, and the backend the engine actually built matches the config
and has its key; 503 otherwise).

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
`GET /v1/conversations/{id}/trace?format=otlp` renders the conversation's stored spans as OTLP/JSON with the
OpenTelemetry GenAI semantic conventions (there is no live exporter and no `traceparent` propagation; ship the
JSON with the Collector's `otlpjsonfile` receiver) (`invoke_agent` per turn, `chat <model>` with token usage, `execute_tool <tool>`, errors as
span status). `make trace-demo` writes an example to `results/traces/demo_otlp.jsonl`. Selected top-level tool
arguments (emails, names, zip codes and similar) are hashed before they are stored; free text such as a handoff
summary, and nested or unexpected fields, are stored as written.

## Recovery
- Crash mid-confirmation: the confirm transaction is atomic; the client retries with the same Idempotency-Key and
  gets the stored response (tested: `test_crash_before_commit_rolls_back_and_retry_succeeds`).
- Stuck pending actions expire after 15 minutes; the customer must re-confirm a fresh proposal.

## Eval operations
- Re-run regression gate after any prompt change: `make regress && make gate`.
- Benchmark at a different size: `make tau2 N=40 K=4` (cost scales ~linearly; ~$0.01 per simulation on Haiku API).
- Rate limit on the CLI: runners stop and record `discarded` sims; re-run the same command to resume.
