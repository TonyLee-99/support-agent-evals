# Preregistration - round 4 (written 2026-12-06, before any round-4 simulation)

Round 2 found no lift for the policy agent on the 40 test tasks (paired pass^1 -2 pts, CI [-8, +4]); round 3's
$0 dev gate was NO-GO. Two questions are open: **can this harness detect a real improvement at all**, and **does
moving the write rules from the prompt into code help**. All numbers below that exist before the runs come from
`results/power.json` (`scripts/power.py`, zero LLM calls) and `results/round4/guard_replay_llm_agent_devplus_k2.json`
(`scripts/guard_replay.py`, zero LLM calls).

Common to every experiment:
- Interface: the subscription CLI (`claude -p`, JSON `respond` wrapper) for **both** arms, so no comparison mixes
  interfaces (round 2 tuned on the CLI and tested on the API; that confound is not repeated). $0 API spend.
- User simulator and tau2's NL-assertion grader: `claude-haiku-5-5`. tau2 task, policy, tool and evaluator files
  byte-identical to the pinned commit (`scripts/check_tau2_pristine.py`).
- Agent, interface and metric files frozen by sha256 in `results/agent_freeze_r4.json`; `scripts/check_freeze.py`
  must pass before each run.
- Statistic: paired difference in per-task pass^1 (task success rate over that arm's trials), 95% percentile
  bootstrap over tasks (2,000 resamples, seed 0, `bench/metrics.paired`).
- Missing data: a simulation stopped by an infrastructure error (usage limit, login failure, CLI crash, timeout)
  is re-run, never scored. A simulation stopped by an exception raised from agent code or agent output is scored
  as a failure in the primary analysis; the analysis with those simulations dropped is reported next to it.
- Concurrency: at most 2 simulations at a time (`SE_MAX_CLAUDE_PROCS=2`), so at most 2 `claude -p` processes.
- Every run is reported whatever it shows, in `results/round4_summary.json` (`support_evals.report round4`).

## E1 - positive control: does the harness see a stronger model?
- Arms: A = tau2's `llm_agent` with `claude-haiku-5-5`; B = the same `llm_agent` with `claude-sonnet-5-5`.
  Nothing else differs.
- Tasks: the 40 devplus tasks (`results/splits/devplus.json`). A positive control needs no held-out data: no agent
  is tuned on these runs.
- Trials: A = trials 0-1 already recorded (`results/tau2/llm_agent_devplus_k2`, CLI 2.1.316) + trial 2 run now
  (`llm_agent_devplus_t2`); B = trials 0-1 (`e1_sonnet_devplus_k2`). A and B's new simulations run interleaved.
- Hypothesis H1: pass^1(B) - pass^1(A) > 0. **Detected** iff the paired CI lower bound is > 0.
- Power (simulation in `scripts/power.py`, baseline 72.5%): +10 pts 0.45, +15 pts 0.80, +20 pts 0.97;
  MDE at 80% power = 15 pts. If B is detected, the harness can register an improvement of that size; if not, the
  harness cannot be shown to resolve differences below ~15 pts at n=40, and round 2's null must be read that way.
- Drift check (E2): trial 2 of A runs on a newer CLI than trials 0-1. Reported: pass^1 of trial 2 alone, and the
  recorded A/A difference trial 0 vs trial 1 (+10 pts, `results/power.json`). If trial 2 differs from the mean of
  trials 0-1 by 15 pts or more, the primary is also reported with A = trial 2 only and the drift is flagged.
- Secondary (descriptive): pass^2, DB-only pass^1, mean wall time and list-price-equivalent cost per simulation.
- Size: 120 new simulations. Measured CLI wall time for Haiku on devplus: median 98.5 s per simulation; Sonnet is
  assumed 1.5x. Estimate: 40 x 98.5 s + 80 x 150 s = 4.4 h of simulation time / 2 in parallel = about 2.2 h.

## E3 - the write guard: does a code-level write plan help tau2's default agent?
- Arms: A = `llm_agent` (tau2's own prompt); B = `guarded_llm_agent` (the same prompt + `write_guard` only:
  argument schema, order state, items and variants, gift-card balance, consent bound to the listed order, and
  once-per-order exchange / item modification with a required completeness question). Haiku for all roles.
- Tasks: the 74-task held-out pool (`results/splits/heldout74.json`: 40 test + 34 never-run train tasks). The guard
  was designed on devplus only; test transcripts were not read to design it.
- Trials: 1 per arm (trial 0). Budget allows no more this round (148 simulations, about 2 h at 2 in parallel).
- Hypothesis H3: pass^1(B) - pass^1(A) > 0. **Supported** iff the paired CI lower bound is > 0.
- Power (baseline proxy 77%): +5 pts 0.13, +10 pts 0.41, +15 pts 0.81; MDE = 15 pts (74 x 2 would give 11.5,
  74 x 4 would give 8.5).
- Expectation written before the run: the guard is unlikely to move pass^1 by an amount this design can see.
  Replayed over the 80 recorded devplus simulations of A, the guard would have blocked **0 of the 11 writes that
  differ from tau2's gold actions** and would have delayed (one extra question) gold writes in 12 of the 58
  passing simulations. Its only route to a higher score is the completeness question changing what the customer
  asks for next. The guard's case rests on its deterministic tests; E3 checks that it does not cost successes.
- Decision: keep `write_guard` on by default in the tau2 agent only if H3 is supported. Otherwise it stays an
  opt-in flag and the result is reported as "no detectable effect, MDE 15 pts". A CI upper bound below 0 is
  reported as harm.
- Secondary (preregistered): the same comparison on the 38 pool tasks whose gold actions include an exchange or
  item modification (the stratum the guard targets); guard interventions per simulation in B.

## Run order and stopping
E1 first, then E3. Each stops cleanly at a usage limit; it resumes with the same command (completed simulations
are kept, the run id refuses a changed configuration). No arm is re-run to "improve" a result.

## Not in this round
A different-family user simulator, the native tool-calling interface (API money) and human labels for the judge.

## Amendment 1 (2026-12-06, after review, before any E3 simulation; E1 unchanged)
**Disclosure.** The E3 "Tasks" line above says test transcripts were not read to design the guard. That is not
accurate for one part of it. The consent rule that `write_guard` uses (`consent_reason` in `bench/agents.py`: a
yes counts only if it answers a message listing that order, and binds one confirmation to the actions listed with
it) was written after an automated reanalysis of the round-2 *test* transcripts of `policy_agent_test40_api`
(`scripts/confirm_gate_reanalysis.py`, `results/confirm_gate_reanalysis.json`; EVAL section 4.3 quotes one of
them). No agent saw those tasks during tuning, but the guard's consent rule was informed by them, so the 40 test
tasks are not a clean held-out pool for this guard.

**E3 as amended.**
- Tasks: only the 34 train tasks no agent in this repo has run (`fresh34` = `heldout74.json["fresh_train"]`, already
  frozen by hash). The 40 test tasks are dropped from E3; they are not run as a secondary either.
- Trials: 2 per arm (136 simulations, about the same compute as the original 148). Run ids
  `e3_llm_agent_fresh34_k2`, `e3_guarded_fresh34_k2` (`make round4-e3`).
- Statistic and decision rule as before (paired pass^1, CI lower bound > 0 = supported; upper bound < 0 = harm;
  otherwise "no detectable effect"). pass^2 is secondary.
- Power (`results/power.json` `E3_amended`, devplus rates as the proxy for the unseen tasks): +10 pts 0.32,
  +15 pts 0.63, +20 pts 0.90; MDE 18 pts (34 x 1 would be 22, 34 x 4 would be 13.5).
- Secondary stratum: the 15 of the 34 whose gold actions include an exchange or item modification.
- **Stated plainly: E3 is predicted null.** On the recorded devplus runs the guard would block 0 of the 11 wrong
  writes. E3 is a no-harm check on unseen tasks; it cannot show that the guard improves tau2 scores, and a null
  result will be reported as "no detectable effect, MDE 18 pts", not as evidence that the guard is useless. The
  guard's case rests on its deterministic tests. **E1 is this round's headline question.**

**Correction to a number quoted with the pilot.** The A/A figure used in the README ("15 pts or more on 28% of
random 10-task subsets") compares single trials. For the pilot's own design (10 tasks, 2 trials per arm, a
one-sided +15 claim) the share of no-difference experiments showing +15 or more is 10.6% (21.6% for |diff| >= 15;
`results/power.json` `pilot_design_null`). The conclusion is unchanged: the pilot's +15 was within what noise
produces about one time in ten.

## Amendment 2 (2026-12-06, after a second review, before any E3 simulation; E1 unchanged)
**Why.** E3's question is "does the guard cost successes?". Amendment 1 kept a superiority test (CI lower bound
> 0), and a null superiority result does not show that a guard is harmless. Sized as a no-harm test, 34 x 2 is not
able to answer it: with a 15-pt margin a truly harmless guard would pass only 56.8% of the time, with a 10-pt
margin 29.8% (`results/power.json` `E3_noninferiority.k2`).

**E3 as amended again.**
- Tasks: unchanged (`fresh34`). Trials: **4 per arm** (272 simulations). Run ids `e3_llm_agent_fresh34_k4`,
  `e3_guarded_fresh34_k4` (`make round4-e3`). Wall time: 272 x 98.5 s / 2 in parallel = about 3.7 h.
- **Primary decision: non-inferiority, margin 15 pts.** Statistic: paired pass^1 (guarded - baseline), task-level
  bootstrap 95% CI, agent errors scored as failures. "No harm larger than 15 pts" iff the CI lower bound is above
  -15 pts; "harm" iff the CI upper bound is below 0; otherwise "inconclusive".
- Operating characteristics (`E3_noninferiority.k4.margin_15`, devplus rates as proxy): a harmless guard passes
  84.0% of the time; one that truly costs 5 pts passes 49.7%, 10 pts 16.2%, 15 pts 2.6%.
- Why 15 and not 10: at 10 pts, 34 x 4 passes a harmless guard only 51.4% of the time; reaching 80% would need
  about 34 x 8 (544 simulations, about 7.5 h), which is not budgeted. A 15-pt margin is wide; the result will be
  reported as exactly that, not as "the guard is harmless".
- Secondary: superiority (CI lower bound > 0), pass^2 and pass^4, the one-shot stratum, guard interventions.
- Decision: `write_guard` may be turned on by default in the tau2 agent only if the primary passes *and* a targeted
  benefit is shown elsewhere (its deterministic tests catch the writes it is built for). Otherwise it stays an
  opt-in flag.

**Correction to the A/A figure.** The A/A noise floor quoted earlier (max 12.8 pts, mean 6.9) paired trials by list
position; a task whose trial 0 never completed had its trials 1 and 2 compared as 0 and 1. Paired by trial id, the
maximum is 15.0 pts and the mean 7.6 (`results/power.json` `aa_summary`). The pilot conclusion is unchanged.

## Amendment 3 (2026-12-06, after a third review, before any E1 or E3 simulation)
- **Freeze widened.** The original freeze hashed the agents, prompts, emulation, provider and metrics, but not the
  run driver, the CLI interface or the analysis, although this document calls them frozen. Added to
  `results/agent_freeze_r4.json` (field `amendment_3`): `bench/run.py`, `bench/splits.py`, `llm/claude_cli.py`,
  `llm/__init__.py`, `report.py` and the `Makefile` (both round-4 recipes run `check_freeze.py` first).
- **No verdict from an incomplete run.** `report.py round4` now reports `incomplete` (with the missing, duplicate
  and unplanned cells) instead of a verdict unless every planned (task, trial) cell is a kept simulation or an
  agent-caused error scored 0. Both round-4 recipes fail if either parallel worker fails.
- **Resume identity.** A run id now also records and checks the `--backend`, the tau2 commit and one hash of the
  agent, prompt, adapter, provider, metric, driver and CLI-client sources; a resume with any of them changed is
  refused (`bench/run.py` re-hashed in the freeze for this change).
- Hypotheses, arms, tasks, trials, statistics and decision rules are unchanged from amendments 1 and 2.
