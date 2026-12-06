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
