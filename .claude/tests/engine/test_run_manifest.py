"""
test_run_manifest.py — 单次运行静态清单与开跑两级预检测试

覆盖：
- AGENT_ARTIFACT_CHECK=warn/off 写入清单但不作为本地拒跑条件
- 其余 wiring_audit strict 违规触发本地拒跑，且拒跑前立即刷盘 audit.jsonl
- --skip-wiring-audit 仅跳过本地，不自动取消 --require-remote-audit
- --require-remote-audit 遇 vault dirty 必拒跑；干净时按远端核验结果放行/拒跑
- slice_steps 切片、静态 active_gates / rule_refs / blocking lint 与 --task 技能预览
- run_chain.main --dry-run-manifest 预检失败返回非零码、通过返回 0
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine import (
    artifact_check,
    artifact_registry,
    audit,
    config,
    role_loader,
    run_chain,
    run_manifest,
    workflow,
)


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    vault = tmp_path / "vault"
    engine_dir = tmp_path / "engine"
    (engine_dir / ".claude").mkdir(parents=True)

    monkeypatch.setattr(config, "VAULT_ROOT", vault)
    monkeypatch.setattr(config, "PROJECT_ROOT", engine_dir)
    monkeypatch.setattr(role_loader, "VAULT_ROOT", vault)
    monkeypatch.setattr(role_loader, "role_genes_dir", lambda: vault / "00-系统" / "角色基因")
    monkeypatch.setattr(workflow, "VAULT_ROOT", vault)
    monkeypatch.setattr(artifact_registry, "VAULT_ROOT", vault)
    monkeypatch.setattr(artifact_check, "VAULT_ROOT", vault)
    monkeypatch.setattr(audit, "PROJECT_ROOT", engine_dir)
    monkeypatch.setattr("engine.obsidian_io.VAULT_ROOT", vault)
    from engine import wikilink, wiring_audit
    monkeypatch.setattr(wikilink, "VAULT_ROOT", vault)
    monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", tmp_path / "empty_contracts.yaml")
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    workflow.invalidate_cache()
    wikilink.invalidate_cache()

    _write(
        vault / "00-系统" / "产物注册表" / "_config.md",
        '---\nproj_roots:\n  se: "10-项目/{project}"\n---\n',
    )
    _write(
        vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
        '---\nartifact: PRD\ndomain: se\npath_template: "{proj_root}/PRD.md"\n'
        'format: md\nproducer: 架构师\nconsumers: [后端工程师]\n'
        'lint: music_final_suno_prompt\nlint_blocking: true\n---\n',
    )
    _write(
        vault / "00-系统" / "规则" / "se" / "规则A.md",
        "---\ntype: rule\napplies_to: [架构师]\n---\n# 规则A\n\n## 核心\n内容\n",
    )
    _write(
        vault / "00-系统" / "角色基因" / "se" / "角色-架构师.md",
        "---\nrole: 架构师\naliases: [architect]\ndomain: 技术开发\nmodel: codex-cli\n"
        'produces:\n  - "[[PRD]]"\n'
        'rule_refs:\n  - "[[规则A#核心]]"\n---\n# 架构师\n',
    )
    _write(
        vault / "00-系统" / "角色基因" / "se" / "角色-后端工程师.md",
        "---\nrole: 后端工程师\naliases: [dev_backend]\ndomain: 技术开发\nmodel: codex-cli\n"
        'consumes:\n  - "[[PRD]]"\nrule_refs: []\n---\n# 后端工程师\n',
    )
    _write(
        vault / "20-知识" / "角色技能" / "se" / "架构师" / "A01-架构设计.md",
        "---\ntype: skill\ntrigger:\n  always: false\n  keywords: [微服务]\n---\n# A01\n",
    )
    _write(
        vault / "00-系统" / "工作流模板" / "工作流-测试链.md",
        "---\ntype: workflow-template\nname: 测试链\ndomain: se\nhalt_on_failure: true\n"
        "steps:\n  - 架构师\n  - 后端工程师\n---\n# 测试链\n",
    )

    yield vault, engine_dir
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    workflow.invalidate_cache()
    wikilink.invalidate_cache()


def test_warn_or_off_artifact_check_does_not_block_local_preflight(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "warn")
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "a" * 40, "dirty": True, "dirty_count": 2, "origin_repo": "o/r"},
    )
    tpl = workflow.load_workflow("测试链")
    m = run_manifest.build_run_manifest(
        tpl, project="p", task="设计微服务架构",
        vault_root=vault, engine_root=engine_dir,
    )
    assert m["allowed_to_run"] is True, m["block_reasons"]
    assert m["artifact_check_mode"] == "warn"
    assert m["local_wiring_audit"]["passed"] is True
    assert m["vault_dirty"] is True and m["vault_dirty_count"] == 2
    assert m["engine_dirty"] is True and m["engine_dirty_count"] == 2
    # 静态快照含 blocking lint 与 --task 技能预览
    st0 = m["steps_static_snapshot"][0]
    assert st0["role"] == "架构师"
    assert st0["blocking_produce_lints_static"] == ["PRD:music_final_suno_prompt"]
    assert st0["task_only_skill_preview"] == [{"skill": "A01-架构设计", "reason": "keyword:微服务"}]


def test_local_strict_violation_blocks_and_flushes_audit(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    # 写入裸写门禁触发本地严格预检失败
    _write(
        vault / "00-系统" / "工作流模板" / "工作流-测试链.md",
        "---\ntype: workflow-template\nname: 测试链\ndomain: se\nhalt_on_failure: true\n"
        "steps:\n  - 架构师\n  - 后端工程师\n---\n# 测试链\n\n拆完必须跑审计。\n",
    )
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    tpl = workflow.load_workflow("测试链")
    m = run_manifest.build_run_manifest(
        tpl, project="p", task="t", dry_run=True,
        vault_root=vault, engine_root=engine_dir,
    )
    assert m["allowed_to_run"] is False
    assert m["local_wiring_audit"]["passed"] is False
    run_manifest.record_manifest(m)

    # 验证拒跑前已立即刷盘 audit.jsonl（不滞留内存缓冲）
    audit_file = engine_dir / ".claude" / "audit.jsonl"
    assert audit_file.is_file()
    entries = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(e.get("type") == "run_manifest" and e.get("allowed_to_run") is False for e in entries)


def test_skip_wiring_audit_does_not_cancel_require_remote_audit(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "b" * 40, "dirty": True, "dirty_count": 1, "origin_repo": "wesson88/general-os-system"},
    )
    tpl = workflow.load_workflow("测试链")
    # 即使传 skip_wiring_audit=True，require_remote_audit=True 遇 dirty 仍必须拒跑
    m = run_manifest.build_run_manifest(
        tpl, project="p", task="t",
        skip_wiring_audit=True, require_remote_audit=True,
        vault_root=vault, engine_root=engine_dir,
    )
    assert m["local_wiring_audit"]["skipped"] is True
    assert m["remote_audit"]["required"] is True
    assert m["remote_audit"]["passed"] is False
    assert "未提交改动" in (m["remote_audit"]["reason"] or "")
    assert m["allowed_to_run"] is False


def test_require_remote_audit_passes_when_clean_and_verified(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "c" * 40, "dirty": False, "dirty_count": 0, "origin_repo": "wesson88/general-os-system"},
    )
    tpl = workflow.load_workflow("测试链")
    seen: list[tuple] = []

    def fake_verify(repo, *, sha):
        seen.append((repo, sha))
        return True, "ok"

    m = run_manifest.build_run_manifest(
        tpl, project="p", task="t",
        start_from="后端工程师",
        require_remote_audit=True,
        vault_root=vault, engine_root=engine_dir,
        remote_verifier=fake_verify,
    )
    assert m["allowed_to_run"] is True, m["block_reasons"]
    assert m["remote_audit"]["passed"] is True
    assert seen == [("wesson88/general-os-system", "c" * 40)]
    # 切片复用 slice_steps，只剩第 2 步 后端工程师
    assert len(m["steps_static_snapshot"]) == 1
    assert m["steps_static_snapshot"][0]["role"] == "后端工程师"
    assert m["steps_static_snapshot"][0]["index"] == 2


def test_run_chain_dry_run_manifest_exit_codes(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setattr(run_chain, "list_human_gates", lambda project, status=None: [])
    monkeypatch.setattr(run_chain, "build_graph", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("dry-run 不应建图")))
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "d" * 40, "dirty": False, "dirty_count": 0, "origin_repo": "o/r"},
    )
    monkeypatch.setattr(run_manifest, "_load_remote_verifier", lambda: lambda repo, *, sha: (True, "ok"))

    # 通过时返回 0
    monkeypatch.setattr(
        "sys.argv",
        ["run_chain.py", "--workflow", "测试链", "--project", "p", "--task", "t", "--dry-run-manifest"],
    )
    assert run_chain.main() == 0

    # 本地预检失败时，dry-run 也返回 1
    _write(
        vault / "00-系统" / "工作流模板" / "工作流-测试链.md",
        "---\ntype: workflow-template\nname: 测试链\ndomain: se\nhalt_on_failure: true\n"
        "steps:\n  - 架构师\n---\n# 测试链\n\n裸写必跑。\n",
    )
    assert run_chain.main() == 1


def test_run_chain_requires_remote_audit_by_default(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setattr(run_chain, "list_human_gates", lambda project, status=None: [])
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "e" * 40, "dirty": False, "dirty_count": 0, "origin_repo": "o/r"},
    )
    monkeypatch.setattr(
        run_manifest, "_load_remote_verifier",
        lambda: lambda repo, *, sha: (False, "audit status is missing"),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["run_chain.py", "--workflow", "测试链", "--project", "p", "--task", "t", "--dry-run-manifest"],
    )
    assert run_chain.main() == 1
    entries = [json.loads(line) for line in (engine_dir / ".claude" / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert entries[-1]["remote_audit"]["required"] is True
    assert entries[-1]["remote_audit"]["passed"] is False
    assert isinstance(entries[-1]["run_id"], str) and entries[-1]["run_id"]


def test_local_unverified_dry_run_keeps_local_preflight_without_remote(isolated_env, monkeypatch):
    vault, engine_dir = isolated_env
    monkeypatch.setattr(run_chain, "list_human_gates", lambda project, status=None: [])
    monkeypatch.setattr(
        run_manifest, "_git_repo_state",
        lambda p: {"sha": "f" * 40, "dirty": True, "dirty_count": 1, "origin_repo": "o/r"},
    )
    monkeypatch.setattr(
        run_manifest, "_load_remote_verifier",
        lambda: (_ for _ in ()).throw(AssertionError("本地试跑不应访问远端")),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["run_chain.py", "--workflow", "测试链", "--project", "p", "--task", "t", "--dry-run-manifest", "--local-unverified"],
    )
    assert run_chain.main() == 0
    entries = [json.loads(line) for line in (engine_dir / ".claude" / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert entries[-1]["local_wiring_audit"]["passed"] is True
    assert entries[-1]["remote_audit"]["required"] is False
    assert entries[-1]["local_unverified"] is True
    assert "显式本地未验证试跑" in run_manifest.render_manifest_text(entries[-1])


def test_local_unverified_requires_no_git_sync_and_local_preflight(monkeypatch, capsys):
    monkeypatch.setattr(
        "sys.argv", ["run_chain.py", "--task", "t", "--local-unverified"],
    )
    with pytest.raises(SystemExit) as exc:
        run_chain.parse_chain_args()
    assert exc.value.code == 2
    assert "--skip-git" in capsys.readouterr().err

    monkeypatch.setattr(
        "sys.argv", ["run_chain.py", "--task", "t", "--local-unverified", "--skip-git", "--skip-wiring-audit"],
    )
    with pytest.raises(SystemExit) as exc:
        run_chain.parse_chain_args()
    assert exc.value.code == 2
    assert "不能跳过本地接线预检" in capsys.readouterr().err


def test_provider_capability_mismatch_blocks_preflight(isolated_env, monkeypatch):
    """角色基因声明 reasoning_effort 但所绑 provider 不支持时，wiring_audit 与开跑预检直接拒跑。"""
    vault, engine_dir = isolated_env
    _write(
        vault / "00-系统" / "角色基因" / "se" / "角色-架构师.md",
        "---\nrole: 架构师\naliases: [architect]\ndomain: 技术开发\nmodel: codex-cli\n"
        "reasoning_effort: low\n"
        'produces:\n  - "[[PRD]]"\n'
        'rule_refs:\n  - "[[规则A#核心]]"\n---\n# 架构师\n',
    )
    role_loader.invalidate_cache()
    tpl = workflow.load_workflow("测试链")
    m = run_manifest.build_run_manifest(
        tpl, project="p", task="t",
        vault_root=vault, engine_root=engine_dir,
    )
    assert m["allowed_to_run"] is False
    assert any("provider 能力不对齐" in v for v in m["local_wiring_audit"]["violations"])
