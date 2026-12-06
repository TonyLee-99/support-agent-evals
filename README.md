# support-agent-evals

[![ci](https://github.com/TonyLee-99/support-agent-evals/actions/workflows/ci.yml/badge.svg)](https://github.com/TonyLee-99/support-agent-evals/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**A returns-and-exchanges support agent on tau2-bench retail, an evaluation harness that sizes every comparison
before it runs (and so retracted this project's own +15-pt win), and a chat service whose write path is enforced
in code: no double refunds, no action on another customer's order, no write without a confirmed card.**

![dashboard](docs/img/dashboard.png)

## Results at a glance

| question | design | paired pass^1 diff [95% CI] | reading |
|---|---|---|---|
| Does the policy agent (checklist + guards) beat tau2's default agent? Pilot | 10 test tasks x 2 | +15 pts, CI [0, +30] | sign test p = 0.25; the same agent against itself moves up to 12.8 pts. **Retracted** |
| Same, full test split (round 2) | 40 test tasks x 3 | -2.1 pts, CI [-8.3, +4.2] | **no lift**; this design detects +11.5 pts at 80% power |
| Revised policy agent, before a native-tool test run (round 3, $0 dev gate) | 40 dev tasks x 2, CLI | +1.3 pts, CI [-8.8, +11.3] | **NO-GO**, no test run |
| Can the harness see a stronger model? Does a code-level write guard help? (round 4) | 40 dev x 2-3; 74 held-out x 1 | preregistered, not run yet | MDE 15 pts each ([PREREG](docs/PREREG_round4.md)) |

Customers are simulated (tau2's LLM user simulator); agent, simulator and grader are all `claude-haiku-5-5`, so
scores are not leaderboard-comparable. Every number in this README is read from `results/*.json` by
`tests/test_readme_numbers.py`. Full write-up: [docs/EVAL.md](docs/EVAL.md).

## What the service guarantees, and the test that attacks it

| attack | defence | test |
|---|---|---|
| 32 concurrent confirms of one refund | `UNIQUE(order_id, item_id)` + one `BEGIN IMMEDIATE` transaction | `test_32_concurrent_refunds_same_item_exactly_one` |
| model acts on another customer's order | ownership from the signed session, never from the model | `test_cannot_write_other_customers_order`, `test_model_claiming_other_user_gets_tool_error` |
| write without consent | write tools only create a card; money moves on the customer's click | `test_write_tool_creates_card_not_effect` |
| card edited in the database before confirm | payload sealed with a server HMAC | `test_payload_tamper_detected` |
| price changes between card and click | per-item price difference re-checked at confirm | `test_exchange_price_change_after_card_conflicts` |
| card confirmed from another conversation, or after escalation | card bound to its conversation; escalation cancels the rest | `test_confirm_in_other_conversation_rejected`, `test_escalation_cancels_other_cards` |
| double submit / two tabs | one turn per conversation, 409 for the loser | `test_concurrent_messages_one_turn_wins` |
| malformed tool arguments, tool crash | schema validation; every call gets a result | `test_tool_args_never_500`, `test_unexpected_tool_exception_is_contained` |
| model down or slow | per-turn deadline -> fixed reply + human handoff; confirm result survives | `test_llm_error_hands_off`, `test_turn_deadline`, `test_confirm_result_survives_llm_failure` |
| guest reads someone else's chat or card details | guest token per conversation; guest reads redacted | `test_guest_conversation_needs_guest_token`, `test_guest_reads_redacted` |
| prompt injection in a tool result | quarantined, role markers escaped, traced | `test_tool_output_injection_is_quarantined_and_traced`, `test_forged_tool_result_marker_escaped` |
| deployed with dev secrets | startup refuses outside `SE_ENV=demo` | `test_prod_refuses_default_secrets` |
| bad incident in progress | kill switch endpoint, audited, no restart | `test_kill_switch_flips_at_runtime` |

All in `tests/service/` (deterministic, real threads, no model calls).

**Start here:** [EVAL.md](docs/EVAL.md) (methods and every number) ·
[PREREG_round4.md](docs/PREREG_round4.md) (the next experiments, written before running) ·
[INCIDENTS.md](docs/INCIDENTS.md) (what broke and why) · [RUNBOOK.md](docs/RUNBOOK.md) (run, operate, trace) ·
[bench/agents.py](src/support_evals/bench/agents.py) (the guards) · [service/tools.py](src/support_evals/service/tools.py) (the write path)

## Architecture

```mermaid
flowchart LR
  subgraph tau2[tau2-bench retail - pinned, files byte-identical]
    T[tasks + policy + tools + evaluator] --> O[orchestrator]
    U[user simulator] --> O
  end
  O -- litellm.completion --> P[CustomLLM provider claudecli/*]
  A[policy_agent / guarded_llm_agent] --> O
  P --> L{LLMClient}
  L --> C[claude -p CLI]
  L --> API[Anthropic API, budget reserved per call]
  L --> R[replay cache]
  W[TS widget] --> S[FastAPI service]
  S --> E[agent engine: turn lock, deadline] --> L
  S --> X[(SQLite: orders, refunds UNIQUE, idempotency, sealed cards, tickets, spans, ops audit)]
  S --> H[handoff queue]
  S --> TR[spans -> OTLP GenAI traces]
  TR --> F[flywheel: label -> cluster -> regression cases -> CI gate]
  F --> D[static dashboard]
```

Design: [docs/DESIGN.md](docs/DESIGN.md). Decisions: [docs/decisions/](docs/decisions/).

## Run it (offline, no API key)
```
make init          # pinned tau2 checkout, uv sync, widget deps
make check         # lint, types, tests, widget, regression gate, tau2 integrity, summaries recomputed from raw runs
docker compose up  # service + widget on http://localhost:8000/widget (demo mode, replay backend)
make trace-demo    # one conversation through the real stack -> OTLP/JSON trace in results/traces/
```
Live paths: `make tau2 N=10 K=2`, `make dev`, `make scenarios`, `make flywheel`, `make regress`,
`make round4-e1`, `make round4-e3`. See [docs/EVAL.md](docs/EVAL.md) section 8 for CI width and how to scale.

## Results in detail

### tau2-bench retail (all 40 tasks of the official test split, k=3)
| agent | pass^1 [95% CI] | pass^2 [95% CI] | pass^3 [95% CI] | DB-only pass^1 |
|---|---|---|---|---|
| baseline: tau2 `llm_agent` (default prompt) | 82.5% [73.3, 91.7] | 74.2% [61.7, 86.7] | 69.2% [53.9, 82.1] | 83.3% |
| policy_agent (checklist + guards) | 80.4% [71.2, 89.2] | 70.8% [58.3, 82.5] | 66.7% [51.3, 82.1] | 81.3% |

pass^1 80.4% vs 82.5%: paired -2.1 pts, CI [-8.3, +4.2], 6 tasks better, 7 worse, 27 same (pass^3: -5.3 pts,
CI [-18.4, +10.5]) (`results/tau2_test_summary.json`). 238 of 240 simulations kept; the two lost ones were
malformed agent tool calls (INC-9), and scoring them as failures gives -1.7 pts, CI [-8.3, +5.0].

**How the +15 got retracted.** The preregistered 10-task x 2 pilot gave +15 pts, CI [0, +30]: 3 tasks better,
0 worse, exact sign test p = 0.25. Those 20 simulations per agent are inside the 40-task run unchanged; the other
30 tasks favour the baseline. The same agent compared with itself across trials (A/A) moves by up to 12.8 pts on
40 tasks, and by 15 pts or more on 28% of random 10-task subsets (`results/power.json`). The pilot was noise.
Since then every comparison is sized first (MDE at 80% power) and the decision rule is written down before it runs.

**What the confirmation gate actually did.** It fired 34 times in 22 of 119 policy-agent simulations, and each
time the customer's last message contained a yes (the fixed rule reads 33 of the 34 as consent): 16 were the negation regex misreading words like "change" or "instead",
18 were second writes approved together with the first (`results/confirm_gate_reanalysis.json`). It made
customers confirm twice; it caught no unconsented write. The fix binds consent to the order listed in the message
the customer answered; replaying the new write guard over 80 recorded dev simulations shows it would block 0 of the
11 wrong writes, because those were wrong choices the customer approved
(`results/round4/guard_replay_llm_agent_devplus_k2.json`). Round 4 measures whether it costs successes.

> **Threats to validity**
> - **Tool-calling interface.** Tools are called through a JSON `respond` wrapper. In the 40 x 3 API run the
>   adapter retried 59 invalid agent outputs and mapped 5 agent and 52 simulator replies that skipped the wrapper
>   (`results/interface_summary.json`). Scores are specific to this interface.
> - **Dev on the CLI, test on the API.** Tuning ran through `claude -p`, testing through the API; the CLI has its
>   own failure modes (INC-8). Round 4 keeps both arms on one interface.
> - **One model plays every role**, agent, customer, NL grader and scenario judge.

### Own scenarios on the service stack (20 of 100: 10 self-written + 10 written blind by ChatGPT; 11 holdout)
| run | deterministic checks | LLM judge pass | note |
|---|---|---|---|
| scen_baseline_20 | 90% | 35% | tau2 default prompt on the service |
| scen_v1_20 | 90% | 40% | checklist + service rules |
| scen_v2_20 | 95% | 75% | v1 + prompt lessons from dev failures (rejected by the gate) |
| scen_v3_20 | 100% | 80% | v1 + fix for the CLI adapter bug INC-8 (shipped) |

Most of the judge gain is the fix for this project's own adapter bug. Holdout only (n=11), v1 -> v3: 5 -> 8 judge
passes, 3 better, 0 worse, exact McNemar p = 0.25. Only 2 of the 20 conversations carry a data-leak check (0/2
failed); `results/scenarios_summary.json`.

### Flywheel and CI gate
22 labelled dev failures; the largest embedding cluster (16: 13 scenario + 3 tau2) is "invented tool outages",
traced to the CLI adapter ([INC-8](docs/INCIDENTS.md)). Regression suite: 17 service cases, 3 fresh draws each,
a case passes only if all 3 do. Case pass rate v1: 0.71, v2: 0.65, v3: 0.94, broken agent: 0.53; per draw 0.88,
0.76, 0.98, 0.80 (`results/regression/summary.json`). The gate ships v3 and blocks v1, v2 and the broken agent.
It goes stale when the prompt, the model, the rendered requests or the parser change. The cases are in-sample
(mined from the failures v3 fixes) and 11 of 17 are phrase-absence checks: it catches known failure shapes only.

### Judge calibration (n=40: every baseline and v1 scenario conversation)
Judge vs each of two model graders (a fresh Claude grader and ChatGPT): 90% agreement (CI 80-98%), kappa 0.79
(CI 0.56-0.95); the graders agree 100% with each other, which more likely reflects shared model judgement than
ground truth. No human labels yet (`results/judge_calibration.json`).

### Cost
Anthropic API (Haiku 5.5), all rounds: 5,665 calls, $2.59 list price including discarded runs, from the committed
per-call log (`results/ledger_summary.json`). Subscription CLI: 3,318 live calls in tau2 runs, not billed.

## Simulated vs real
- **Real:** tau2-bench tasks, policy, tools and evaluator; every LLM call and score in `results/`; the service and
  its tests; the ChatGPT-written scenarios; API spend in the call log.
- **Simulated:** customers (LLM user simulators), store data (tau2's synthetic retail DB), the discovery interview
  ([docs/DISCOVERY.md](docs/DISCOVERY.md), labelled Simulated), the demo login, and the model replies in the
  widget screenshot and `make trace-demo` (scripted so they are reproducible; tools, store and spans are real).

## Limitations
- No measured lift on tau2 for the guards; at n=40 the harness cannot resolve differences below ~11.5 pts
  (round 2) or ~15 pts (round 4 designs).
- Round 4 (positive control and write guard) is preregistered but not run.
- Scenario, judge and regression numbers rest on 11-40 items each; read the CIs.
- Same model family everywhere; no human labels; tool calling emulated over JSON.
- The service is single-instance SQLite; the Postgres least-privilege plan is in [docs/ROLLOUT.md](docs/ROLLOUT.md).

## From demo to production
Postgres with per-path roles, real SSO instead of the demo login, an ops UI for the handoff queue, OTLP export to
the team's tracing backend, a weekly graded shadow sample, and the staged rollout in
[docs/ROLLOUT.md](docs/ROLLOUT.md) (shadow -> 5% -> 25% -> GA with guardrails and the kill switch).
