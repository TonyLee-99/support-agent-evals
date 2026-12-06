"""A preregistered comparison gets a verdict only when every planned (task, trial) cell is accounted for."""
import gzip
import json

from support_evals import report


def _run(root, name, tasks, trials, kept, errors=()):
    d = root / "tau2" / name
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"task_ids": tasks, "trials": trials, "errors": list(errors),
                                             "adapter_stats": {}}))
    with gzip.open(d / "sims.jsonl.gz", "wt") as fh:
        for t, k in kept:
            fh.write(json.dumps({"task_id": t, "se_trial": k, "se_wall_s": 1.0,
                                 "reward_info": {"reward": 1.0}}) + "\n")


def test_incomplete_experiment_gets_no_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "R", tmp_path)
    tasks = [str(i) for i in range(6)]
    full = [(t, k) for t in tasks for k in (0, 1)]
    _run(tmp_path, "a", tasks, [0, 1], full)
    _run(tmp_path, "b", tasks, [0, 1], full[:-3])  # the worker died three cells early
    out = report._compare([("a", None)], [("b", None)], [1, 2])
    assert out["status"] == "incomplete" and len(out["cells"]["B"]["missing"]) == 3 and "primary_pass^1" not in out


def test_agent_errors_count_as_cells_but_duplicates_do_not(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "R", tmp_path)
    tasks = [str(i) for i in range(6)]
    full = [(t, k) for t in tasks for k in (0, 1)]
    _run(tmp_path, "a", tasks, [0, 1], full)
    _run(tmp_path, "b", tasks, [0, 1], full[:-1], errors=[{"task_id": "5", "trial": 1, "error": "agent produced "
                                                                                              "malformed tool call"}])
    assert report._compare([("a", None)], [("b", None)], [1])["status"] == "done"
    _run(tmp_path, "c", tasks, [0, 1], full + [("0", 0)])
    out = report._compare([("a", None)], [("c", None)], [1])
    assert out["status"] == "incomplete" and out["cells"]["B"]["duplicates"] == ["c:0:0"]
