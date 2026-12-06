# support-agent-evals

[![ci](https://github.com/TonyLee-99/support-agent-evals/actions/workflows/ci.yml/badge.svg)](https://github.com/TonyLee-99/support-agent-evals/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**In plain words:** I built a customer-support agent for returns and exchanges, tried to make it better, and
measured it on a public benchmark (tau2-bench retail). An early test said +15 points; a bigger test said no
difference, so I retracted the claim, and now every comparison is sized before it runs. Around the agent is a chat
service where money and identity rules are enforced in code (no double refunds, no action on another customer's
order, nothing changes without the customer's click), each rule backed by a test that attacks it.

![dashboard](docs/img/dashboard.png)

## Results at a glance

| question | design | paired pass^1 diff [95% CI] | reading |
|---|---|---|---|
| Does the policy agent (checklist + guards) beat tau2's default agent? Pilot | 10 test tasks x 2 | +15 pts, CI [0, +30] | sign test p = 0.25; with no real difference this design shows +15 or more 10.6% of the time. **Retracted** |
| Same, full test split (round 2) | 40 test tasks x 3 | -2.1 pts, CI [-8.3, +4.2] | **no lift**; this design detects +11.5 pts at 80% power |
| Revised policy agent, before a native-tool test run (round 3, $0 dev gate) | 40 dev tasks x 2, CLI | +1.3 pts, CI [-8.8, +11.3] | **NO-GO**, no test run |
| Headline next: can the harness see a stronger model (Sonnet vs Haiku)? (round 4, E1) | 40 dev tasks, k=3 vs k=2 | preregistered, not run yet | MDE 15 pts ([PREREG](docs/PREREG_round4.md)) |
| Does a code-level write guard cost successes? (round 4, E3) | 34 never-run tasks x 4 | preregistered, not run yet | no-harm test: passes if the CI excludes a loss of 15 pts; a harmless guard passes 84% of the time |

Terms: pass^1 = share of tasks solved, averaged over trials; paired diff = per-task difference between the two
agents; MDE = the smallest true lift the design detects 4 times in 5; dev / devplus = 30 / 40 benchmark training
tasks used for tuning, never for the final test. Customers are simulated (tau2's LLM user simulator); agent,
simulator and grader are all `claude-haiku-5-5`, so scores are not leaderboard-comparable. Every number in this README is read from `results/*.json` by
`tests/test_readme_numbers.py`. Full write-up: [docs/EVAL.md](docs/EVAL.md).

## What the service guarantees, and the test that attacks it

| attack | defence | test |
|---|---|---|
| 32 concurrent confirms of one refund | `UNIQUE(order_id, item_id)` + one `BEGIN IMMEDIATE` transaction | `test_32_concurrent_refunds_same_item_exactly_one` |
| model acts on another customer's order | ownership from the signed session, never from the model | `test_cannot_write_other_customers_order`, `test_model_claiming_other_user_gets_tool_error` |
| write without consent | write tools only create a card; money moves on the customer's click | `test_write_tool_creates_card_not_effect` |
| card edited in the database before confirm | the whole action (id, conversation, customer, tool, payload, summary, expiry) sealed with a server HMAC, so a signed payload copied from another card fails | `test_payload_tamper_detected`, `test_seal_swap_between_cards_rejected` |
| price changes between card and click | per-item price difference re-checked at confirm | `test_exchange_price_change_after_card_conflicts` |
| card confirmed from another conversation, or after escalation | card bound to its conversation; escalation cancels the rest | `test_confirm_in_other_conversation_rejected`, `test_escalation_cancels_other_cards` |
| double submit / two tabs | one turn per conversation, 409 for the loser | `test_concurrent_messages_one_turn_wins` |
| card says "exchange 1 item" but not which size | the card lists each item and the replacement variant, rendered from the sealed payload that confirm executes | `test_card_shows_exact_replacement_variant` |
| confirm clicked while the bot is still replying | the confirm takes the same turn lock: 409 before anything executes | `test_confirm_during_reply_is_409_before_any_refund` |
| page reload or a lost response after a card | the conversation read returns every card with its status; the widget resumes and redraws pending cards with the same idempotency key | `test_codex7_reload_redraws_card_and_lost_response_retry_has_one_effect` |
| a turn outlives its lock | owner token: only the holder releases; a turn that lost its lock stops | `test_stale_lock_takeover_keeps_one_owner` |
| malformed tool arguments, tool crash | schema validation; every call gets a result | `test_tool_args_never_500`, `test_unexpected_tool_exception_is_contained` |
| model down or slow | per-turn deadline -> fixed reply + human handoff; confirm result survives | `test_llm_error_hands_off`, `test_turn_deadline`, `test_confirm_result_survives_llm_failure`, `test_model_path_exception_hands_off` |
| provider brownout piles up slow calls | bounded model concurrency; when full, a fast "try again" with no handoff | `test_slow_calls_do_not_hand_off_healthy_conversations` |
| guest scripts thousands of chats | per-client rate limit (IP for guests) and 24 h model-spend cap on messages, confirm and decline; a message past the cap gets 429 before any model call, a click past it still executes with a fixed reply | `test_rate_limit_429_before_any_llm_call`, `test_daily_spend_cap_per_client`, `test_confirm_and_decline_are_rate_limited`, `test_action_past_spend_cap_executes_without_model_call` |
| exchange to a pricier variant paid by gift card | balance checked at the card and again inside the write transaction; the difference is charged once and recorded | `test_exchange_gift_card_insufficient_balance_rejected`, `test_exchange_balance_drop_after_card_conflicts_and_charges_nothing`, `test_exchange_upgrade_records_the_charge` |
| budget used up or backend misconfigured | the served backend is the validated one; no silent fallback to another backend | `test_prod_serves_configured_backend_without_cli_fallback` |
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
  S --> TR[stored spans -> OTLP/JSON on request]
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
30 tasks favour the baseline. The same agent compared with itself across trials (A/A) moves by up to 15.0 pts on
40 tasks (7.6 pts on average), as much as the pilot's whole lift. Simulating the pilot's own design with no real difference (10 of the 40 tasks,
2 trials per arm) gives +15 pts or more in 10.6% of experiments, and |diff| >= 15 in 21.6%
(`results/power.json`). The pilot was within noise.
Since then every comparison is sized first (MDE at 80% power) and the decision rule is written down before it runs.

**What the confirmation gate actually did.** It fired 34 times in 22 of 119 policy-agent simulations
(`results/confirm_gate_reanalysis.json`). 33 of the 34 blocked a write the customer had approved: 15 were the
negation regex misreading words like "change" or "instead", 18 were second writes approved together with the
first. One was a real catch: in test task 100, trial 2, the agent tried to return the hiking boots while the
customer was still undecided ("hmm, I'm not sure about the deck material"); the gate blocked it, the agent asked,
and the customer then approved. So: 1 useful block, 33 cases of making customers confirm twice. The fix binds consent to the order listed in the message
the customer answered; replaying the new write guard over 80 recorded dev simulations shows it would block 0 of the
11 wrong writes, because those were wrong choices the customer approved
(`results/round4/guard_replay_llm_agent_devplus_k2.json`). Round 4 measures whether it costs successes.

> **Threats to validity**
> - **Tool-calling interface.** Tools are called through a JSON `respond` wrapper. In the 40 x 3 API run the
>   adapter retried 59 invalid agent outputs and mapped 5 agent and 52 simulator replies that skipped the wrapper
>   (`results/interface_summary.json`). Scores are specific to this interface. The two test runs were API-only:
>   all 4,397 of their live model calls have a row in the API call log (0 fell back to the CLI).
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

Provenance: these conversations were recorded on 2026-11-11 with the harness of that day (before the round-1
confirm-API change that later broke the harness and was fixed in round 2), and graded with the judge's
constant-zero refund field. Re-scored from the recorded runs (`scripts/rescore_scenarios.py` ->
`results/scenarios/rescore_refund_field.json`): judge pass baseline 35% -> 40% if the one grade that failed only
on that field flips; v1, v2 and v3 unchanged. The recorded runs do not carry the action records the harness now
writes; a fresh run of the current harness needs the model.

Most of the judge gain is the fix for this project's own adapter bug. Holdout only (n=11), v1 -> v3: 5 -> 8 judge
passes, 3 better, 0 worse, exact McNemar p = 0.25. Only 2 of the 20 conversations carry a data-leak check (0/2
failed); `results/scenarios_summary.json`.

### Flywheel and CI gate
22 labelled dev failures; the largest embedding cluster (16: 13 scenario + 3 tau2) is "invented tool outages",
traced to the CLI adapter ([INC-8](docs/INCIDENTS.md)). Regression suite: 17 service cases, 3 fresh draws each,
a case passes only if all 3 do. Case pass rate v1: 0.71, v2: 0.65, v3: 0.94, broken agent: 0.53; per draw 0.88,
0.76, 0.98, 0.80 (`results/regression/summary.json`). The gate ships v3 and blocks v1, v2 and the broken agent.
It goes stale when the prompt, the model, the rendered requests or the parser change. The cases are in-sample
(mined from the failures v3 fixes) and 11 of 17 properties are phrase-absence checks. Since round 3 every
service draw must also pass behaviour checks grounded in its transcript: no outage claim without a failed tool
result, no "has been processed" without an executed action, no empty reply, no order id that is not in the
transcript (`regress.behaviour`; mutants in `test_codex5_gate_rejects_mutants_the_phrase_checks_missed`). v3,
replayed offline, passes them unchanged (0.94); the v1, v2 and broken reports predate them (their live cache is
gone) and were scored with the property checks only. Each case is still one next step, not a whole workflow.

### Judge calibration (n=40: every baseline and v1 scenario conversation)
Judge vs each of two model graders (a fresh Claude grader and ChatGPT): 90% agreement (CI 80-98%), kappa 0.79
(CI 0.56-0.95); the graders agree 100% with each other, which more likely reflects shared model judgement than
ground truth. No human labels yet (`results/judge_calibration.json`). Provenance gap: the committed ChatGPT
log (`results/judge_calibration/grader_b_codex.log`) is from the earlier 10-item run; the log of the 40-item run
behind `grader_b.json` was not kept.
Known defect in these recorded grades: the judge's FINAL STATE always said `refunds_executed: 0` (a bug, fixed
in the code since; the judge now gets refunds, exchanges and card clicks from the store). The scores above were not
re-graded. At least one verdict changed because of it: baseline S011 failed goal handling only because "the final
state shows refunds_executed 0", while the store had the $196.15 return; without it the baseline judge pass would
read 40%, not 35%. Baseline C047 also cites the field but fails anyway on invented tool failures. The two model
graders in the calibration saw no final-state block, so some judge-vs-grader disagreements (S011 is one of the 4)
measure this bug rather than the judge.

### Cost
Anthropic API (Haiku 5.5), all rounds: 5,665 calls, $2.59 list price including discarded runs, from the committed
per-call log (`results/ledger_summary.json`). Subscription CLI: 3,318 live calls in tau2 runs, not billed.

## Simulated vs real
- **Real:** tau2-bench tasks, policy, tools and evaluator; every score in `results/` (recomputed from the committed simulations), API spend per call in the call log; the service and
  its tests; the ChatGPT-written scenarios.
- **Simulated:** customers (LLM user simulators), store data (tau2's synthetic retail DB), the discovery interview
  ([docs/DISCOVERY.md](docs/DISCOVERY.md), labelled Simulated), the demo login, and the model replies in the
  widget screenshot and `make trace-demo` (scripted so they are reproducible; tools, store and spans are real).

## Limitations
- No measured lift on tau2 for the guards; at n=40 the harness cannot resolve differences below ~11.5 pts
  (round 2) or ~15 pts (E1); E3 can only rule out a loss larger than 15 pts.
- Round 4 (positive control and write guard) is preregistered but not run. The write guard's consent rule was informed by an automated reanalysis of round-2 test transcripts, so E3 uses only never-run tasks (amendment 1), and it is a non-inferiority test at a 15-pt margin (amendment 2).
- Scenario, judge and regression numbers rest on 11-40 items each; read the CIs.
- Same model family everywhere; no human labels; tool calling emulated over JSON.
- The service is single-instance SQLite and its rate limits and spend caps are per process; the Postgres least-privilege plan is in [docs/ROLLOUT.md](docs/ROLLOUT.md).
- Guest privacy: a guest who gives a customer's email, or name + zip, can read that customer's order status and
  items (redacted: no street address, payment methods, payment history or email). Knowing those is not proof of identity; production should allow guests
  only public information or a one-time code sent to the account.
- Spend caps are checked before every model call but not reserved, so concurrent turns of one client can overshoot
  the cap by the calls already in flight.
- Handoff: operators can read, claim, reply and resolve over the ops API (`test_codex8_operator_continues_and_closes_the_conversation`);
  there is no operator UI and no notification to the customer outside the chat.
- The default container backend is `replay`, so free-form widget chats miss the recorded cache and hand off. The
  offline end-to-end flow (proposal -> confirm -> refund row -> order status) is `make trace-demo`, which CI also
  runs inside the image with a scripted model. Not deployed anywhere.
- The service path (own engine and tools) is not the path behind the tau2 scores; no service change here is shown to
  improve task completion.

## From demo to production
Postgres with per-path roles, real SSO instead of the demo login, an ops UI on top of the handoff API, a live OTLP
exporter with `traceparent` propagation (today: stored spans rendered as OTLP/JSON on request), rate limits and
spend caps in a shared store instead of per process, a weekly graded shadow sample, and the staged rollout in
[docs/ROLLOUT.md](docs/ROLLOUT.md) (shadow -> 5% -> 25% -> GA with guardrails and the kill switch).
