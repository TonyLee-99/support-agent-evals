import json

import pytest

import support_evals.bench.run as run


def test_resume_rejects_config_change(tmp_path, monkeypatch):
    """A run id is one configuration: resuming it with another model must not mix two arms in one file."""
    monkeypatch.setattr(run, "RESULTS", tmp_path)
    d = tmp_path / "r1"
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({"agent": "llm_agent", "split": "dev", "agent_model": "claude-haiku-5-5",
                                             "user_model": "claude-haiku-5-5", "nl_judge_model": "claude-haiku-5-5",
                                             "interface": "wrapper", "max_steps": 100}))
    with pytest.raises(SystemExit, match="different configuration"):
        run.main(["--agent", "llm_agent", "--split", "dev", "--tasks", "3", "--model", "claude-sonnet-5-5",
                  "--backend", "replay", "--run-id", "r1"])


@pytest.mark.parametrize("field,value", [("backend_arg", "anthropic"), ("source_sha256", "0" * 16),
                                         ("tau2_commit", "deadbeef")])
def test_codex2_resume_rejects_backend_or_source_change(tmp_path, monkeypatch, field, value):
    monkeypatch.setattr(run, "RESULTS", tmp_path)
    d = tmp_path / "r1"
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({"agent": "llm_agent", "split": "dev", "agent_model": "claude-haiku-5-5",
                                             "user_model": "claude-haiku-5-5", "nl_judge_model": "claude-haiku-5-5",
                                             "interface": "wrapper", "max_steps": 100, field: value}))
    with pytest.raises(SystemExit, match="different configuration"):
        run.main(["--agent", "llm_agent", "--split", "dev", "--tasks", "3", "--backend", "replay", "--run-id", "r1"])
