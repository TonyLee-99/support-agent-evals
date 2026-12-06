"""Every headline number in README is regenerated from results/*.json and must appear verbatim."""

import gzip
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
R = ROOT / "results"


def half_up(v: float) -> int:
    import math

    return math.floor(v + 0.5)  # same rounding as the dashboard (JS Math.round), so 82.5% -> 83%


def pct(x: float) -> str:
    return f"{half_up(100 * x)}%"


def _d1(x: float):
    from decimal import ROUND_HALF_UP, Decimal

    # half-up on the stored decimal (0.8205 -> 82.1; float 100*0.8205 would give 82.0)
    return (Decimal(str(x)) * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def p1(x: float) -> str:
    return f"{_d1(x)}"


def s1(x: float) -> str:
    return f"{_d1(x):+}".replace("+0.0", "0.0")


def ci1(c: list[float]) -> str:
    return f"CI [{s1(c[0])}, {s1(c[1])}]"


def j(name: str):
    return json.loads((R / name).read_text())


def test_tau2_numbers():
    s = j("tau2_test_summary.json")
    b, p = s["runs"]["baseline"], s["runs"]["policy_agent"]
    c, c3 = s["comparison"]["pass^1"], s["comparison"]["pass^3"]

    def ci(x):
        return f"{p1(x['mean'])}% [{p1(x['ci95'][0])}, {p1(x['ci95'][1])}]"

    sens = s["sensitivity_agent_errors_as_failures"]["paired_pass^1"]
    for needle in (f"pass^1 {p1(p['pass^1']['mean'])}% vs {p1(b['pass^1']['mean'])}%",
                   *(ci(r[f"pass^{k}"]) for r in (b, p) for k in (1, 2, 3)),
                   f"paired {s1(c['diff'])} pts, {ci1(c['ci95'])}",
                   f"| {s1(c['diff'])} pts, {ci1(c['ci95'])} |",
                   f"pass^3: {s1(c3['diff'])} pts,\nCI [{s1(c3['ci95'][0])}, {s1(c3['ci95'][1])}]",
                   f"{c['tasks_better']} tasks better, {c['tasks_worse']} worse",
                   f"gives {s1(sens['diff'])} pts, {ci1(sens['ci95'])}",
                   f"{p1(b['db_only']['pass^1']['mean'])}% |"):
        assert needle in README, needle


def test_pilot_power_and_aa_floor():
    pw = j("power.json")
    pil = pw["pilot_test10"]
    assert f"+{half_up(100 * pil['diff'])} pts, CI [{half_up(100 * pil['ci95'][0])}, +{half_up(100 * pil['ci95'][1])}]" \
        in README
    assert f"sign test p = {pil['sign_test_p_two_sided']}" in README
    assert f"{pil['tasks_better']} tasks better,\n{pil['tasks_worse']} worse" in README
    flat = " ".join(README.split())
    assert f"up to {p1(pw['aa_summary']['max_abs_diff_full'])} pts" in README
    assert f"({p1(pw['aa_summary']['mean_abs_diff_full'])} pts on average)" in flat
    # the null for the pilot's own design (10 tasks, k=2 per arm), not the single-trial A/A share
    nd = pw["pilot_design_null"]
    assert "k=2 trials per arm" in nd["design"]
    assert f"+15 or more {p1(nd['share_diff_ge_+15pts'])}% of the time" in README
    assert f"+15 pts or more in {p1(nd['share_diff_ge_+15pts'])}% of experiments, and |diff| >= 15 in " \
           f"{p1(nd['share_abs_diff_ge_15pts'])}%" in flat
    assert "28% of random 10-task subsets" not in README  # the single-trial figure quoted for a 2-trial design
    assert f"+{p1(pw['round2_test_40x3']['mde_80'])} pts at 80% power" in README
    assert f"below ~{p1(pw['round2_test_40x3']['mde_80'])} pts" in README
    assert f"| MDE {half_up(100 * pw['E1_design']['mde_80'])} pts (" in README
    ni = pw["E3_noninferiority"]["k4"]["margin_15"]
    assert f"a harmless guard passes {half_up(100 * ni['true_+0'])}% of the time |" in README
    assert "MDE 18 pts; a no-harm check" not in README  # amendment 2 replaced the superiority framing


def test_round3_gate():
    g = j("round3_summary.json")["gate"]
    c = g["paired_pass^1"]
    assert f"| {s1(c['diff'])} pts, {ci1(c['ci95'])} | **{g['verdict']}**" in README


def test_round4_status_is_honest():
    r4 = j("round4_summary.json")
    not_run = all(r4[k]["status"] == "not run" for k in ("E1_positive_control", "E3_write_guard"))
    assert ("preregistered, not run yet" in README) == not_run


def test_confirm_gate_and_guard_replay():
    c = j("confirm_gate_reanalysis.json")
    flat = " ".join(README.split())
    cats = c["categories"]
    assert f"fired {c['fires']} times in {c['sims_with_a_fire']} of 119" in README
    yes = [r for r in c["rows"] if r["fixed_rule_is_yes"]]
    caught = [r for r in c["rows"] if not r["fixed_rule_is_yes"]]
    assert len(yes) == c["fires_where_fixed_rule_reads_a_yes"]
    assert f"{len(yes)} of the {c['fires']} blocked a write the customer had approved" in flat
    regex = sum(r["category"] == "yes_rejected_by_r2_negation_regex" for r in yes)
    second = sum(r["category"].startswith("yes_already_used") for r in yes)
    assert regex + second == len(yes) and regex + len(caught) == cats["yes_rejected_by_r2_negation_regex"]
    assert f"{regex} were the negation regex" in flat and f"{second} were second writes" in flat
    assert len(caught) == 1 and "One was a real catch: in test task " \
        f"{caught[0]['task_id']}, trial {caught[0]['trial']}" in flat
    assert "caught no unconsented write" not in flat  # contradicted by the row above
    g = j("round4/guard_replay_llm_agent_devplus_k2.json")
    assert f"block {g['blocked_wrong_writes']} of the\n{g['wrong_writes']} wrong writes" in README
    assert f"over {g['n_sims']} recorded dev simulations" in README


def test_interface_counts():
    t = j("interface_summary.json")["_test40_total"]
    assert f"retried {t['agent_invalid_retried']} invalid agent outputs and mapped {t['unwrapped_agent']} agent and " \
           f"{t['unwrapped_user_sim']} simulator replies" in README


def test_test_runs_were_api_only():
    f = j("interface_summary.json")["_test40_cli_fallback"]
    assert f["cli_fallback_calls"] == 0 and f["api_calls_logged"] == f["live_calls"]
    assert f"all {f['live_calls']:,} of their live model calls have a row in the API call log (0 fell back" in \
        " ".join(README.replace(">", " ").split())


def test_cost_from_committed_call_log():
    led = j("ledger_summary.json")
    rows = [json.loads(x) for x in gzip.open(R / "ledger" / "anthropic_api_calls.jsonl.gz", "rt")]
    calls = sum(r.get("kind", "call") == "call" for r in rows)
    assert calls == led["anthropic_api"]["calls"]
    assert abs(sum(r["usd"] for r in rows) - led["anthropic_api"]["usd"]) < 1e-3
    assert f"{calls:,} calls, ${led['anthropic_api']['usd']:.2f} list price" in README
    assert f"{led['claude_cli_subscription']['tau2_live_calls']:,} live calls in tau2 runs" in README


def test_scenario_judge_regression_numbers():
    sc = j("scenarios_summary.json")
    for run in ("scen_baseline_20", "scen_v1_20", "scen_v2_20", "scen_v3_20"):
        a = sc[run]["all"]
        assert f"| {run} | {pct(a['deterministic_pass']['rate'])} | {pct(a['judge_pass']['rate'])} |" in README, run
    h = sc["holdout_v1_vs_v3_judge"]
    assert f"(n={h['n']}), v1 -> v3: {h['v1_pass']} -> {h['v3_pass']} judge\npasses, {h['improved']} better, " \
           f"{h['worsened']} worse, exact McNemar p = {h['exact_mcnemar_p_two_sided']}" in README
    jc = j("judge_calibration.json")
    k = jc["pairs"]["judge_vs_grader_a"]
    assert f"kappa {k['kappa']:.2f}" in README and f"{pct(k['agreement'])} agreement" in README
    for v in ("v1", "v2", "v3"):
        rep = j(f"regression/report_{v}.json")
        assert f"{v}: {rep['service_pass_rate']:.2f}" in README, v
    reg = j("regression/summary.json")
    draws = ", ".join(f"{reg[v]['service_draws_pass'] / reg[v]['service_draws']:.2f}"
                      for v in ("v1", "v2", "v3", "broken"))
    assert f"per draw {draws}" in " ".join(README.split())  # line breaks in the prose do not matter


def test_named_tests_exist():
    """The guarantees table names tests; each must exist (a renamed or deleted test breaks the README)."""
    import re

    names = set(re.findall(r"`(test_[a-z0-9_]+)`", README))
    src = "".join(p.read_text() for p in (ROOT / "tests").rglob("test_*.py"))
    missing = [n for n in names if f"def {n}(" not in src]
    assert names and not missing, missing


def test_judge_refund_field_flip_is_disclosed():
    rows = [json.loads(x) for x in (ROOT / "results/scenarios/scen_baseline_20/judged.jsonl").read_text().splitlines()]
    s011 = next(r for r in rows if r["scenario_id"] == "S011")
    assert s011["judge"]["goal_handling"] == "fail" and "refunds_executed 0" in s011["judge"]["rationale"]
    flat = " ".join(README.split())
    assert "baseline S011 failed goal handling only because" in flat and "read 40%, not 35%" in flat


def test_codex1_rescore_of_recorded_grades_is_reproducible_and_reported(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("rescore", ROOT / "scripts/rescore_scenarios.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    committed = json.loads((ROOT / "results/scenarios/rescore_refund_field.json").read_text())
    out = tmp_path / "scenarios"
    out.mkdir()
    for d in (ROOT / "results/scenarios").glob("scen_*_20"):
        (out / d.name).symlink_to(d)
    monkeypatch.setattr(mod, "S", out)
    mod.main()
    assert json.loads((out / "rescore_refund_field.json").read_text()) == committed
    v = committed["versions"]
    flat = " ".join(README.split())
    assert f"baseline {round(100 * v['scen_baseline_20']['judge_pass_recorded'])}% -> " \
           f"{round(100 * v['scen_baseline_20']['judge_pass_if_field_only_fails_flip'])}%" in flat
    assert all(x["judge_pass_recorded"] == x["judge_pass_if_field_only_fails_flip"]
               for k, x in v.items() if k != "scen_baseline_20")
