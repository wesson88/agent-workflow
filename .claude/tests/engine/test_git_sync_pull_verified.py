"""
test_git_sync_pull_verified.py — git_sync 受控消费 origin/agent 入口单测

覆盖：
- 远端 origin/agent 未通过可信审计 → pull_verified_agent 抛 AgentAuditRejectedError 且不动本地分支
- 远端 origin/agent 通过可信审计 → 执行 --ff-only 快进至精确已核验 SHA
- 工作区有未提交改动 → 拒绝拉取覆盖
- ensure_on_agent_branch 首次从 origin/agent 检出时未通过审计 → 同样拒绝隔离
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from engine import git_sync


def _cp(stdout: str = "", returncode: int = 0):
    return SimpleNamespace(stdout=stdout, returncode=returncode)


def test_pull_verified_agent_rejects_unverified_sha_without_touching_branch(monkeypatch):
    sha = "a" * 40
    cmds: list[tuple[str, ...]] = []

    def fake_run(*args, check=True, capture=False):
        cmds.append(args)
        if args[:2] == ("status", "--porcelain"):
            return _cp("")
        if args[:2] == ("fetch", "origin"):
            return _cp("")
        if args[:2] == ("rev-parse", "origin/agent"):
            return _cp(sha + "\n")
        if args[:3] == ("remote", "get-url", "origin"):
            return _cp("https://github.com/wesson88/general-os-system.git\n")
        raise AssertionError(f"未通过审计前不应执行写分支命令：{args}")

    monkeypatch.setattr(git_sync, "_run", fake_run)
    with pytest.raises(git_sync.AgentAuditRejectedError, match="audit status is missing"):
        git_sync.pull_verified_agent(
            verifier=lambda repo, *, sha: (False, "audit status is missing"),
        )
    assert not any(c[0] in ("merge", "switch") for c in cmds)


def test_pull_verified_agent_fast_forwards_to_exact_verified_sha(monkeypatch):
    sha = "b" * 40
    cmds: list[tuple[str, ...]] = []

    def fake_run(*args, check=True, capture=False):
        cmds.append(args)
        if args[:2] == ("status", "--porcelain"):
            return _cp("")
        if args[:2] == ("fetch", "origin"):
            return _cp("")
        if args[:2] == ("rev-parse", "origin/agent"):
            return _cp(sha + "\n")
        if args[:3] == ("remote", "get-url", "origin"):
            return _cp("git@github.com:wesson88/general-os-system.git\n")
        if args[:2] == ("branch", "--format=%(refname:short)"):
            return _cp("agent\nmain\n")
        if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return _cp("agent\n")
        if args[:3] == ("merge", "--ff-only", sha):
            return _cp("")
        raise AssertionError(f"意外 git 命令：{args}")

    monkeypatch.setattr(git_sync, "_run", fake_run)
    seen: list[tuple[str, str]] = []

    def ok_verifier(repo, *, sha):
        seen.append((repo, sha))
        return True, "ok"

    got = git_sync.pull_verified_agent(verifier=ok_verifier)
    assert got == sha
    assert seen == [("wesson88/general-os-system", sha)]
    assert ("merge", "--ff-only", sha) in cmds


def test_pull_verified_agent_blocks_dirty_worktree(monkeypatch):
    monkeypatch.setattr(git_sync, "_has_uncommitted", lambda: True)
    with pytest.raises(RuntimeError, match="未提交改动"):
        git_sync.pull_verified_agent(verifier=lambda repo, *, sha: (True, "ok"))


def test_ensure_on_agent_branch_verifies_remote_before_checkout(monkeypatch):
    sha = "c" * 40

    def fake_run(*args, check=True, capture=False):
        if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return _cp("main\n")
        if args[:2] == ("branch", "--format=%(refname:short)"):
            return _cp("main\n")
        if args[:2] == ("fetch", "origin"):
            return _cp("")
        if args[:3] == ("branch", "-r", "--format=%(refname:short)"):
            return _cp("origin/agent\norigin/main\n")
        if args[:2] == ("rev-parse", "origin/agent"):
            return _cp(sha + "\n")
        if args[:3] == ("remote", "get-url", "origin"):
            return _cp("https://github.com/wesson88/general-os-system.git\n")
        raise AssertionError(f"未通过审计不应检出：{args}")

    monkeypatch.setattr(git_sync, "_run", fake_run)
    with pytest.raises(git_sync.AgentAuditRejectedError, match="untrusted"):
        git_sync.ensure_on_agent_branch(
            verifier=lambda repo, *, sha: (False, "audit status creator is untrusted"),
        )


def test_ensure_on_agent_branch_verifies_existing_local_agent_before_switch(monkeypatch):
    sha = "d" * 40
    cmds: list[tuple[str, ...]] = []

    def fake_run(*args, check=True, capture=False):
        cmds.append(args)
        if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return _cp("main\n")
        if args[:2] == ("branch", "--format=%(refname:short)"):
            return _cp("agent\nmain\n")
        if args[:2] == ("rev-parse", "agent"):
            return _cp(sha + "\n")
        if args[:3] == ("remote", "get-url", "origin"):
            return _cp("https://github.com/wesson88/general-os-system.git\n")
        if args[:2] == ("switch", "agent"):
            return _cp("")
        raise AssertionError(f"意外 git 命令：{args}")

    monkeypatch.setattr(git_sync, "_run", fake_run)
    with pytest.raises(git_sync.AgentAuditRejectedError, match="audit status is missing"):
        git_sync.ensure_on_agent_branch(
            verifier=lambda repo, *, sha: (False, "audit status is missing"),
        )
    assert ("switch", "agent") not in cmds

    # 通过审计后允许切换
    cmds.clear()
    git_sync.ensure_on_agent_branch(verifier=lambda repo, *, sha: (True, "ok"))
    assert ("switch", "agent") in cmds


def test_ensure_on_agent_branch_verifies_when_already_on_agent(monkeypatch):
    sha = "e" * 40

    def fake_run(*args, check=True, capture=False):
        if args[:3] == ("rev-parse", "--abbrev-ref", "HEAD"):
            return _cp("agent\n")
        if args[:2] == ("rev-parse", "HEAD"):
            return _cp(sha + "\n")
        if args[:3] == ("remote", "get-url", "origin"):
            return _cp("https://github.com/wesson88/general-os-system.git\n")
        raise AssertionError(f"意外 git 命令：{args}")

    monkeypatch.setattr(git_sync, "_run", fake_run)
    with pytest.raises(git_sync.AgentAuditRejectedError, match="audit status is missing"):
        git_sync.ensure_on_agent_branch(
            verifier=lambda repo, *, sha: (False, "audit status is missing"),
        )
    # 审计通过后正常放行
    git_sync.ensure_on_agent_branch(verifier=lambda repo, *, sha: (True, "ok"))
