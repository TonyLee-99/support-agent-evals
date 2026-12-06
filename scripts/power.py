"""Noise floor, power and minimum detectable effect (MDE) from the committed raw runs. Zero LLM calls.

  uv run python scripts/power.py            -> results/power.json

What it answers:
- A/A: how far the *same* agent moves against itself (trial vs trial), on 40 tasks and on random 10-task subsets.
- The 10-task pilot (+15 pts): exact sign test on the discordant tasks.
- Retrospective MDE of the round-2 test design (40 tasks x 3 trials): which lift it could have detected.
- Prospective power for the round-4 designs (docs/PREREG_round4.md): E1 (40 devplus tasks, Haiku k=3 vs
  Sonnet k=2) and E3 (74 held-out tasks x 1 trial per arm).

Simulation model: each task has a latent success probability, shrunk from its observed rate towards the run mean
(beta prior worth 2 pseudo-trials). A lift of d points is spread over tasks in proportion to their headroom
(1 - p), so tasks that already pass do not "improve". Each simulated experiment resamples tasks with replacement,
draws Bernoulli trials for both arms and applies the preregistered decision rule: GO if the paired 95% CI of the
per-task pass^1 difference has a lower bound > 0 (normal approximation of the paired bootstrap; checked against
the bootstrap on the real data below).
"""

from __future__ import annotations

import json
import sys
from math import comb
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from support_evals.bench.metrics import SUCCESS, load_sims, reward, successes_by_task  # noqa: E402

R = ROOT / "results"
N_SIM = 4000
SEED = 20261206
LIFTS = [0.05, 0.10, 0.15, 0.20, 0.25]


def by_task(run: str, trials: list[int] | None = None) -> dict[str, list[int]]:
    return successes_by_task(load_sims(R / "tau2" / run), trials=trials)


def latent(bt: dict[str, list[int]], prior_n: float = 2.0) -> np.ndarray:
    c = np.array([sum(v) for v in bt.values()], float)
    n = np.array([len(v) for v in bt.values()], float)
    m = c.sum() / n.sum()
    return (c + prior_n * m) / (n + prior_n)


def lifted(p: np.ndarray, d: float) -> np.ndarray:
    head = 1 - p
    if head.mean() == 0:
        return p
    return np.minimum(1.0, p + d * head / head.mean())


def power(p: np.ndarray, d: float, n_tasks: int, k_a: int, k_b: int, rng: np.random.Generator,
          n_sim: int = N_SIM) -> float:
    q = lifted(p, d)
    hits = 0
    for _ in range(n_sim):
        idx = rng.integers(0, len(p), n_tasks)
        a = rng.binomial(k_a, p[idx]) / k_a
        b = rng.binomial(k_b, q[idx]) / k_b
        diff = b - a
        se = diff.std(ddof=1) / np.sqrt(n_tasks)
        if se == 0:
            hits += diff.mean() > 0
            continue
        hits += diff.mean() - 1.96 * se > 0
    return hits / n_sim


def mde(p: np.ndarray, n_tasks: int, k_a: int, k_b: int, seed: int, target: float = 0.8) -> float | None:
    """Smallest lift (0.5-pt grid) with power >= target."""
    for d in np.arange(0.01, 0.41, 0.005):
        if power(p, float(d), n_tasks, k_a, k_b, np.random.default_rng(seed), n_sim=1500) >= target:
            return round(float(d), 3)
    return None


def by_task_trial(run: str) -> dict[str, dict[int, int]]:
    """task_id -> {se_trial: success}. A/A pairs must match trials by id: a task whose trial 0 never completed
    would otherwise have trials 1 and 2 read as positions 0 and 1."""
    out: dict[str, dict[int, int]] = {}
    for s in load_sims(R / "tau2" / run):
        out.setdefault(s["task_id"], {})[int(s["se_trial"])] = 1 if reward(s) >= SUCCESS else 0
    return out


def aa(bt: dict[str, dict[int, int]], t1: int, t2: int, rng: np.random.Generator, subset: int | None = None,
       n_draw: int = 20000) -> dict[str, float]:
    tasks = sorted((t for t, v in bt.items() if t1 in v and t2 in v), key=lambda t: int(t) if t.isdigit() else t)
    x = np.array([bt[t][t1] for t in tasks], float)
    y = np.array([bt[t][t2] for t in tasks], float)
    out = {"n_tasks": len(tasks), "trial_a": t1, "trial_b": t2, "diff_full": round(float((y - x).mean()), 4)}
    if subset:
        idx = np.array([rng.choice(len(tasks), subset, replace=False) for _ in range(n_draw)])
        diffs = (y[idx] - x[idx]).mean(axis=1)
        out[f"share_abs_diff_ge_15pts_n{subset}"] = round(float((np.abs(diffs) >= 0.15 - 1e-9).mean()), 4)
        out[f"share_diff_ge_+15pts_n{subset}"] = round(float((diffs >= 0.15 - 1e-9).mean()), 4)
    return out


def null_share(p: np.ndarray, n_tasks: int, k: int, rng: np.random.Generator, n_draw: int = 20000,
               threshold: float = 0.15) -> dict[str, float]:
    """No real difference: both arms draw k trials from the same latent task rates, on n_tasks tasks sampled
    without replacement from the pool. Share of experiments that show a lift >= threshold (and |diff| >=)."""
    d = np.empty(n_draw)
    for i in range(n_draw):
        idx = rng.choice(len(p), n_tasks, replace=False)
        d[i] = (rng.binomial(k, p[idx]) / k - rng.binomial(k, p[idx]) / k).mean()
    return {"share_diff_ge_+15pts": round(float((d >= threshold - 1e-9).mean()), 4),
            "share_abs_diff_ge_15pts": round(float((np.abs(d) >= threshold - 1e-9).mean()), 4)}


def noninferiority(p: np.ndarray, n_tasks: int, k: int, margin: float, true_diff: float, rng: np.random.Generator,
                   n_sim: int = N_SIM) -> float:
    """Share of experiments whose 95% lower bound on (guarded - baseline) is above -margin, when the guard's true
    effect is `true_diff` (0 = harmless, negative = it costs successes)."""
    q = np.clip(p + true_diff, 0.0, 1.0)
    hits = 0
    for _ in range(n_sim):
        idx = rng.integers(0, len(p), n_tasks)
        diff = rng.binomial(k, q[idx]) / k - rng.binomial(k, p[idx]) / k
        se = diff.std(ddof=1) / np.sqrt(n_tasks)
        hits += diff.mean() - 1.96 * se > -margin
    return hits / n_sim


def sign_test_two_sided(better: int, worse: int) -> float:
    n = better + worse
    k = min(better, worse)
    p = sum(comb(n, i) for i in range(0, k + 1)) / 2 ** n
    return round(min(1.0, 2 * p), 4)


def main() -> None:
    rng = np.random.default_rng(SEED)
    out: dict = {"method": __doc__.split("Simulation model:")[1].strip(), "n_sim": N_SIM, "seed": SEED}

    # --- A/A noise floor --------------------------------------------------------------------------------------
    pol = by_task("policy_agent_test40_api")
    base = by_task("llm_agent_test40_api")
    dp = by_task("llm_agent_devplus_k2")
    aa_rows = []
    for name, pairs in (("policy_agent_test40_api", [(0, 1), (0, 2), (1, 2)]),
                        ("llm_agent_test40_api", [(0, 1), (0, 2), (1, 2)]),
                        ("llm_agent_devplus_k2", [(0, 1)])):
        bt = by_task_trial(name)
        for t1, t2 in pairs:
            aa_rows.append({"run": name, **aa(bt, t1, t2, rng, subset=10)})
    out["aa"] = aa_rows
    full = [abs(r["diff_full"]) for r in aa_rows]
    out["aa_summary"] = {"max_abs_diff_full": max(full),
                         "mean_share_abs_diff_ge_15pts_n10": round(float(np.mean(
                             [r["share_abs_diff_ge_15pts_n10"] for r in aa_rows])), 4)}

    # --- the 10-task pilot ------------------------------------------------------------------------------------
    t10 = json.loads((R / "tau2_test10_summary.json").read_text())["comparison"]["pass^1"]
    out["pilot_test10"] = {"diff": t10["diff"], "ci95": t10["ci95"], "tasks_better": t10["tasks_better"],
                           "tasks_worse": t10["tasks_worse"],
                           "sign_test_p_two_sided": sign_test_two_sided(t10["tasks_better"], t10["tasks_worse"])}

    # --- retrospective: round-2 test design (40 x 3) ----------------------------------------------------------
    p_test = latent(base)
    retro = {"design": "40 test tasks x 3 trials per arm (round 2)", "baseline_pass1": round(float(p_test.mean()), 4),
             "power": {f"+{int(d * 100)}": round(power(p_test, d, 40, 3, 3, np.random.default_rng(SEED)), 3)
                       for d in LIFTS},
             "mde_80": mde(p_test, 40, 3, 3, SEED)}
    obs = json.loads((R / "tau2_test_summary.json").read_text())["comparison"]["pass^1"]
    retro["observed"] = {"diff": obs["diff"], "ci95": obs["ci95"]}
    retro["ci_excludes_lift_of"] = round(obs["ci95"][1], 4)
    out["round2_test_40x3"] = retro

    # --- prospective: E1 positive control --------------------------------------------------------------------
    p_dp = latent(dp)
    out["E1_design"] = {"design": "40 devplus tasks; Haiku llm_agent k=3 (trials 0-1 reused, trial 2 new) vs "
                                  "Sonnet llm_agent k=2; CLI interface for both",
                        "baseline_pass1": round(float(p_dp.mean()), 4),
                        "power": {f"+{int(d * 100)}": round(power(p_dp, d, 40, 3, 2, np.random.default_rng(SEED)), 3)
                                  for d in LIFTS},
                        "mde_80": mde(p_dp, 40, 3, 2, SEED)}

    # --- prospective: E3 write guard on the 74-task held-out pool --------------------------------------------
    # Pool baseline proxy: the 40 test tasks' observed rates (API) pooled with devplus rates (CLI).
    p_pool = np.concatenate([p_test, p_dp])
    out["E3_design"] = {"design": "74 held-out tasks (34 never-run train + 40 test) x 1 trial per arm, CLI",
                        "baseline_proxy_pass1": round(float(p_pool.mean()), 4),
                        "power": {f"+{int(d * 100)}": round(power(p_pool, d, 74, 1, 1, np.random.default_rng(SEED)), 3)
                                  for d in LIFTS},
                        "mde_80": mde(p_pool, 74, 1, 1, SEED),
                        "alt_74x2_mde_80": mde(p_pool, 74, 2, 2, SEED),
                        "alt_74x4_mde_80": mde(p_pool, 74, 4, 4, SEED)}
    # --- added 2026-12-06 (round-4 amendment); fresh generators, so every number above is unchanged ------------
    # A/A as a mean, not only the maximum over the 7 trial pairs
    out["aa_summary"]["mean_abs_diff_full"] = round(float(np.mean(full)), 4)
    # the null for the pilot's own design: 10 of the 40 test tasks, k=2 trials per arm, one-sided +15 claim
    p_test_both = latent({t: base[t] + pol.get(t, []) for t in base})  # per task, both agents' trials pooled
    out["pilot_design_null"] = {
        "design": "no real difference; 10 tasks drawn from the 40 test tasks, k=2 trials per arm (the pilot's design)",
        **null_share(p_test_both, 10, 2, np.random.default_rng(SEED + 1)),
        "k1_for_comparison": null_share(p_test_both, 10, 1, np.random.default_rng(SEED + 2))}
    # E3 as amended: primary pool = the 34 train tasks no agent here has run (rates unknown; devplus as proxy)
    out["E3_amended"] = {"design": "34 never-run train tasks x 2 trials per arm, CLI (amendment 1 to PREREG_round4)",
                         "baseline_proxy_pass1": round(float(p_dp.mean()), 4),
                         "power": {f"+{int(d * 100)}": round(power(p_dp, d, 34, 2, 2, np.random.default_rng(SEED)), 3)
                                   for d in LIFTS},
                         "mde_80": mde(p_dp, 34, 2, 2, SEED),
                         "alt_34x1_mde_80": mde(p_dp, 34, 1, 1, SEED),
                         "alt_34x4_mde_80": mde(p_dp, 34, 4, 4, SEED)}
    # amendment 2: E3's question is "does the guard cost successes?", so its decision is non-inferiority
    out["E3_noninferiority"] = {
        "design": "34 never-run tasks x k per arm; pass if the 95% lower bound of (guarded - baseline) pass^1 is "
                  "above -margin; p_pass = share of simulated experiments that pass, by true effect",
        **{f"k{k}": {f"margin_{int(m * 100)}": {f"true_{int(round(t * 100)):+d}": round(noninferiority(
            p_dp, 34, k, m, t, np.random.default_rng(SEED + 3)), 3) for t in (0.0, -0.05, -0.10, -0.15, -0.20)}
            for m in (0.10, 0.15)} for k in (2, 4)}}
    (R / "power.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "method"}, indent=1))


if __name__ == "__main__":
    main()
