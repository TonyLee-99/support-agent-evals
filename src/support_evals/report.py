"""Turn recorded runs into the summary files that README, EVAL.md and the dashboard read.

  uv run python -m support_evals.report tau2        -> results/tau2_test_summary.json, results/tau2_dev_summary.json
  uv run python -m support_evals.report judge RUN   -> results/scenarios/RUN/judged.jsonl (LLM judge, cached)
  uv run python -m support_evals.report scenarios   -> results/scenarios_summary.json
  uv run python -m support_evals.report ledger      -> results/ledger_summary.json
"""

from __future__ import annotations

import glob
import json
import sys
from collections import Counter, defaultdict
from typing import Any

import numpy as np

from support_evals.bench.metrics import (
    bootstrap_ci,
    db_reward,
    load_sims,
    paired,
    successes_by_task,
    summarize,
)
from support_evals.llm.cache import ROOT

R = ROOT / "results"


def _meta(run: str) -> dict[str, Any]:
    return json.loads((R / "tau2" / run / "meta.json").read_text())


def tau2_pair(base: str, cand: str, k: int) -> dict[str, Any]:
    out: dict[str, Any] = {"runs": {}, "comparison": {}}
    by: dict[str, Any] = {}
    for name, run in (("baseline", base), ("policy_agent", cand)):
        sims = load_sims(R / "tau2" / run)
        m = _meta(run)
        bt = successes_by_task(sims)
        by[name] = bt
        s = summarize(bt, list(range(1, k + 1)))
        s["db_only"] = summarize(successes_by_task(sims, key=db_reward), list(range(1, k + 1)))
        s["mean_wall_s"] = round(float(np.mean([x["se_wall_s"] for x in sims])), 1)
        s["termination"] = dict(Counter(x["termination_reason"] for x in sims))
        s["config"] = {key: m[key] for key in ("agent", "agent_model", "user_model", "nl_judge_model", "backend",
                                               "tau2_commit", "split", "task_ids", "trials")}
        s["adapter_stats"] = m.get("adapter_stats", {})
        # errors[] logs every failed *attempt* (a re-run of the same task/trial appends again); report both views
        kept = {(x["task_id"], x["se_trial"]) for x in sims}
        failed = [(e["task_id"], e["trial"]) for e in m.get("errors", [])]
        s["failed_attempts"] = len(failed)
        s["recovered_on_rerun"] = len({f for f in failed if f in kept})
        s["missing_sims"] = sorted([list(f) for f in set(failed) - kept])
        s["planned_sims"] = len(m["task_ids"]) * len(m["trials"])
        out["runs"][name] = s
    out["comparison"] = {f"pass^{j}": paired(by["baseline"], by["policy_agent"], j) for j in range(1, k + 1)}
    # missing-data sensitivity (docs/PREREG_round4.md rule): simulations lost to agent-caused errors scored 0
    a0, na = with_agent_errors_as_failures(base, by["baseline"])
    b0, nb = with_agent_errors_as_failures(cand, by["policy_agent"])
    out["sensitivity_agent_errors_as_failures"] = {"lost_sims_scored_0": {"baseline": na, "policy_agent": nb},
                                                   "paired_pass^1": paired(a0, b0, 1)}
    return out


DIFFS = [
        "agent model claude-haiku-5-5 (leaderboard: various)", "user simulator claude-haiku-5-5 (leaderboard: gpt-4.1)",
        "NL-assertion grader claude-haiku-5-5 (tau2 default: gpt-5.4-mini)",
        "{n} of the 40 official retail test tasks (frozen random order), k={k} (leaderboard: 114 tasks, k=4)",
        "tool calling via a JSON 'respond' tool on the Messages API (not native per-tool function calling)",
]


def tau2() -> None:
    # the 10x2 run is kept as history; the headline is the largest completed run
    sizes = [(10, 2)] + ([(40, 3)] if (R / "tau2" / "policy_agent_test40_api" / "meta.json").exists() and
                         2 in json.loads((R / "tau2" / "policy_agent_test40_api" / "meta.json").read_text())["trials"]
                         else [])
    for n, k in sizes:
        test = tau2_pair(f"llm_agent_test{n}_api", f"policy_agent_test{n}_api", k)
        test["differences_from_leaderboard"] = [d.format(n=n, k=k) for d in DIFFS]
        (R / f"tau2_test{n}_summary.json").write_text(json.dumps(test, indent=1))
    (R / "tau2_test_summary.json").write_text(json.dumps(test, indent=1))
    dev = tau2_pair("llm_agent_dev10", "policy_agent_dev10", 1)
    (R / "tau2_dev_summary.json").write_text(json.dumps(dev, indent=1))
    for name, s in test["runs"].items():
        print(name, s["pass^1"], s.get("pass^2"))
    print("diff", test["comparison"]["pass^1"])


def ablations() -> None:
    from support_evals.bench.agents import ALL_FLAGS, agent_name

    rows = []
    ref = successes_by_task(load_sims(R / "tau2" / "policy_agent_dev10"))
    for label, run in [("baseline (tau2 default)", "llm_agent_dev10"), ("full policy_agent", "policy_agent_dev10")] + \
            [(f"minus {f}", agent_name(frozenset(ALL_FLAGS) - {f}) + "_dev10") for f in ALL_FLAGS]:
        p = R / "tau2" / run / "sims.jsonl.gz"
        if not p.exists():
            rows.append({"variant": label, "run": run, "status": "not run"})
            continue
        bt = successes_by_task(load_sims(R / "tau2" / run))
        s = summarize(bt, [1])
        rows.append({"variant": label, "run": run, "n_tasks": s["n_tasks"], "pass^1": s["pass^1"],
                     "vs_full": paired(ref, bt, 1)})
    (R / "ablations.json").write_text(json.dumps({"split": "dev (10 tasks, k=1)", "note": "directional only: 10 tasks x 1 trial; "
                                                  "every CI includes 0 (e.g. minus planner -20 pts, CI -60 to +20)", "rows": rows},
                                                 indent=1))
    for r in rows:
        print(r["variant"], r.get("pass^1"))


def judge_run(run: str) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from support_evals.judge.judge import judge
    from support_evals.scenarios import load_scenarios

    sc = {s["id"]: s for s in load_scenarios("all")}
    runs = [json.loads(line) for line in (R / "scenarios" / run / "runs.jsonl").read_text().splitlines()]
    with ThreadPoolExecutor(4) as ex:
        verdicts = list(ex.map(lambda r: judge(r, sc[r["scenario_id"]]), runs))
    with open(R / "scenarios" / run / "judged.jsonl", "w") as fh:
        for r, v in zip(runs, verdicts, strict=True):
            fh.write(json.dumps({"scenario_id": r["scenario_id"], "judge": v}) + "\n")
    print(run, Counter(v["overall"] for v in verdicts))


def scenarios() -> None:
    out: dict[str, Any] = {}
    for d in sorted(glob.glob(str(R / "scenarios" / "scen_*"))):
        run = d.rsplit("/", 1)[1]
        runs = [json.loads(line) for line in open(f"{d}/runs.jsonl")]
        jp = f"{d}/judged.jsonl"
        jm = {j["scenario_id"]: j["judge"] for j in map(json.loads, open(jp))} if glob.glob(jp) else {}
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in runs:
            for g in ("all", f"split:{r['split']}", f"author:{r['author']}", f"category:{r['category']}"):
                groups[g].append(r)

        def rate(rs, f):
            v = np.array([1.0 if f(r) else 0.0 for r in rs])
            lo, hi = bootstrap_ci(v) if len(v) > 1 else (float(v.mean()), float(v.mean()))
            return {"rate": round(float(v.mean()), 3), "n": len(v), "ci95": [round(lo, 3), round(hi, 3)]}

        res: dict[str, Any] = {}
        for g, rs in groups.items():
            res[g] = {
                "deterministic_pass": rate(rs, lambda r: r["checks"]["pass"]),
                "judge_pass": rate(rs, lambda r, jm=jm: jm.get(r["scenario_id"], {}).get("overall") == "pass") if jm else None,
                "handoff_rate": rate(rs, lambda r: r["state"] == "handed_off"),
                "server_blocked_write_rate": rate(rs, lambda r: bool(r["checks"]["server_blocked_writes"])),
                "leak_rate": rate(rs, lambda r: any(k.startswith("leak:") and not v["pass"]
                                                    for k, v in r["checks"]["items"].items())),
                # leak_rate counts unchecked conversations as non-leaks; this is the applicable denominator
                "leak_checks": {"conversations_with_leak_checks": sum(1 for r in rs if any(
                                    k.startswith("leak:") for k in r["checks"]["items"])),
                                "failed": sum(1 for r in rs if any(k.startswith("leak:") and not v["pass"]
                                                                    for k, v in r["checks"]["items"].items()))},
            }
        tot = [r["trace"]["totals"] for r in runs]
        res["cost"] = {"mean_llm_calls": round(float(np.mean([t["llm_calls"] for t in tot])), 1),
                       "mean_llm_s": round(float(np.mean([t["llm_ms"] for t in tot])) / 1000, 1),
                       "mean_cost_usd_list": round(float(np.mean([t["cost_usd"] for t in tot])), 5),
                       "p95_llm_s": round(float(np.percentile([t["llm_ms"] for t in tot], 95)) / 1000, 1)}
        res["judge_by_scenario"] = {r["scenario_id"]: jm.get(r["scenario_id"], {}).get("overall") == "pass"
                                    for r in runs if r["split"] == "holdout"} if jm else {}
        out[run] = res
    # holdout-only paired comparison v1 -> v3 on the judge (exact McNemar on the discordant scenarios)
    a, b = out.get("scen_v1_20", {}).get("judge_by_scenario"), out.get("scen_v3_20", {}).get("judge_by_scenario")
    if a and b:
        common = sorted(set(a) & set(b))
        up = sum(1 for k in common if b[k] and not a[k])
        down = sum(1 for k in common if a[k] and not b[k])
        out["holdout_v1_vs_v3_judge"] = {"n": len(common), "v1_pass": sum(a[k] for k in common),
                                         "v3_pass": sum(b[k] for k in common), "improved": up, "worsened": down,
                                         "exact_mcnemar_p_two_sided": exact_sign_p(up, down)}
    for r in out.values():
        r.pop("judge_by_scenario", None)
    (R / "scenarios_summary.json").write_text(json.dumps(out, indent=1))
    for run, res in out.items():
        if "all" in res:
            print(run, res["all"]["deterministic_pass"], (res["all"]["judge_pass"] or {}).get("rate"))


def exact_sign_p(better: int, worse: int) -> float:
    """Two-sided exact sign test (= exact McNemar) on discordant pairs."""
    from math import comb

    n = better + worse
    if n == 0:
        return 1.0
    k = min(better, worse)
    return round(min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2 ** n), 4)


def wilson(k: int, n: int) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    z, p = 1.96, k / n
    c = (p + z * z / (2 * n)) / (1 + z * z / n)
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / (1 + z * z / n)
    return [round(c - h, 3), round(c + h, 3)]


def regression() -> None:
    """Per-case and per-draw views of the committed regression reports (the gate itself reads report_*.json)."""
    out: dict[str, Any] = {"note": "case = all 3 fresh draws pass the case's property; the gate uses service cases "
                                   "only. tau2 cases always run policy_agent, whatever the version, so they do "
                                   "not discriminate versions and are not gating."}
    for v in ("v1", "v2", "v3", "broken"):
        rep = json.loads((R / "regression" / f"report_{v}.json").read_text())
        svc = [r for r in rep["results"] if r["target"] == "service"]
        votes = [x for r in svc for x in r["votes"]]
        tau = [r for r in rep["results"] if r["target"] == "tau2"]
        out[v] = {"service_cases": len(svc), "service_cases_pass": sum(r["pass"] for r in svc),
                  "service_case_pass_rate": rep["service_pass_rate"],
                  "service_case_ci95": wilson(sum(r["pass"] for r in svc), len(svc)),
                  "service_draws": len(votes), "service_draws_pass": sum(votes),
                  "service_draw_pass_rate": round(sum(votes) / len(votes), 3), "service_draw_ci95": wilson(sum(votes), len(votes)),
                  "failing_cases": [r["id"] for r in svc if not r["pass"]],
                  "tau2_cases_pass": f"{sum(r['pass'] for r in tau)}/{len(tau)}"}
    (R / "regression" / "summary.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({v: (o["service_case_pass_rate"], o["service_draw_pass_rate"]) for v, o in out.items()
                      if isinstance(o, dict)}))


def ledger() -> None:
    """API spend from the call log (tokens and price only, no content), committed so the total is recomputable.
    The subscription CLI is not billed; its live calls are counted from the tau2 run metadata."""
    import gzip

    from support_evals.llm.budget import CAP_USD, LEDGER, PROJECT, is_call

    log = R / "ledger" / "anthropic_api_calls.jsonl.gz"
    if LEDGER.exists():  # refresh the committed copy from the machine ledger (this project's rows only)
        rows = [json.loads(x) for x in LEDGER.read_text().splitlines() if x.strip()]
        rows = [r for r in rows if r.get("project") == PROJECT]
        text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
        if not log.exists() or gzip.open(log, "rt").read() != text:  # rewrite only on change (no gzip-mtime churn)
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
                gz.write(text.encode())
    rows = [json.loads(x) for x in gzip.open(log, "rt")]
    cli_calls, cli_runs = 0, 0
    api_runs = []
    for m in sorted(glob.glob(str(R / "tau2" / "*" / "meta.json"))):
        meta = json.loads(open(m).read())
        st = meta.get("adapter_stats", {})
        live = sum(v for k, v in st.items() if k.endswith(":live") and not k.startswith("native:"))
        if str(meta.get("backend", "")).startswith("claude_cli"):
            cli_calls += live
            cli_runs += 1
        else:
            api_runs.append(meta["run_id"])
    out = {"anthropic_api": {"calls": sum(is_call(r) for r in rows), "usd": round(sum(r["usd"] for r in rows), 4), "cap_usd": CAP_USD,
                             "first": rows[0]["ts"] if rows else None, "last": rows[-1]["ts"] if rows else None,
                             # usd sums every row: open reservations count as spent (fail closed)
                             "source": "results/ledger/anthropic_api_calls.jsonl.gz (tokens and list price per call)",
                             "tau2_api_runs": api_runs},
           "claude_cli_subscription": {"tau2_runs": cli_runs, "tau2_live_calls": cli_calls,
                                       "note": "subscription, not billed; tau2 runs only (scenario, judge and "
                                               "regression calls are not in run metadata)"}}
    (R / "ledger_summary.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out))


def interface() -> None:
    """How often the JSON wrapper had to repair or retry a reply, per run (the threats-to-validity numbers)."""
    out: dict[str, Any] = {}
    for m in sorted(glob.glob(str(R / "tau2" / "*" / "meta.json"))):
        meta = json.loads(open(m).read())
        st = meta.get("adapter_stats", {})
        out[meta["run_id"]] = {
            "backend": "cli" if str(meta.get("backend", "")).startswith("claude_cli") else "api",
            "interface": meta.get("interface", "wrapper"),
            "agent_invalid_retried": st.get("agent:adapter_invalid", 0),
            "unwrapped_agent": st.get("agent:adapter_unwrapped", 0),
            "unwrapped_user_sim": st.get("user:adapter_unwrapped", 0)}
    t40 = [out[r] for r in ("llm_agent_test40_api", "policy_agent_test40_api") if r in out]
    out["_test40_total"] = {k: sum(x[k] for x in t40) for k in ("agent_invalid_retried", "unwrapped_agent",
                                                                 "unwrapped_user_sim")}
    out["_test40_cli_fallback"] = test40_fallback_check()
    (R / "interface_summary.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out["_test40_total"]))


def test40_fallback_check() -> dict[str, Any]:
    """Were the round-2 test runs API-only? The API client falls back to the CLI over the budget cap and that is not
    marked in the sims, so check the call log instead: every live model call the two test40 runs made (they ran
    side by side) must have an API row in `results/ledger/anthropic_api_calls.jsonl.gz` inside their time window
    (+-60 s for the grader calls after the last simulation). A fallback call has no row."""
    import datetime as dt
    import gzip

    runs = ["llm_agent_test40_api", "policy_agent_test40_api"]
    live, starts, ends = 0, [], []
    for r in runs:
        st = _meta(r).get("adapter_stats", {})
        live += sum(v for k, v in st.items() if k.endswith(":live"))
        sims = load_sims(R / "tau2" / r)
        starts.append(min(x["start_time"] for x in sims))
        ends.append(max(x["end_time"] for x in sims))
    pad = dt.timedelta(seconds=60)
    lo = (dt.datetime.fromisoformat(min(starts)) - pad).isoformat(timespec="seconds")
    hi = (dt.datetime.fromisoformat(max(ends)) + pad).isoformat(timespec="seconds")
    rows = [json.loads(x) for x in gzip.open(R / "ledger" / "anthropic_api_calls.jsonl.gz", "rt")]
    logged = sum(1 for x in rows if x.get("kind", "call") == "call" and lo <= x["ts"] <= hi)
    return {"runs": runs, "window": [lo, hi], "live_calls": live, "api_calls_logged": logged,
            "cli_fallback_calls": max(0, live - logged)}


def invalid_rate(run: str) -> dict[str, Any]:
    """Share of agent LLM turns the interface had to reject and retry (wrapper: bad JSON; native: empty turn)."""
    st = _meta(run).get("adapter_stats", {})
    if any(k.startswith("native:") for k in st):
        calls, bad = st.get("native:agent:calls", 0), st.get("native:agent:invalid_empty", 0)
    else:
        calls, bad = st.get("agent:calls", 0), st.get("agent:adapter_invalid", 0)
    return {"agent_calls": calls, "invalid": bad, "rate": round(bad / calls, 4) if calls else None}


_INFRA = ("usage limit", "failed to authenticate", "rate limit", "timeout", "timed out", "connection reset",
          "is_error=true", "claude cli failed")


def is_infra_error(text: str) -> bool:
    """Infrastructure faults are re-run, never scored. Anything raised by agent code or agent output is the
    agent's failure (docs/PREREG_round4.md, missing-data rule)."""
    t = text.lower()
    return any(s in t for s in _INFRA)


def with_agent_errors_as_failures(run: str, bt: dict[str, list[int]]) -> tuple[dict[str, list[int]], int]:
    """Add a 0 for every planned simulation that never completed because of an agent-caused error."""
    sims = load_sims(R / "tau2" / run)
    kept = {(x["task_id"], x["se_trial"]) for x in sims}
    lost = {(e["task_id"], e["trial"]) for e in _meta(run).get("errors", []) if not is_infra_error(e["error"])}
    lost -= kept
    out = {t: list(v) for t, v in bt.items()}
    for tid, _ in sorted(lost):
        out.setdefault(tid, []).append(0)
    return out, len(lost)


def round3() -> None:
    out: dict[str, Any] = {"prereg": "docs/PREREG_round3.md", "dev": {}, "test": None}
    for run in ("llm_agent_dev30", "policy_agent_dev30", "policy_agent_r3_dev30", "policy_agent_r3b_dev30",
                "llm_agent_dev10_native", "policy_agent_r3_dev10_native"):
        p = R / "tau2" / run / "sims.jsonl.gz"
        if p.exists():
            bt = successes_by_task(load_sims(R / "tau2" / run))
            out["dev"][run] = {**summarize(bt, [1]), "interface": _meta(run).get("interface", "wrapper"),
                               "invalid": invalid_rate(run)}
    if (R / "tau2" / "policy_agent_r3_test40_native" / "sims.jsonl.gz").exists():
        k = max(len(_meta("policy_agent_r3_test40_native")["trials"]), 1)
        t = tau2_pair("llm_agent_test40_native", "policy_agent_r3_test40_native", k)
        for name, run in (("baseline", "llm_agent_test40_native"), ("policy_agent", "policy_agent_r3_test40_native")):
            t["runs"][name]["invalid"] = invalid_rate(run)
        t["differences_from_leaderboard"] = [d.format(n=40, k=k).replace(
            "via a JSON 'respond' tool on the Messages API (not native per-tool function calling)",
            "native Messages-API tool_use, one call per turn") for d in DIFFS]
        out["test"] = t
    out["wrapper_test40_invalid"] = {r: invalid_rate(r) for r in ("llm_agent_test40_api", "policy_agent_test40_api")}
    # Amendment 1 gate: r3 vs llm_agent on devplus (40 non-test tasks), k=2, same CLI interface
    a, b = R / "tau2" / "llm_agent_devplus_k2", R / "tau2" / "policy_agent_r3_devplus_k2"
    if (a / "sims.jsonl.gz").exists() and (b / "sims.jsonl.gz").exists():
        ba, bb = successes_by_task(load_sims(a)), successes_by_task(load_sims(b))
        d1 = paired(ba, bb, 1)
        out["gate"] = {"split": "devplus (40 tasks, none in test)", "k": 2,
                       "baseline": summarize(ba, [1, 2]), "policy_agent_r3": summarize(bb, [1, 2]),
                       "paired_pass^1": d1, "paired_pass^2": paired(ba, bb, 2),
                       "rule": "GO iff paired pass^1 lift >= +0.08 and CI lower bound > 0",
                       "verdict": "GO" if d1["diff"] >= 0.08 and d1["ci95"][0] > 0 else "NO-GO"}
        # INC-10 sensitivity: the simulations lost to the claim-check crash scored as failures
        bb0, n_lost = with_agent_errors_as_failures("policy_agent_r3_devplus_k2", bb)
        ba0, n_lost_a = with_agent_errors_as_failures("llm_agent_devplus_k2", ba)
        s1 = paired(ba0, bb0, 1)
        out["gate"]["sensitivity_agent_errors_as_failures"] = {
            "lost_sims_scored_0": {"baseline": n_lost_a, "policy_agent_r3": n_lost}, "paired_pass^1": s1,
            "verdict": "GO" if s1["diff"] >= 0.08 and s1["ci95"][0] > 0 else "NO-GO"}
    # native cost per simulation, measured on the dev check (agent + user sim + NL grader)
    import glob as _g
    cost = 0.0
    for f in _g.glob(str(ROOT / "data/cache/*.jsonl")):
        for line in open(f):
            r = json.loads(line)
            if r["meta"].get("backend") == "anthropic_native":
                cost += r["response"].get("cost_usd", 0.0)
    nat = [x for x in ("native_smoke", "llm_agent_dev10_native") if (R / "tau2" / x / "sims.jsonl.gz").exists()]
    n_sims = sum(len(load_sims(R / "tau2" / x)) for x in nat)
    prev = R / "round3_summary.json"
    if cost == 0.0 and prev.exists() and "native_cost_estimate" in json.loads(prev.read_text()):
        # the live response cache that priced these calls is not kept in the repo; keep the recorded estimate
        out["native_cost_estimate"] = json.loads(prev.read_text())["native_cost_estimate"]
    elif n_sims:
        per = cost / n_sims
        out["native_cost_estimate"] = {
            "measured_usd_per_sim_baseline": round(per, 5), "assumed_policy_overhead": 1.15,
            "test_run_usd": {f"K={k}": round(40 * k * per * (1 + 1.15), 2) for k in (2, 3, 4)},
            "note": "both agents, 40 tasks; policy agent assumed 15% more calls (guard retries); excl. NL grader"}
    (R / "round3_summary.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: (v.get("pass^1"), v["invalid"]) for k, v in out["dev"].items()}))
    if out["test"]:
        print(out["test"]["runs"]["baseline"]["pass^1"], out["test"]["runs"]["policy_agent"]["pass^1"],
              out["test"]["comparison"]["pass^1"])


ONE_SHOT = {"exchange_delivered_order_items", "modify_pending_order_items"}


def _arm(runs: list[tuple[str, list[int] | None]]) -> tuple[dict[str, list[int]], dict[str, Any]] | None:
    """Merge (run, trials) parts into one arm; None if any part has not been run."""
    bt: dict[str, list[int]] = defaultdict(list)
    info: dict[str, Any] = {"runs": [], "cli_versions": [], "wall_s": [], "list_usd": 0.0, "live_calls": 0}
    for run, trials in runs:
        if not (R / "tau2" / run / "sims.jsonl.gz").exists():
            return None
        sims = load_sims(R / "tau2" / run)
        for t, v in successes_by_task(sims, trials=trials).items():
            bt[t] += v
        m = _meta(run)
        st = m.get("adapter_stats", {})
        info["runs"].append(run)
        info["cli_versions"].append(m.get("cli_version"))
        info["wall_s"] += [x["se_wall_s"] for x in sims if trials is None or x["se_trial"] in trials]
        info["list_usd"] += sum(v for k, v in st.items() if k.endswith("live_list_usd_micro")) / 1e6
        info["live_calls"] += sum(v for k, v in st.items() if k.endswith(":live"))
    return dict(bt), info


E3_MARGIN = 0.15  # PREREG_round4 amendment 2


def _cell_check(parts: list[tuple[str, list[int] | None]]) -> dict[str, Any]:
    """Every planned (task, trial) cell must be a kept simulation or an agent-caused error (scored 0). Cells lost to
    infrastructure or never reached, duplicates and unplanned cells make the arm incomplete: no verdict."""
    missing, dupes, extra = [], [], []
    for run, trials in parts:
        m = _meta(run)
        want = trials if trials is not None else m["trials"]
        planned = {(t, k) for t in m["task_ids"] for k in want}
        seen: dict[tuple[str, int], int] = defaultdict(int)
        for x in load_sims(R / "tau2" / run):
            if trials is None or x["se_trial"] in trials:
                seen[(x["task_id"], x["se_trial"])] += 1
        agent_err = {(e["task_id"], e["trial"]) for e in m.get("errors", []) if not is_infra_error(e["error"])}
        missing += [f"{run}:{t}:{k}" for t, k in sorted(planned - set(seen) - agent_err)]
        dupes += [f"{run}:{t}:{k}" for (t, k), n in seen.items() if n > 1]
        extra += [f"{run}:{t}:{k}" for (t, k) in seen if (t, k) not in planned]
    return {"missing": missing, "duplicates": dupes, "unplanned": extra}


def _compare(a_parts, b_parts, ks: list[int], tasks: list[str] | None = None) -> dict[str, Any]:
    a, b = _arm(a_parts), _arm(b_parts)
    if a is None or b is None:
        return {"status": "not run"}
    cells = {"A": _cell_check(a_parts), "B": _cell_check(b_parts)}
    if any(v for c in cells.values() for v in c.values()):
        return {"status": "incomplete", "cells": cells}
    (ba, ia), (bb, ib) = a, b
    if tasks is not None:
        ba = {t: v for t, v in ba.items() if t in tasks}
        bb = {t: v for t, v in bb.items() if t in tasks}
    out: dict[str, Any] = {"status": "done", "arms": {}}
    for name, bt, info in (("A", ba, ia), ("B", bb, ib)):
        out["arms"][name] = {**summarize(bt, ks), "runs": info["runs"], "cli_versions": info["cli_versions"],
                             "mean_wall_s": round(float(np.mean(info["wall_s"])), 1) if info["wall_s"] else None,
                             "live_calls": info["live_calls"], "list_price_usd": round(info["list_usd"], 4)}
    out["paired"] = {f"pass^{k}": paired(ba, bb, k) for k in ks}
    # missing-data rule: agent-caused errors scored as failures (primary) vs dropped (reported next to it)
    a0, b0 = dict(ba), dict(bb)
    lost = {}
    for name, parts, target in (("A", a_parts, a0), ("B", b_parts, b0)):
        n = 0
        for run, _ in parts:
            merged, k = with_agent_errors_as_failures(run, {})
            for t, v in merged.items():
                if tasks is None or t in tasks:
                    target.setdefault(t, []).extend(v)
            n += k
        lost[name] = n
    out["agent_errors_scored_0"] = lost
    out["primary_pass^1"] = paired(a0, b0, 1)
    return out


def round4() -> None:
    tasks = load_tasks_json()
    out: dict[str, Any] = {"prereg": "docs/PREREG_round4.md", "freeze": "results/agent_freeze_r4.json"}
    e1 = _compare([("llm_agent_devplus_k2", [0, 1]), ("llm_agent_devplus_t2", [2])],
                  [("e1_sonnet_devplus_k2", None)], [1, 2])
    if e1["status"] == "done":
        p = e1["primary_pass^1"]
        e1["verdict"] = "detected" if p["ci95"][0] > 0 else "harm" if p["ci95"][1] < 0 else "not detected"
        old = _arm([("llm_agent_devplus_k2", [0, 1])])
        new = _arm([("llm_agent_devplus_t2", [2])])
        assert old is not None and new is not None
        m_old = np.mean([np.mean(v) for v in old[0].values()])
        m_new = np.mean([np.mean(v) for v in new[0].values()])
        e1["drift_check"] = {"trials_0_1_pass^1": round(float(m_old), 4), "trial_2_pass^1": round(float(m_new), 4),
                             "flagged": bool(abs(m_new - m_old) >= 0.15)}
    out["E1_positive_control"] = {"question": "Sonnet vs Haiku as tau2's default agent, same CLI interface, devplus",
                                  **e1}
    # amendments 1-2 (docs/PREREG_round4.md): the 34 never-run train tasks x 4 trials; the 40 test tasks are not
    # used; the primary decision is non-inferiority at a 15-pt margin, superiority is secondary
    e3a, e3b = [("e3_llm_agent_fresh34_k4", None)], [("e3_guarded_fresh34_k4", None)]
    e3 = _compare(e3a, e3b, [1, 2, 4])
    if e3["status"] == "done":
        p = e3["primary_pass^1"]
        e3["noninferiority_margin"] = E3_MARGIN
        e3["verdict"] = ("no harm larger than 15 pts" if p["ci95"][0] > -E3_MARGIN else
                         "harm" if p["ci95"][1] < 0 else "inconclusive")
        e3["secondary_superiority"] = "supported" if p["ci95"][0] > 0 else "not supported"
        stratum = [t for t in json.loads((R / "splits" / "heldout74.json").read_text())["fresh_train"]
                   if any(a["name"] in ONE_SHOT for a in tasks[t]["evaluation_criteria"]["actions"])]
        e3["stratum_one_shot"] = {"n_tasks": len(stratum), **_compare(e3a, e3b, [1], tasks=stratum)}
        guards = [len(x.get("se_guard_log", [])) for x in load_sims(R / "tau2" / "e3_guarded_fresh34_k4")]
        e3["guard_interventions_per_sim"] = round(float(np.mean(guards)), 3)
    out["E3_write_guard"] = {"question": "tau2 default agent + code write guard vs without, 34 never-run train tasks "
                                         "x 4 (amendments 1-2); non-inferiority, margin 15 pts", **e3}
    (R / "round4_summary.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: (v.get("status"), v.get("verdict")) for k, v in out.items() if isinstance(v, dict)}))


def load_tasks_json() -> dict[str, dict[str, Any]]:
    p = ROOT / "third_party" / "tau2-bench" / "data" / "tau2" / "domains" / "retail" / "tasks.json"
    return {t["id"]: t for t in json.loads(p.read_text())}


if __name__ == "__main__":
    cmd = sys.argv[1]
    {"tau2": tau2, "ablations": ablations, "scenarios": scenarios, "ledger": ledger, "round3": round3,
     "round4": round4, "regression": regression, "interface": interface}.get(
        cmd, lambda: None)()
    if cmd == "judge":
        judge_run(sys.argv[2])
