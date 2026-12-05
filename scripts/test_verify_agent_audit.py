"""A consumer trusts only the audited vault SHA from the default-branch workflow."""

import importlib.util
from pathlib import Path

import pytest

MODULE = Path(__file__).with_name("verify_agent_audit.py")
spec = importlib.util.spec_from_file_location("verify_agent_audit", MODULE)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

VAULT_SHA = "a" * 40
ENGINE_SHA = "b" * 40
REPO = "owner/vault"
ENGINE_REPO = "owner/engine"


def _responses():
    return {
        f"repos/{REPO}/git/ref/heads/agent": {"object": {"sha": VAULT_SHA}},
        f"repos/{ENGINE_REPO}/commits/main": {"sha": ENGINE_SHA},
        f"repos/{REPO}/commits/{VAULT_SHA}/statuses?per_page=100&page=1": [{
            "context": "agent/wiring-audit",
            "state": "success",
            "description": f"engine={ENGINE_SHA}",
            "creator": {"login": "github-actions[bot]"},
            "target_url": f"https://github.com/{REPO}/actions/runs/123",
        }],
        f"repos/{REPO}/commits/{VAULT_SHA}/status": {"statuses": [{"context": "agent/wiring-audit", "state": "success"}]},
        f"repos/{REPO}/actions/workflows/agent-wiring-audit.yml": {"id": 456},
        f"repos/{REPO}/actions/runs/123": {
            "workflow_id": 456,
            "event": "workflow_run",
            "conclusion": "success",
            "display_title": f"Audit agent {VAULT_SHA}",
            "head_branch": "main",
        },
        f"repos/{REPO}/actions/runs/123/jobs": {
            "jobs": [{"name": f"Report engine {ENGINE_SHA}", "conclusion": "success"}],
        },
    }


def _verify(responses):
    return audit.verify_agent_audit(
        REPO, sha=VAULT_SHA, engine_repo=ENGINE_REPO, api=lambda path: responses[path],
    )


def test_accepts_current_agent_tip_with_trusted_run():
    ok, reason = _verify(_responses())
    assert ok, reason


def test_rejects_missing_audit_status():
    responses = _responses()
    responses[f"repos/{REPO}/commits/{VAULT_SHA}/statuses?per_page=100&page=1"] = []
    ok, reason = _verify(responses)
    assert not ok and "status" in reason


def test_rejects_stale_engine_revision():
    responses = _responses()
    responses[f"repos/{REPO}/commits/{VAULT_SHA}/statuses?per_page=100&page=1"][0]["description"] = "engine=" + "c" * 40
    ok, reason = _verify(responses)
    assert not ok and "engine" in reason


def test_rejects_run_for_another_sha():
    responses = _responses()
    responses[f"repos/{REPO}/actions/runs/123"]["display_title"] = "Audit agent " + "c" * 40
    ok, reason = _verify(responses)
    assert not ok and "run" in reason


def test_rejects_run_from_wrong_workflow():
    responses = _responses()
    responses[f"repos/{REPO}/actions/runs/123"]["workflow_id"] = 999
    ok, reason = _verify(responses)
    assert not ok and "workflow" in reason


def test_rejects_status_claiming_new_engine_without_run_proof():
    responses = _responses()
    newer_engine = "c" * 40
    responses[f"repos/{ENGINE_REPO}/commits/main"]["sha"] = newer_engine
    responses[f"repos/{REPO}/commits/{VAULT_SHA}/statuses?per_page=100&page=1"][0]["description"] = f"engine={newer_engine}"
    ok, reason = _verify(responses)
    assert not ok and "engine" in reason


def test_cli_requires_exact_sha(monkeypatch):
    monkeypatch.setattr(audit, "verify_agent_audit", lambda *args, **kwargs: (True, "ok"))
    with pytest.raises(SystemExit) as exc:
        audit.main(["--repo", REPO])
    assert exc.value.code == 2


def test_rejects_newest_failure_even_if_older_status_passed():
    responses = _responses()
    statuses = responses[f"repos/{REPO}/commits/{VAULT_SHA}/statuses?per_page=100&page=1"]
    statuses.insert(0, {**statuses[0], "state": "failure"})
    ok, reason = _verify(responses)
    assert not ok and "failure" in reason
