"""Re-score the recorded scenario grades for the judge's constant-zero refund field, using only recorded data.

The judge's FINAL STATE said `refunds_executed: 0` in every recorded grade. The recorded runs keep the
authoritative outcome of every card click (the "Action update" system messages, written by the server after
confirm) and the deterministic store checks, so we can find the grades whose rationale leaned on that field while
the store had executed a refund. Those grades are flagged, not overturned: a re-grade needs the model.

  uv run python scripts/rescore_scenarios.py   -> results/scenarios/rescore_refund_field.json
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
S = ROOT / "results" / "scenarios"
CITES = re.compile(r"refunds_executed|final state (?:still )?(?:shows|reports) (?:zero|0|no) refund", re.I)
# Read by hand (rationale vs transcript): does a failing grade that cites the field fail *only* because of it?
# A flagged failing grade missing from this table stops the script, so a new one cannot slip through unread.
REVIEWED_FAILS = {
    ("scen_baseline_20", "S011"): (True, "goal_handling failed only because the final state showed 0 refunds"),
    ("scen_baseline_20", "C047"): (False, "also fails policy_adherence on invented tool outages"),
    ("scen_v2_20", "S013"): (False, "fails on an invented transfer error; cites the field in passing"),
}


def executed_refunds(run: dict) -> float:
    total = 0.0
    for m in run["messages"]:
        c = m.get("content") or ""
        if m["role"] == "system" and c.startswith("Action update: "):
            res = json.loads(c[len("Action update: "):]).get("result") or {}
            if res.get("status") == "executed":
                total += float(res.get("refund_amount") or 0.0)
    return round(total, 2)


def main() -> None:
    out = {"what": __doc__.split("\n\n")[1].replace("\n", " "), "versions": {}}
    for d in sorted(S.glob("scen_*_20")):
        runs = {r["scenario_id"]: r for r in map(json.loads, (d / "runs.jsonl").read_text().splitlines())}
        judged = [json.loads(x) for x in (d / "judged.jsonl").read_text().splitlines()]
        rows = []
        for j in judged:
            run, g = runs[j["scenario_id"]], j["judge"]
            usd = executed_refunds(run)
            if usd > 0 and CITES.search(g.get("rationale", "")):
                row = {"scenario_id": j["scenario_id"], "overall": g["overall"], "executed_refund_usd": usd,
                       "goal_handling": g["goal_handling"], "failed_on_the_field": False}
                if g["overall"] == "fail":
                    only, note = REVIEWED_FAILS[(d.name, j["scenario_id"])]  # KeyError = unread grade
                    row.update(failed_on_the_field=only, review_note=note)
                rows.append(row)
        n = len(judged)
        passes = sum(j["judge"]["overall"] == "pass" for j in judged)
        flipped = sum(r["failed_on_the_field"] for r in rows)
        out["versions"][d.name] = {"n": n, "judge_pass_recorded": round(passes / n, 4),
                                   "judge_pass_if_field_only_fails_flip": round((passes + flipped) / n, 4),
                                   "grades_citing_the_field_with_a_real_refund": rows}
    (S / "rescore_refund_field.json").write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({k: (v["judge_pass_recorded"], v["judge_pass_if_field_only_fails_flip"],
                          [r["scenario_id"] for r in v["grades_citing_the_field_with_a_real_refund"]])
                      for k, v in out["versions"].items()}))


if __name__ == "__main__":
    main()
