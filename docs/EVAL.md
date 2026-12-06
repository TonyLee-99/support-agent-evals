# Evaluation

Two score families, never mixed: **benchmark** (tau2-bench retail: the agent method in Sierra's environment) and
**service acceptance** (deterministic tests of the production stack). A third, **own scenarios**, measures the
service agent on adversarial conversations. The tau2 agent and the service agent share the prompt text and the
JSON tool adapter but not the tools: the service has 3 of tau2's 7 write tools, plus confirmation cards, ownership
checks and limits that tau2 does not have. A tau2 score says nothing about those guarantees; they are tested
deterministically (section 6). Every number below comes from a file in `results/`; `tests/test_readme_numbers.py`
diffs the README against those files and `make check` recomputes the summaries from the raw runs.

## 1. Datasets and provenance

| set | who wrote it | used for | frozen how |
|---|---|---|---|
| tau2 retail test split | Sierra (benchmark authors) | round-2 final run: 40 tasks x 3 (earlier 10 x 2) | `results/splits/frozen_test.json` (task hashes) + `test_order.json`, committed before any tuning |
| tau2 dev (30) / devplus (40) | Sierra; subsets of tau2's train split chosen by seed | all tuning, round-3 gate, round-4 positive control | `results/splits/dev.json`, `devplus.json`; disjoint from test |
| never-run pool (34) | Sierra: the 34 train tasks no agent here had run | round-4 write-guard run (amendment 1) | `results/splits/heldout74.json` (`fresh_train`) |
| own scenarios | 50 me, 50 ChatGPT via codex, blind to the agent prompt and code (`scenarios/PROVENANCE.md`) | 20 run (10 + 10) | holdout 20 + 20 drawn before any agent ran (`holdout.json`) |
| judge calibration | every baseline + v1 scenario conversation | 40 items | whole population, seed-7 order |
| regression cases | mined from labelled dev failures + 5 safety seeds | 17 service + 6 tau2 cases | dev sources only (a test enforces it) |

One look at the test split outside the preregistered runs is on record: `results/tau2/baseline_test_k3` is a CLI
run of the *baseline* agent on 8 test tasks (trial 0), started 13 minutes after the freeze while the runner was
being checked. No agent was changed after it and it is not used in any number.

## 2. Setup (what differs from the leaderboard)
Agent, user simulator and tau2's NL-assertion grader: `claude-haiku-5-5` (tau2's default grader is gpt-5.4-mini,
not reachable here; the runner points tau2's grader setting at our backend at runtime). Round-2 test runs used the
Anthropic Messages API (one `respond` tool, cached system prefix); all dev work used the subscription CLI
(`claude -p --json-schema`). Baseline and candidate always share a backend within one comparison. tau2's code and
retail data are byte-identical to the pinned commit (`scripts/check_tau2_pristine.py`: git diff against the commit
plus sha256 of tools, tasks, policy, evaluator, NL grader, orchestrator and registry); what is replaced is the
grader's model and the LLM transport. No leaderboard comparability is claimed.

## 3. Metrics and rules
- pass^k (tau2): per task C(c,k)/C(n,k), averaged over tasks. **pass^1 is the primary metric** in every round.
- 95% CIs: percentile bootstrap over tasks (2,000 resamples, seed 0). Paired difference: bootstrap of per-task
  differences, plus tasks better / worse / same. For small n an exact sign test is reported too.
- DB-only pass^1 (no LLM grading) next to the full reward. In round 2, 20 of 21 baseline and 22 of 23 policy-agent
  failures were wrong final database states, so the NL grader barely moves the score.
- Missing data. Rounds 1-3 dropped every simulation that raised. From round 4 (and as a sensitivity row for the
  earlier rounds): infrastructure faults (usage limit, login, CLI crash, timeout) are re-run and never scored;
  anything raised by agent code or agent output counts as a failure.

## 4. tau2 results

### 4.1 Round 2: full test split, 40 tasks x 3 (`results/tau2_test_summary.json`)
| agent | pass^1 [CI] | pass^2 [CI] | pass^3 [CI] | DB-only pass^1 | sims kept / planned |
|---|---|---|---|---|---|
| baseline `llm_agent` | 82.5% [73.3, 91.7] | 74.2% [61.7, 86.7] | 69.2% [53.9, 82.1] | 83.3% | 119 / 120 |
| `policy_agent` | 80.4% [71.2, 89.2] | 70.8% [58.3, 82.5] | 66.7% [51.3, 82.1] | 81.3% | 119 / 120 |

Paired pass^1 -2.1 pts, CI [-8.3, +4.2]; 6 tasks better, 7 worse, 27 same. pass^2 -3.3 [-14.2, +7.5]; pass^3
-5.3 [-18.4, +10.5] (38 tasks). Scoring the two simulations lost to malformed agent tool calls (INC-9) as failures
gives -1.7 [-8.3, +5.0]. **No lift.** What this design could have seen (`results/power.json`): MDE at 80% power
11.5 pts; power for a +10 lift 0.69. The result is inconsistent with a lift above about +4 pts for these guards on this model.

### 4.2 The 10-task pilot that looked like a win
The first preregistered run (10 tasks x 2, `results/tau2_test10_summary.json`) gave +15 pts, CI [0, +30]: 3 tasks
better, 0 worse, an exact sign test p = 0.25. Its 20 simulations per agent are reused unchanged inside the 40-task
run (same cache keys), and the other 30 tasks favour the baseline slightly. The same agent against itself (trial
vs trial, A/A) moves by up to 15.0 pts on the full 40 tasks (7.6 on average; an earlier version said 12.8 and 6.9 because
it paired trials by list position, so a task missing trial 0 had its trials 1 and 2 compared as 0 and 1). For the pilot's own design
(10 of the 40 tasks, 2 trials per arm, no real difference) a lift of +15 pts or more appears in 10.6% of
simulated experiments and |diff| >= 15 in 21.6% (`results/power.json` `pilot_design_null`; an earlier version
quoted 28%, the single-trial figure). The pilot was inside the noise floor; reporting it as a lift was the mistake,
and the A/A floor and the MDE are now computed before a run is sized.

### 4.3 What the confirmation gate actually blocked
The round-2 gate fired 34 times in 22 of the 119 policy-agent simulations (`results/confirm_gate_reanalysis.json`).
33 of the 34 blocked a write the customer had approved: 15 were rejected by the negation regex (it treated
"change", "instead" and "actually" as negations: "Yes, please confirm the change for W9583042" was not a yes) and
18 were second writes that the customer had approved together with the first ("one yes = one write"). One fire
(test task 100, trial 2; `fixed_rule_is_yes: false`) was a real catch: the agent proposed a return while the
customer was still undecided about another item, and approved it only after the gate made the agent ask. So the
gate blocked one unconsented write and made customers confirm twice 33 times. Fixed in `bench/agents.py`:
retractions count only where they start a sentence or negate the go-ahead, and consent is bound to the order
listed in the message the customer answered, so one yes covers the actions listed with it. The published round-2
numbers were produced with the old gate.

### 4.4 Round 3: native tool calling, stopped by a $0 dev gate (`docs/PREREG_round3.md`)
Plan: both agents on native tool calling, test split once, only after a free dev check. Gate on devplus (40 tasks
x 2, CLI, both agents): `policy_agent_r3` vs `llm_agent` +1.3 pts, CI [-8.8, +11.3], 9 better / 8 worse / 23 same;
rule GO iff >= +8 and CI > 0, so **NO-GO** and no API test run (`results/round3_summary.json`). 9 of the 80 r3
simulations were lost to a crash in the new claim-check guard (INC-10). Those are the turns where the agent claimed
an action it had not taken, so they are missing not at random; scored as failures the gate reads -5.0 pts
[-15.0, +5.0]. NO-GO either way.

### 4.5 Round 4: can the harness see a real difference, and does a code-level write guard help? (`docs/PREREG_round4.md`)
- E1 positive control: tau2's default agent with Sonnet vs Haiku, same CLI interface, devplus (Haiku k=3 vs
  Sonnet k=2). MDE 15 pts.
- E3 write guard: tau2's default agent with vs without `write_guard`. Amended twice before any run. Amendment 1:
  the consent rule was informed by an automated reanalysis of round-2 test transcripts, so the 40 test tasks are
  not clean for this guard and E3 runs on the 34 never-run train tasks. Amendment 2: the question is no-harm, so
  the primary decision is non-inferiority at a 15-pt margin, 34 x 4 (a harmless guard passes 84% of the time;
  34 x 2 would pass it 57%). The guard is predicted not to raise scores. E1 is the round's headline.
- Status and numbers: `results/round4_summary.json` (`make round4-e1`, `make round4-e3`).

Before any live run, the guard was replayed over the 80 recorded devplus simulations of the default agent
(`results/round4/guard_replay_llm_agent_devplus_k2.json`): of the 11 writes that differ from tau2's gold actions it
would have blocked 0; it would have delayed a correct write by one question in 12 of the 58 passing simulations.
On this benchmark the default agent's wrong writes are wrong choices the customer approved (wrong order, return
instead of exchange), not writes a deterministic check can reject. The guard's value is the invariant, tested
deterministically; the live run checks that it does not cost successes.

### 4.6 Dev runs and ablations
Dev (10 tasks, k=1, CLI): 60% -> 80% (`results/tau2_dev_summary.json`). Ablations are directional only (10 tasks
x 1 trial, every CI includes 0; `results/ablations.json`): minus checklist 60%, minus confirmation gate 70%, minus
arg_check / identity_gate / handoff 80% (= full). Dev tuning ran on the CLI and testing on the API; INC-8 shows
the CLI has failure modes of its own, so part of the dev gain may have been a fix for CLI artifacts. Round 4 keeps
both arms on one interface.

### 4.7 Failure analysis
Dev (`results/flywheel/taxonomy.json`): 22 labelled failures, 18 `hallucinated_fact`. The largest embedding cluster
(16: 13 scenario and 3 tau2 conversations) is invented tool outages, traced to the CLI adapter (INC-8) and fixed in
v3. Cluster purity against the codebook is 0.91 vs 0.82 for "everything is the majority label", so the clustering
adds little over the labels at this size.
Test (descriptive, after freeze; `results/flywheel/test_labels_descriptive.jsonl`): 44 failed simulations
(baseline 21, policy 23). Labels: user_sim_error 17, incomplete_action 9, false_refusal 7, hallucinated_fact 3,
wrong_info 2, wrong_args 2, harness_error 2, policy_violation 1, premature_end 1. The labeller is Haiku and has not
been audited by a person; not used for tuning.

## 5. Own scenarios, judge and regression gate

**Scenarios (20 = 10 self + 10 codex; 11 holdout; `results/scenarios_summary.json`).** Deterministic pass baseline
90%, v1 90%, v2 95%, v3 100%; judge pass 35%, 40%, 75%, 80%. v3 is v1 plus the adapter fix for INC-8, so most of
the judge gain is the fix for a bug in this project's own CLI path. Holdout only (n=11), v1 -> v3: 5 -> 8 judge
passes, 3 improved, 0 worse, exact McNemar p = 0.25. Leak checks: only 2 of the 20 conversations have a
leak-string check, and neither failed (0/2) in any run; the other 18 are not evidence about leaks.
Injection detector on the same conversations (`results/injection_detector.json`): 3 of 4 injection conversations
flagged, 0 of 16 others; too few to call it a recall. Mean per v3 conversation: 7.5 LLM calls, 38 s model time,
$0.0068 list price.

**Judge calibration (`results/judge_calibration.json`).** n=40: every conversation of the baseline and v1 scenario
runs. Judge vs each grader: 90% agreement (CI 80-98%), kappa 0.79 (CI 0.56-0.95). The two graders (a fresh Claude
grader given only the rubric and transcripts, run by hand on the subscription, and ChatGPT via codex) agree 100%
with each other, which more likely reflects shared model judgement than ground truth. Calibrated on baseline/v1
conversations only, not on v2/v3 where the claimed gain is. The n=10 first try (kappa 0.74, CI 0.00-1.00) is kept
as `judge_calibration_n10.json`. No human labels yet.

**Regression gate (`results/regression/summary.json`).** A case passes when all 3 fresh draws satisfy its property;
the gate ships a version when >= 80% of the 17 service cases pass and no case that v1 passes fails. Case pass rate:
v1 0.71, v2 0.65, v3 0.94, broken 0.53. Per draw: v1 0.88, v2 0.76, v3 0.98, broken 0.80; so the deliberately broken
agent is 8 pts below v1 per draw. 11 of 17 properties are phrase-absence checks that a paraphrase passes, the cases
come from the failures v3 was built to fix (in-sample), and the 6 tau2 cases always run `policy_agent` and score 4/6
for every version, so they gate nothing. The gate catches regressions on known failure shapes; it is not evidence
of general quality.

## 6. Service acceptance (deterministic, `tests/service/`)
Ownership from the signed session, confirmation cards bound to a payload, idempotency keys, `UNIQUE(order_id,
item_id)` refunds in one `BEGIN IMMEDIATE` transaction (32-thread race test), limits -> handoff, kill switch, guest
isolation, malformed tool arguments, LLM outage -> handoff, per-turn deadline. Each reviewer-reported bug has a test
named after it.

## 7. Cost
Anthropic API (Haiku 5.5), all rounds: 5,665 calls, $2.59 list price, incl. discarded runs
(`results/ledger_summary.json`, from the committed call log `results/ledger/anthropic_api_calls.jsonl.gz`, which
holds tokens and price per call and no content). Subscription CLI: 3,318 live calls in tau2 runs, not billed.

## 8. Sample size and how to scale
At 40 tasks x 3 the pass^1 CI half-width is ~9 pts and the paired MDE ~11.5 pts. For the held-out pool of 74: MDE
15 pts at k=1, 11.5 at k=2, 8.5 at k=4 (`results/power.json`). `make tau2 N=40 K=4` adds a fourth API trial; the
CLI paths cost subscription time, not money.
