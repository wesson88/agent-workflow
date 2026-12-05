"""Reject an agent SHA unless the trusted remote wiring audit passed for it."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any, Callable


CONTEXT = "agent/wiring-audit"
WORKFLOW = "agent-wiring-audit.yml"
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# GitHub currently emits 40-hex SHA-1 commit refs for this repository.
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _api(path: str) -> Any:
    result = subprocess.run(
        ["gh", "api", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"gh api failed: {path}")
    return json.loads(result.stdout)


def verify_agent_audit(
    repo: str,
    *,
    sha: str,
    engine_repo: str = "wesson88/agent-workflow",
    api: Callable[[str], Any] = _api,
) -> tuple[bool, str]:
    if not _REPO_RE.fullmatch(repo) or not _REPO_RE.fullmatch(engine_repo):
        return False, "invalid repository name"
    sha = sha.lower()
    if not _SHA_RE.fullmatch(sha):
        return False, "invalid agent SHA"

    engine_sha = str(api(f"repos/{engine_repo}/commits/main")["sha"]).lower()
    if not _SHA_RE.fullmatch(engine_sha):
        return False, "invalid engine SHA"

    # GitHub's status-list endpoint includes creator and returns newest first.
    # 100 is its documented maximum page size, so a busy commit needs fewer requests.
    match = None
    page = 1
    while match is None:
        statuses = api(f"repos/{repo}/commits/{sha}/statuses?per_page=100&page={page}")
        if not isinstance(statuses, list):
            return False, "audit status response is invalid"
        match = next((item for item in statuses if item.get("context") == CONTEXT), None)
        if match is not None:
            break
        if len(statuses) < 100:
            return False, "audit status is missing"
        page += 1
    if match.get("state") != "success":
        return False, f"audit status is {match.get('state')}"
    if match.get("description") != f"engine={engine_sha}":
        return False, "audit engine revision is stale or unknown"
    if (match.get("creator") or {}).get("login") != "github-actions[bot]":
        return False, "audit status creator is untrusted"

    url = str(match.get("target_url") or "")
    run_match = re.fullmatch(
        rf"https://github\.com/{re.escape(repo)}/actions/runs/([0-9]+)", url,
        flags=re.IGNORECASE,
    )
    if run_match is None:
        return False, "audit run URL is invalid"
    expected_workflow = api(f"repos/{repo}/actions/workflows/{WORKFLOW}")
    run = api(f"repos/{repo}/actions/runs/{run_match.group(1)}")
    if run.get("workflow_id") != expected_workflow.get("id"):
        return False, "audit workflow identity does not match"
    if run.get("event") not in ("workflow_run", "workflow_dispatch"):
        return False, "audit run trigger is invalid"
    if run.get("conclusion") != "success" or run.get("head_branch") != "main":
        return False, "trusted audit run did not pass on main"
    if run.get("display_title") != f"Audit agent {sha}":
        return False, "audit run targets another SHA"
    jobs = api(f"repos/{repo}/actions/runs/{run_match.group(1)}/jobs").get("jobs", [])
    if not any(
        job.get("name") == f"Report engine {engine_sha}"
        and job.get("conclusion") == "success"
        for job in jobs
    ):
        return False, "audit run lacks matching engine proof"
    return True, f"agent SHA {sha} passed trusted audit with engine {engine_sha}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="private vault GitHub owner/repo")
    parser.add_argument("--sha", required=True, help="exact agent commit SHA to consume")
    parser.add_argument("--engine-repo", default="wesson88/agent-workflow")
    args = parser.parse_args(argv)
    try:
        ok, reason = verify_agent_audit(
            args.repo, sha=args.sha, engine_repo=args.engine_repo,
        )
    except (KeyError, ValueError, OSError, RuntimeError, json.JSONDecodeError) as exc:
        ok, reason = False, f"audit verification unavailable: {exc}"
    print(reason, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
