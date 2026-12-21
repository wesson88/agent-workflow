"""
test_wiring_audit.py — 引擎真实接线审计（零 LLM 成本）单元测试

覆盖：
- 工作流门禁识别：artifact_check、review（含 on_unmet）、contract_overrides 跳过标注
- 规则接线面：applies_to 已挂 / 部分挂 / 未挂缺口识别
- 技能召回面：always / keyword / manual_only 分类，以及 disable-model-invocation 冲突检出
- 产物注册表 lint 未注册检出
- CLI --strict 退出码与 --write-snapshot 落盘
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engine import artifact_check, artifact_registry, config, role_loader, wikilink, wiring_audit, workflow


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def mini_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """构造最小隔离 vault，避免依赖本机真实 vault 变动。"""
    monkeypatch.setattr(config, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(role_loader, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(role_loader, "role_genes_dir", lambda: tmp_path / "00-系统" / "角色基因")
    monkeypatch.setattr(workflow, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(artifact_registry, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(artifact_check, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wikilink, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr("engine.obsidian_io.VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", tmp_path / "empty_contracts.yaml")
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    wikilink.invalidate_cache()

    # 产物注册表
    _write(
        tmp_path / "00-系统" / "产物注册表" / "_config.md",
        '---\nproj_roots:\n  se: "10-项目/{project}"\n---\n',
    )
    _write(
        tmp_path / "00-系统" / "产物注册表" / "se" / "PRD.md",
        '---\nartifact: PRD\ndomain: se\npath_template: "{proj_root}/PRD.md"\n'
        'format: md\nproducer: 架构师\nconsumers: [后端工程师]\nlint: missing_lint\n---\n',
    )

    # 角色基因：架构师挂了规则 A；后端工程师没挂规则 A
    _write(
        tmp_path / "00-系统" / "角色基因" / "se" / "角色-架构师.md",
        "---\nrole: 架构师\naliases: [architect]\ndomain: 技术开发\nmodel: codex-cli\n"
        'produces:\n  - "[[PRD]]"\n'
        'rule_refs:\n  - "[[规则A#核心]]"\n---\n# 架构师\n',
    )
    _write(
        tmp_path / "00-系统" / "角色基因" / "se" / "角色-后端工程师.md",
        "---\nrole: 后端工程师\naliases: [dev_backend]\ndomain: 技术开发\nmodel: codex-cli\n"
        'consumes:\n  - "[[PRD]]"\n'
        "rule_refs: []\n---\n# 后端工程师\n",
    )

    # 规则：规则A 声明适用于 架构师 + 后端工程师（后端缺挂）；规则B 无引用孤岛
    _write(
        tmp_path / "00-系统" / "规则" / "se" / "规则A.md",
        "---\ntype: rule\napplies_to: [架构师, 后端工程师]\n---\n# 规则A\n\n## 核心\n内容\n",
    )
    _write(
        tmp_path / "00-系统" / "规则" / "se" / "规则B.md",
        "---\ntype: rule\napplies_to: [未定义角色]\n---\n# 规则B\n",
    )

    # 工作流模板：包含 review 与 contract_overrides 跳过，正文含一处未进 YAML 的门禁措辞
    _write(
        tmp_path / "00-系统" / "工作流模板" / "工作流-测试链.md",
        "---\ntype: workflow-template\nname: 测试链\ndomain: se\nhalt_on_failure: true\n"
        "steps:\n"
        "  - role: 架构师\n"
        "    review:\n"
        "      by: 批判者\n"
        "      max_rounds: 2\n"
        "      threshold: 80\n"
        "  - role: 后端工程师\n"
        "    contract_overrides:\n"
        "      input_contract:\n"
        "        task_source: module_manifest\n"
        "---\n# 测试链\n\n拆完必须跑双向审计。\n",
    )

    # 技能：1 条正常自动召回，1 条纯手动，1 条禁用冲突
    _write(
        tmp_path / "20-知识" / "角色技能" / "se" / "后端工程师" / "B01-正常.md",
        "---\ntype: skill\ntrigger:\n  always: false\n  keywords: [SQL]\n---\n# 正常\n",
    )
    _write(
        tmp_path / "20-知识" / "角色技能" / "se" / "后端工程师" / "B02-手动.md",
        "---\ntype: skill\ntrigger:\n  always: false\n  keywords: []\n---\n"
        "# 手动\ndisable-model-invocation: true\n",
    )
    _write(
        tmp_path / "20-知识" / "角色技能" / "se" / "后端工程师" / "B03-冲突.md",
        "---\ntype: skill\ntrigger:\n  always: false\n  keywords: [deploy]\n---\n"
        "# 冲突\n该技能设置 disable-model-invocation: true，禁止自动调用。\n",
    )

    yield tmp_path
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    wikilink.invalidate_cache()


def test_build_wiring_report_detects_all_gaps(mini_vault: Path):
    report = wiring_audit.build_wiring_report(mini_vault)

    # 1. 工作流门禁与 contract_overrides 契约校验
    assert len(report["workflows"]) == 1
    wf = report["workflows"][0]
    assert wf["name"] == "测试链"
    assert wf["skipped_artifact_check_steps"] == []
    assert wf["steps"][1]["artifact_check"] == "contract_active(c=contract,p=0)"
    assert any("review(by=批判者,threshold=80,max_rounds=2,on_unmet=halt)" in g for g in wf["steps"][0]["active_gates"])

    # 2. 规则接线面：规则A 部分挂载（后端缺挂），规则B 未挂载
    rs = report["rules"]["summary"]
    assert rs["total"] == 2
    assert rs["partially_wired"] == 1
    assert rs["unwired"] == 1
    assert len(rs["applies_to_gaps"]) == 1
    assert rs["applies_to_gaps"][0]["unwired_declared_roles"] == ["后端工程师"]

    # 3. 技能召回面与禁用冲突
    ss = report["skills"]["summary"]
    assert ss["total"] == 3
    assert ss["keyword_or_pattern"] == 2
    assert ss["manual_only"] == 1
    assert ss["policy_conflicts"] == 1
    assert report["skills"]["policy_conflicts"][0]["path"].endswith("B03-冲突.md")

    # 4. 产物注册表未注册 lint
    art = report["artifacts"]["summary"]
    assert art["total"] == 1
    assert art["unregistered_lints"] == 1

    # 5. 正文未进 YAML 的门禁措辞分类
    dg = report["doc_gates"]
    assert dg["summary"]["unlabeled"] == 1
    assert "必须跑" in dg["unlabeled"][0]["snippet"]


def test_strict_rejects_prompt_contract_without_validator(mini_vault: Path, monkeypatch: pytest.MonkeyPatch):
    """登记在 prompt_contracts.yaml 的硬编码契约，若产物注册表未挂校验器，--strict 必须拒跑。"""
    contracts_file = mini_vault / "prompt_contracts.yaml"
    _write(
        contracts_file,
        "contracts:\n"
        "  - role: 架构师\n"
        "    artifact: PRD\n"
        "    expected_lint: music_final_suno_prompt\n"
        "    prompt_structure: '## PRD'\n"
        "    require_blocking: true\n",
    )
    monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", contracts_file)
    # 去掉 PRD 的 lint 后，prompt_contracts 应检出缺校验器并触发 strict 违规
    _write(
        mini_vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
        '---\nartifact: PRD\ndomain: se\npath_template: "{proj_root}/PRD.md"\n'
        'format: md\nproducer: 架构师\nconsumers: [后端工程师]\n---\n',
    )
    artifact_registry.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["prompt_contracts"]["summary"]["issues"] == 1
    assert "未在注册表挂接 lint 校验器" in report["prompt_contracts"]["issues"][0]["reason"]
    assert any("硬编码输出契约缺校验器" in v for v in wiring_audit.strict_violations(report))


def test_new_producing_subprocess_role_requires_contract(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    skill = tmp_path / ".claude" / "skills" / "new_producer"
    skill.mkdir(parents=True)
    (skill / "main.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(wiring_audit.config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(wiring_audit.workflow, "role_to_skill_dir", lambda name: "new_producer")
    monkeypatch.setattr(wiring_audit.artifact_registry, "load_registry", lambda: {})
    role = SimpleNamespace(name="新产出角色", executor="subprocess", produces=["产物"])
    report = wiring_audit._audit_prompt_contracts([role], tmp_path)
    assert any("新增有产物 subprocess 角色未登记" in issue["reason"]
               for issue in report["issues"])


def test_registered_contract_requires_runtime_prompt_structure(mini_vault: Path, monkeypatch):
    contracts_file = mini_vault / "contracts_without_structure.yaml"
    contracts_file.write_text(
        "contracts:\n  - role: 架构师\n    artifact: PRD\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", contracts_file)
    report = wiring_audit.build_wiring_report(mini_vault)
    assert any("prompt_structure" in issue["reason"]
               for issue in report["prompt_contracts"]["issues"])


def test_strict_mode_and_snapshot_write(mini_vault: Path):
    rc = wiring_audit.main(["--format", "json", "--strict", "--write-snapshot"])
    assert rc == 1
    snap = mini_vault / "00-系统" / ".runtime-state" / "wiring-snapshot.json"
    assert snap.is_file()
    data = json.loads(snap.read_text(encoding="utf-8"))
    assert data["skills"]["summary"]["policy_conflicts"] == 1


def test_strict_mode_blocks_on_rule_gap_alone(mini_vault: Path):
    """即使没有技能冲突和未注册 lint，仅存在 applies_to 缺挂时 --strict 也返回 1。"""
    (mini_vault / "20-知识" / "角色技能" / "se" / "后端工程师" / "B03-冲突.md").unlink()
    _write(
        mini_vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
        '---\nartifact: PRD\ndomain: se\npath_template: "{proj_root}/PRD.md"\n'
        'format: md\nproducer: 架构师\nconsumers: [后端工程师]\n---\n',
    )
    artifact_registry.invalidate_cache()
    assert wiring_audit.main(["--format", "json", "--strict"]) == 1

    # 补齐后端工程师的 rule_refs 后，因工作流正文仍有裸写门禁，--strict 仍拦
    _write(
        mini_vault / "00-系统" / "角色基因" / "se" / "角色-后端工程师.md",
        "---\nrole: 后端工程师\naliases: [dev_backend]\ndomain: 技术开发\nmodel: codex-cli\n"
        'consumes:\n  - "[[PRD]]"\n'
        'rule_refs:\n  - "[[规则A#核心]]"\n---\n# 后端工程师\n',
    )
    role_loader.invalidate_cache()
    assert wiring_audit.main(["--format", "json", "--strict"]) == 1

    # 给正文门禁补上合法归属标签后，--strict 归零放行
    _write(
        mini_vault / "00-系统" / "工作流模板" / "工作流-测试链.md",
        "---\ntype: workflow-template\nname: 测试链\ndomain: se\nhalt_on_failure: true\n"
        "steps:\n"
        "  - role: 架构师\n"
        "    review:\n"
        "      by: 批判者\n"
        "      max_rounds: 2\n"
        "      threshold: 80\n"
        "  - role: 后端工程师\n"
        "    contract_overrides:\n"
        "      input_contract:\n"
        "        task_source: module_manifest\n"
        "---\n# 测试链\n\n[人工/会话门禁] 拆完必须跑双向审计。\n",
    )
    assert wiring_audit.main(["--format", "json", "--strict"]) == 0


def test_strict_rejects_unresolved_rule_section(mini_vault: Path):
    role = mini_vault / "00-系统" / "角色基因" / "se" / "角色-架构师.md"
    role.write_text(role.read_text(encoding="utf-8").replace("规则A#核心", "规则A#不存在"), encoding="utf-8")
    role_loader.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["rules"]["summary"]["unresolved_refs"]


def test_strict_rejects_disabled_artifact_check(mini_vault: Path, monkeypatch):
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "off")
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["artifact_check_mode"] == "off"
    assert report["workflows"][0]["steps"][0]["artifact_check"].startswith("disabled")


def test_registered_doc_gate_requires_a_real_lint(mini_vault: Path):
    note = mini_vault / "00-系统" / "工作流模板" / "工作流-测试链.md"
    note.write_text(
        note.read_text(encoding="utf-8") + "\n[产物注册表门禁] lint: ghost_lint，判本步失败。\n",
        encoding="utf-8",
    )
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["doc_gates"]["summary"]["invalid_registered_ref"] == 1


def test_mixed_manual_and_machine_gate_tags_are_rejected(mini_vault: Path):
    note = mini_vault / "00-系统" / "工作流模板" / "工作流-测试链.md"
    note.write_text(
        note.read_text(encoding="utf-8")
        + "\n[人工/会话门禁] [产物注册表门禁] lint: ghost_lint，必须校验。\n",
        encoding="utf-8",
    )
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["doc_gates"]["summary"]["invalid_registered_ref"] == 1


def test_registered_heading_does_not_authorize_extra_gate(mini_vault: Path):
    registry = mini_vault / "00-系统" / "产物注册表" / "se" / "PRD.md"
    registry.write_text(
        registry.read_text(encoding="utf-8").replace(
            "lint: missing_lint\n", "lint: music_final_suno_prompt\nlint_blocking: true\n"
        ), encoding="utf-8",
    )
    artifact_registry.invalidate_cache()
    note = mini_vault / "00-系统" / "工作流模板" / "工作流-测试链.md"
    note.write_text(
        note.read_text(encoding="utf-8").replace(
            "拆完必须跑双向审计。",
            "## [产物注册表门禁] lint: music_final_suno_prompt\n必须跑未登记的额外硬校验。",
        ), encoding="utf-8",
    )
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["doc_gates"]["summary"]["registered_ref"] == 1
    assert report["doc_gates"]["summary"]["unlabeled"] == 1


def test_strict_rejects_empty_vault(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    monkeypatch.setattr(config, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(role_loader, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(role_loader, "role_genes_dir", lambda: tmp_path / "00-系统" / "角色基因")
    monkeypatch.setattr(workflow, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(artifact_registry, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(artifact_check, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wikilink, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr("engine.obsidian_io.VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", tmp_path / "empty_contracts.yaml")
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    wikilink.invalidate_cache()
    try:
        assert wiring_audit.main(["--strict", "--format", "json"]) == 1
    finally:
        role_loader.invalidate_cache()
        artifact_registry.invalidate_cache()
        wikilink.invalidate_cache()


def _clean_mini_vault(mini_vault: Path):
    skill = next(mini_vault.rglob("B03-*.md"))
    skill.unlink()
    registry = next(mini_vault.rglob("PRD.md"))
    registry.write_text(
        registry.read_text(encoding="utf-8").replace("lint: missing_lint\n", ""),
        encoding="utf-8",
    )
    artifact_registry.invalidate_cache()
    role = next(mini_vault.rglob("角色-后端工程师.md"))
    role.write_text(
        role.read_text(encoding="utf-8").replace(
            "rule_refs: []", 'rule_refs:\n  - "[[规则A#核心]]"'
        ), encoding="utf-8",
    )
    role_loader.invalidate_cache()
    note = next(mini_vault.rglob("工作流-测试链.md"))
    note.write_text(
        note.read_text(encoding="utf-8").replace(
            "拆完必须跑",
            "[人工/会话门禁] 拆完必须跑",
        ), encoding="utf-8",
    )
    return role, note, registry


@pytest.mark.parametrize("kind", ["role", "workflow", "rule", "skill", "artifact"])
def test_strict_rejects_partially_skipped_sources(mini_vault: Path, kind: str):
    role, note, registry = _clean_mini_vault(mini_vault)
    assert wiring_audit.main(["--strict", "--format", "json"]) == 0

    if kind == "role":
        bad = role.parent / "角色-Broken.md"
    elif kind == "workflow":
        bad = note.parent / "工作流-Broken.md"
    elif kind == "rule":
        bad = next(mini_vault.rglob("规则A.md")).parent / "规则Broken.md"
    elif kind == "skill":
        bad = next(mini_vault.rglob("B01-*.md")).parent / "B04-Broken.md"
    else:
        bad = registry.parent / "Broken.md"
    bad.write_text("---\nname: [\n---\n", encoding="utf-8")
    role_loader.invalidate_cache()
    workflow.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert any(str(bad.relative_to(mini_vault)).replace("\\", "/") == path
               for path in report["source_coverage"]["skipped"])
    assert wiring_audit.main(["--strict", "--format", "json"]) == 1


def test_strict_rejects_unregistered_role_artifact(mini_vault: Path):
    _clean_mini_vault(mini_vault)
    assert wiring_audit.main(["--strict", "--format", "json"]) == 0
    role = next(mini_vault.rglob("角色-架构师.md"))
    role.write_text(
        role.read_text(encoding="utf-8").replace("[[PRD]]", "[[ghost]]"),
        encoding="utf-8",
    )
    role_loader.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["artifacts"]["summary"]["unregistered_role_refs"] == 1
    assert wiring_audit.main(["--strict", "--format", "json"]) == 1


def test_step_skills_strict_rejects_missing_and_reports_redundancy_and_promotion(mini_vault: Path):
    _, wf_note, _ = _clean_mini_vault(mini_vault)
    # mini_vault 已有 角色-架构师（se/架构师）与 20-知识/角色技能/se/后端工程师/B01-示例.md
    # 在 se/架构师 下准备一条普通技能与一条 always 技能
    arch_skill_dir = mini_vault / "20-知识" / "角色技能" / "se" / "架构师"
    arch_skill_dir.mkdir(parents=True, exist_ok=True)
    (arch_skill_dir / "A01-常驻.md").write_text(
        "---\ntype: skill\nrole: 架构师\nskill_id: A01\ncreated: '2026-12-07'\n"
        "trigger:\n  always: true\n  keywords: []\n---\n\n# A01\n",
        encoding="utf-8",
    )
    (arch_skill_dir / "A02-步骤级.md").write_text(
        "---\ntype: skill\nrole: 架构师\nskill_id: A02\ncreated: '2026-12-07'\n"
        "trigger:\n  always: false\n  keywords: [测试词]\n---\n\n# A02\n",
        encoding="utf-8",
    )

    # 1. 不存在的步骤技能 → --strict 阻断
    wf_note.write_text(
        "---\ntype: workflow-template\nname: 测试链\ndomain: 技术开发\nhalt_on_failure: true\n"
        "steps:\n  - role: 架构师\n    skills:\n      - '[[A99-不存在]]'\n---\n\n# 测试链\n",
        encoding="utf-8",
    )
    workflow.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["step_skills"]["summary"]["issues"] == 1
    assert wiring_audit.main(["--strict", "--format", "json"]) == 1

    # 2. 合法步骤技能 + 与 always 冗余 + 跨 2 条工作流全覆盖触发候选升级提示（均 advisory，不阻断）
    wf_note.write_text(
        "---\ntype: workflow-template\nname: 测试链\ndomain: 技术开发\nhalt_on_failure: true\n"
        "steps:\n  - role: 架构师\n    skills:\n      - '[[A01-常驻]]'\n      - '[[A02-步骤级]]'\n---\n\n# 测试链\n",
        encoding="utf-8",
    )
    wf_note2 = wf_note.parent / "工作流-测试链二.md"
    wf_note2.write_text(
        "---\ntype: workflow-template\nname: 测试链二\ndomain: 技术开发\nhalt_on_failure: true\n"
        "steps:\n  - role: 架构师\n    skills:\n      - '[[A02-步骤级]]'\n---\n\n# 测试链二\n",
        encoding="utf-8",
    )
    workflow.invalidate_cache()
    report = wiring_audit.build_wiring_report(mini_vault)
    assert report["step_skills"]["summary"]["issues"] == 0
    assert report["step_skills"]["summary"]["redundant_with_always"] == 1
    assert report["step_skills"]["summary"]["promotion_candidates"] == 1
    assert report["step_skills"]["promotion_candidates"][0]["skill"] == "A02-步骤级"
    assert wiring_audit.main(["--strict", "--format", "json"]) == 0


def test_provider_alignment_checks_adapter_reasoning_effort_and_deprecated_warnings(tmp_path):
    from types import SimpleNamespace

    # 1. 域 adapter 覆写 model 不支持 role.reasoning_effort -> blocking issue
    adapter_dir = tmp_path / "00-系统" / "规则" / "video"
    adapter_dir.mkdir(parents=True)
    (adapter_dir / "用户体验者-视角.md").write_text(
        "---\nmodel: gemini-3.6-flash\n---\n\n# 视角\n",
        encoding="utf-8",
    )
    role_with_effort = SimpleNamespace(
        name="用户体验者",
        model="gemini-4-neon",
        reasoning_effort="low",
        vision_inputs=(),
    )
    res = wiring_audit._audit_provider_alignment([role_with_effort], tmp_path)
    assert any(
        i["kind"] == "unsupported_reasoning_effort" and i["role"] == "用户体验者(video)"
        for i in res["issues"]
    )

    # 2. 引用结构化 deprecated: true 的 provider -> warnings 提示但不进 blocking issues
    role_deprecated = SimpleNamespace(
        name="旧角色",
        model="gemini-3.5-flash",
        reasoning_effort=None,
        vision_inputs=(),
    )
    res_dep = wiring_audit._audit_provider_alignment([role_deprecated], tmp_path)
    assert res_dep["issues"] == []
    assert len(res_dep["warnings"]) == 1
    assert res_dep["warnings"][0]["kind"] == "deprecated_model"
    assert "gemini-3.6-flash" in res_dep["warnings"][0]["reason"]


def test_discussion_node_speak_forwards_reasoning_effort_and_budget(monkeypatch):
    from types import SimpleNamespace
    from engine.graph import discussion

    captured = {}
    fake_role = SimpleNamespace(
        name="创意发散者",
        model="gemini-4-neon",
        max_tokens=8192,
        budget_input_tokens=45000,
        reasoning_effort="medium",
    )
    monkeypatch.setattr(discussion, "load_role", lambda _: fake_role)
    monkeypatch.setattr(discussion, "load_domain_adapter_meta", lambda *_: {})
    monkeypatch.setattr(discussion, "_build_speaker_prompt", lambda *_: ("sys", "usr", []))

    def fake_call_llm(sys_p, usr_p, **kwargs):
        captured.update(kwargs)
        return "发言内容"

    monkeypatch.setattr(discussion, "call_llm", fake_call_llm)
    state = {
        "next_speaker": "创意发散者",
        "current_round": 0,
        "domain": "se",
        "project": "demo",
        "task": "t",
        "topic": "top",
        "participants": ["创意发散者"],
        "messages": [],
    }
    discussion._node_speak(state)
    assert captured["model"] == "gemini-4-neon"
    assert captured["input_budget"] == 45000
    assert captured["role_name"] == "创意发散者"
    assert captured["reasoning_effort"] == "medium"
