"""A/A noise floor: trials are paired by their id, never by list position."""
import importlib.util
from pathlib import Path

import numpy as np

_spec = importlib.util.spec_from_file_location("power", Path(__file__).resolve().parents[1] / "scripts" / "power.py")
power = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(power)


def _sim(task: str, trial: int, ok: bool) -> dict:
    return {"task_id": task, "se_trial": trial, "reward_info": {"reward": 1.0 if ok else 0.0}}


def test_aa_pairs_trials_by_id_when_trial_0_is_missing(monkeypatch):
    # task "a" never completed trial 0; its trials 1 and 2 must not be read as 0 and 1
    sims = [_sim("a", 1, True), _sim("a", 2, False),
            _sim("b", 0, True), _sim("b", 1, True), _sim("b", 2, True)]
    monkeypatch.setattr(power, "load_sims", lambda _d: sims)
    bt = power.by_task_trial("x")
    r12 = power.aa(bt, 1, 2, np.random.default_rng(0))
    assert r12["n_tasks"] == 2 and r12["diff_full"] == -0.5
    r01 = power.aa(bt, 0, 1, np.random.default_rng(0))
    assert r01["n_tasks"] == 1 and r01["diff_full"] == 0.0


def test_aa_is_invariant_to_file_order(monkeypatch):
    sims = [_sim(str(t), k, (t * 7 + k * 3) % 4 != 0) for t in range(12) for k in range(3)]
    del sims[4]
    rows = []
    for order in (sims, sims[::-1], sims[1::2] + sims[::2]):
        monkeypatch.setattr(power, "load_sims", lambda _d, o=order: o)
        bt = power.by_task_trial("x")
        rows.append([power.aa(bt, a, b, np.random.default_rng(0), subset=5, n_draw=200)
                     for a, b in ((0, 1), (0, 2), (1, 2))])
    assert rows[0] == rows[1] == rows[2]
