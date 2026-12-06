"""The code behind every headline number: pass^k, bootstrap CIs, paired differences, missing-data rule."""

import json
from pathlib import Path

import numpy as np
import pytest

from support_evals.bench.metrics import (
    bootstrap_ci,
    load_sims,
    paired,
    pass_hat_k_task,
    successes_by_task,
    summarize,
)
from support_evals.report import is_infra_error

ROOT = Path(__file__).resolve().parents[1]
R = ROOT / "results"


def test_pass_hat_k_known_values():
    assert pass_hat_k_task(2, 3, 2) == pytest.approx(1 / 3)
    assert pass_hat_k_task(3, 3, 3) == 1.0 and pass_hat_k_task(0, 3, 1) == 0.0
    assert pass_hat_k_task(1, 2, 1) == 0.5
    assert np.isnan(pass_hat_k_task(1, 1, 2))


def test_bootstrap_is_deterministic_and_degenerate_inputs_behave():
    v = np.array([0.0, 1.0, 1.0, 0.5])
    assert bootstrap_ci(v) == bootstrap_ci(v)
    assert bootstrap_ci(np.ones(10)) == (1.0, 1.0)  # perfect result: zero-width interval
    lo, hi = bootstrap_ci(v)
    assert 0.0 <= lo <= v.mean() <= hi <= 1.0


def test_paired_signs_and_counts():
    a = {"1": [0, 0], "2": [1, 1], "3": [1, 0]}
    b = {"1": [1, 1], "2": [1, 1], "3": [0, 0]}
    d = paired(a, b, 1)
    assert d["diff"] == pytest.approx((1 + 0 - 0.5) / 3, abs=1e-4)
    assert (d["tasks_better"], d["tasks_worse"], d["tasks_same"]) == (1, 1, 1)
    assert paired(a, a, 1)["diff"] == 0 and paired(a, a, 1)["ci95"] == [0.0, 0.0]


def test_summary_recomputes_from_committed_sims():
    """The headline file is exactly what the committed raw simulations give."""
    s = json.loads((R / "tau2_test_summary.json").read_text())
    for name, run in (("baseline", "llm_agent_test40_api"), ("policy_agent", "policy_agent_test40_api")):
        bt = successes_by_task(load_sims(R / "tau2" / run))
        fresh = summarize(bt, [1, 2, 3])
        for k in (1, 2, 3):
            assert fresh[f"pass^{k}"] == s["runs"][name][f"pass^{k}"], (name, k)
    a = successes_by_task(load_sims(R / "tau2" / "llm_agent_test40_api"))
    b = successes_by_task(load_sims(R / "tau2" / "policy_agent_test40_api"))
    assert paired(a, b, 1) == s["comparison"]["pass^1"]


@pytest.mark.parametrize("text,infra", [
    ("litellm.APIConnectionError: claude CLI usage limit: You've hit your 5-hour limit", True),
    ("Failed to authenticate: this login reached its time limit", True),
    ("TypeError(\"'NoneType' object is not subscriptable\")", False),
    ("RuntimeError('infra errors during simulation (not scored): [\"adapter_failed: invalid tool_call\"]')", False),
])
def test_missing_data_rule_separates_infra_from_agent_errors(text, infra):
    assert is_infra_error(text) is infra
