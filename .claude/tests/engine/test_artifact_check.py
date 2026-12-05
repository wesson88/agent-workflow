"""
test_artifact_check.py — 产物注册表 v0.3 校验模式 + v0.4 fail 全量化

覆盖：
- check_mode：默认 fail（v0.4）/ off / warn / 非法值降级默认
- _gaps 消费端：命中 / 必需缺失、未登记 ID 或注册表不可用时阻断 / 可选声明仅告警 / {role} 与 {n} 绑定
- _gaps 产出端：通配 glob 命中 / lint 分发(advisory)
- optional 声明（`?` 后缀）：缺失降 advisory 不拦；_parse_artifact_decl 解析
- run_check：off 短路 / 角色无声明 no-op / audit 事件含 blocking+advisory
- invoke_role 接线：fail 模式消费缺口 → permanent_failed rc=-3 不起 subprocess；
  warn 模式照常；fail 模式产出缺口 → success 降 failed；
  contract_overrides 非空时按覆盖侧契约展开校验，未覆盖侧继续静态检查
"""

from __future__ import annotations

from pathlib import Path

import pytest

from engine import artifact_check as ac
from engine import artifact_registry as ar
from engine.artifact_check import check_mode, run_check, _gaps


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


_CONFIG = """---
proj_roots:
  se: "10-项目/{project}"
  music: "10-项目/music/{project}"
---
"""


def _entry(artifact="PRD", domain="se", tpl="{proj_root}/PRD.md",
           fmt="md", producer="产品经理", extra="") -> str:
    return (
        f"---\nartifact: {artifact}\ndomain: {domain}\n"
        f'path_template: "{tpl}"\nformat: {fmt}\nproducer: {producer}\n{extra}---\n\n正文\n'
    )


@pytest.fixture
def check_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ar, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(ac, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr("engine.obsidian_io.VAULT_ROOT", tmp_path)
    ar.invalidate_cache()
    _write(tmp_path / "00-系统" / "产物注册表" / "_config.md", _CONFIG)
    yield tmp_path
    ar.invalidate_cache()


class TestCheckMode:
    @pytest.mark.parametrize("raw,expected", [
        (None, "fail"),          # v0.4 全量化默认
        ("off", "off"), ("warn", "warn"), ("fail", "fail"),
        ("FAIL", "fail"), ("bogus", "fail"),
    ])
    def test_modes(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv("AGENT_ARTIFACT_CHECK", raising=False)
        else:
            monkeypatch.setenv("AGENT_ARTIFACT_CHECK", raw)
        assert check_mode() == expected


class TestConsumeGaps:
    def test_hit(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
        _write(check_vault / "10-项目" / "demo" / "PRD.md", "内容")
        assert _gaps("架构师", ("PRD",), "demo", phase="consume") == ([], [])

    def test_missing_is_blocking(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
        blocking, advisory = _gaps("架构师", ("PRD",), "demo", phase="consume")
        assert len(blocking) == 1 and "实例缺失" in blocking[0]
        assert advisory == []

    def test_role_placeholder_binds_consumer(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "music" / "给音乐角色.md",
               _entry(artifact="给音乐角色", domain="music",
                      tpl="{proj_root}/指令/给{role}.md", producer="制作人"))
        _write(check_vault / "10-项目" / "music" / "湖向" / "指令" / "给作曲.md", "指令")
        assert _gaps("作曲", ("给音乐角色",), "湖向", phase="consume") == ([], [])
        blocking, _ = _gaps("作词", ("给音乐角色",), "湖向", phase="consume")
        assert len(blocking) == 1 and "给作词.md" in blocking[0]

    def test_n_placeholder_globs(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "给后端任务卡.md",
               _entry(artifact="给后端任务卡",
                      tpl="{proj_root}/指令/给后端-T{n}.md", producer="技术主管"))
        blocking, _ = _gaps("后端工程师", ("给后端任务卡",), "demo", phase="consume")
        assert len(blocking) == 1
        _write(check_vault / "10-项目" / "demo" / "指令" / "给后端-T01.md", "任务")
        assert _gaps("后端工程师", ("给后端任务卡",), "demo",
                     phase="consume") == ([], [])

    def test_unregistered_required_id_is_blocking(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
        blocking, advisory = _gaps("架构师", ("不存在",), "demo", phase="consume")
        assert len(blocking) == 1
        assert advisory == []
        assert "未注册" in blocking[0]

    def test_unregistered_optional_id_stays_advisory(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
        blocking, advisory = _gaps(
            "checker", ("ghost",), "demo", phase="consume",
            optional=frozenset({"ghost"}),
        )
        assert blocking == []
        assert len(advisory) == 1 and "ghost" in advisory[0]

    def test_registry_absent_with_required_id_is_blocking(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ar, "VAULT_ROOT", tmp_path)
        monkeypatch.setattr(ac, "VAULT_ROOT", tmp_path)
        ar.invalidate_cache()
        blocking, advisory = _gaps("架构师", ("PRD",), "demo", phase="consume")
        assert len(blocking) == 1
        assert advisory == []
        assert "检查无法执行" in blocking[0]
        ar.invalidate_cache()


class TestProduceGaps:
    def test_wildcard_glob_any_instance(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "music" / "给音乐角色.md",
               _entry(artifact="给音乐角色", domain="music",
                      tpl="{proj_root}/指令/给{role}.md", producer="制作人"))
        blocking, _ = _gaps("制作人", ("给音乐角色",), "湖向", phase="produce")
        assert len(blocking) == 1 and "实例缺失" in blocking[0]
        _write(check_vault / "10-项目" / "music" / "湖向" / "指令" / "给编曲.md", "x")
        assert _gaps("制作人", ("给音乐角色",), "湖向", phase="produce") == ([], [])

    def test_lint_dispatch_is_advisory(self, check_vault, monkeypatch):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
               _entry(extra="lint: nonempty\n"))
        _write(check_vault / "10-项目" / "demo" / "PRD.md", "   ")
        monkeypatch.setitem(
            ac._LINTS, "nonempty",
            lambda content: ["内容为空"] if not content.strip() else [],
        )
        blocking, advisory = _gaps("产品经理", ("PRD",), "demo", phase="produce")
        assert blocking == []
        assert len(advisory) == 1 and "lint(nonempty)" in advisory[0]

    def test_unknown_lint_name_is_advisory(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
               _entry(extra="lint: ghost\n"))
        _write(check_vault / "10-项目" / "demo" / "PRD.md", "内容")
        blocking, advisory = _gaps("产品经理", ("PRD",), "demo", phase="produce")
        assert blocking == []
        assert len(advisory) == 1 and "未在 _LINTS 注册" in advisory[0]

    def test_blocking_lint_routes_issues_to_blocking(self, check_vault, monkeypatch):
        """lint_blocking: true 时，lint 问题进 blocking 而不是 advisory。"""
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md",
               _entry(extra="lint: nonempty\nlint_blocking: true\n"))
        _write(check_vault / "10-项目" / "demo" / "PRD.md", "   ")
        monkeypatch.setitem(
            ac._LINTS, "nonempty",
            lambda content: ["内容为空"] if not content.strip() else [],
        )
        blocking, advisory = _gaps("产品经理", ("PRD",), "demo", phase="produce")
        assert advisory == []
        assert len(blocking) == 1 and "lint(nonempty)" in blocking[0]

    def test_music_final_suno_prompt_lint_uses_effective_style_hard_chars(self, check_vault, monkeypatch):
        """music_final_suno_prompt 必须读项目生效的 style_hard_chars，而不是写死 1000。"""
        _write(
            check_vault / "00-系统" / "产物注册表" / "music" / "final-Suno-prompt.md",
            _entry(
                artifact="final-Suno-prompt", domain="music",
                tpl="{proj_root}/final-Suno-prompt.md", producer="音乐总监",
                extra="lint: music_final_suno_prompt\nlint_blocking: true\n",
            ),
        )
        _write(
            check_vault / "00-系统" / "可执行技能" / "lyrics-audit" / "scripts" / "lyrics_audit.py",
            "def validate_prompt_lyrics(path):\n    return {'valid': True, 'issues': []}\n",
        )
        _write(
            check_vault / "10-项目" / "music" / "demo" / "final-Suno-prompt.md",
            "## Style\n```\n" + ("a" * 60) + "\n```\n",
        )
        monkeypatch.setattr(
            "engine.music_policy_bridge.resolve_project_music_policy",
            lambda proj: {"values": {"style_hard_chars": {"value": 50}}},
        )
        blocking, advisory = _gaps("音乐总监", ("final-Suno-prompt",), "demo", phase="produce")
        assert advisory == []
        assert len(blocking) == 1 and "超项目生效硬上限 50" in blocking[0]


class TestOptional:
    """v0.4：`?` 后缀声明缺失 → advisory 不拦。"""

    def test_optional_missing_is_advisory(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "music" / "反馈分诊.md",
               _entry(artifact="反馈分诊", domain="music",
                      tpl="{proj_root}/反馈分诊.md", producer="音乐总监"))
        blocking, advisory = _gaps(
            "音乐总监", ("反馈分诊",), "湖向", phase="produce",
            optional=frozenset({"反馈分诊"}),
        )
        assert blocking == []
        assert len(advisory) == 1 and "optional，不拦" in advisory[0]

    def test_required_still_blocks_alongside_optional(self, check_vault):
        _write(check_vault / "00-系统" / "产物注册表" / "music" / "创作vision.md",
               _entry(artifact="创作vision", domain="music",
                      tpl="{proj_root}/创作 vision.md", producer="音乐总监"))
        _write(check_vault / "00-系统" / "产物注册表" / "music" / "反馈分诊.md",
               _entry(artifact="反馈分诊", domain="music",
                      tpl="{proj_root}/反馈分诊.md", producer="音乐总监"))
        blocking, advisory = _gaps(
            "音乐总监", ("创作vision", "反馈分诊"), "湖向", phase="produce",
            optional=frozenset({"反馈分诊"}),
        )
        assert len(blocking) == 1 and "创作vision" in blocking[0]
        assert len(advisory) == 1 and "反馈分诊" in advisory[0]

    def test_parse_artifact_decl(self):
        from engine.role_loader import _parse_artifact_decl

        ids, optional = _parse_artifact_decl(
            ["[[创作vision]]", "[[反馈分诊]]?", "[[final-Suno-prompt]] ?"])
        assert ids == ("创作vision", "反馈分诊", "final-Suno-prompt")
        assert optional == frozenset({"反馈分诊", "final-Suno-prompt"})
        assert _parse_artifact_decl(None) == ((), frozenset())


class _StubRole:
    name = "架构师"
    consumes = ("PRD",)
    produces = ()
    optional_consumes = frozenset()
    optional_produces = frozenset()


class TestRunCheck:
    def test_off_short_circuits(self, monkeypatch):
        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "off")
        assert run_check("consume", "架构师", "demo") == ("off", [])

    def test_no_declarations_noop(self, check_vault, monkeypatch):
        class Bare:
            name = "无声明"
            consumes = ()
            produces = ()
            optional_consumes = frozenset()
            optional_produces = frozenset()

        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "warn")
        monkeypatch.setattr("engine.role_loader.load_role", lambda n: Bare())
        mode, issues = run_check("consume", "无声明", "demo")
        assert mode == "warn" and issues == []

    def test_warn_emits_audit_with_split(self, check_vault, monkeypatch):
        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "warn")
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
        monkeypatch.setattr("engine.role_loader.load_role", lambda n: _StubRole())
        events: list[dict] = []
        monkeypatch.setattr("engine.audit.append_audit", events.append)
        mode, blocking = run_check("consume", "架构师", "demo")
        assert mode == "warn" and len(blocking) == 1
        assert events and events[0]["type"] == "artifact_check"
        assert events[0]["blocking"] == blocking
        assert events[0]["advisory"] == []

    def test_fail_returns_only_blocking(self, check_vault, monkeypatch):
        """optional 缺失不出现在 run_check 返回值里（fail 也不拦）。"""
        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
        _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())

        class OptRole:
            name = "架构师"
            consumes = ("PRD",)
            produces = ()
            optional_consumes = frozenset({"PRD"})
            optional_produces = frozenset()

        monkeypatch.setattr("engine.role_loader.load_role", lambda n: OptRole())
        mode, blocking = run_check("consume", "架构师", "demo")
        assert mode == "fail" and blocking == []


class TestInvokeRoleWiring:
    @pytest.fixture
    def fake_skill(self, tmp_path, monkeypatch):
        from engine import role_invoke as ri

        skill_dir = tmp_path / ".claude" / "skills" / "dev_backend"
        skill_dir.mkdir(parents=True)
        (skill_dir / "main.py").write_text("print('ok')", encoding="utf-8")
        monkeypatch.setattr(ri, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(
            "engine.workflow.role_to_skill_dir", lambda name: "dev_backend")
        calls: list[dict] = []

        class FakeCompleted:
            returncode = 0

        def fake_run(argv, env=None, timeout=None):
            calls.append({"argv": argv})
            return FakeCompleted()

        monkeypatch.setattr(ri.subprocess, "run", fake_run)
        return calls

    def test_fail_mode_blocks_before_spawn(self, fake_skill, monkeypatch):
        from engine.role_invoke import RoleInvocation, invoke_role

        monkeypatch.setattr(
            "engine.artifact_check.run_check",
            lambda phase, role, project: ("fail", [f"{role}.{phase}: 缺"]),
        )
        result = invoke_role(RoleInvocation(role="后端工程师", task="t", project="p"))
        assert result.status == "permanent_failed"
        assert result.returncode == -3
        assert "消费端产物缺失" in (result.error or "")
        assert fake_skill == []  # subprocess 未启动

    def test_warn_mode_proceeds(self, fake_skill, monkeypatch):
        from engine.role_invoke import RoleInvocation, invoke_role

        monkeypatch.setattr(
            "engine.artifact_check.run_check",
            lambda phase, role, project: ("warn", [f"{role}.{phase}: 缺"]),
        )
        result = invoke_role(RoleInvocation(role="后端工程师", task="t", project="p"))
        assert result.ok and len(fake_skill) == 1

    def test_fail_mode_demotes_success_on_produce_gap(self, fake_skill, monkeypatch):
        from engine.role_invoke import RoleInvocation, invoke_role

        def selective(phase, role, project):
            if phase == "produce":
                return "fail", [f"{role}.produce: 缺"]
            return "fail", []

        monkeypatch.setattr("engine.artifact_check.run_check", selective)
        result = invoke_role(RoleInvocation(role="后端工程师", task="t", project="p"))
        assert result.status == "failed"
        assert not result.ok
        assert result.returncode == -4
        assert "产出端产物缺失" in (result.error or "")
        assert len(fake_skill) == 1

    def test_node_halts_when_produce_check_fails(self, fake_skill, monkeypatch):
        """产出端缺失必须真实阻断工作流节点（不再以 rc=0 放行）。"""
        from engine.graph.nodes import make_role_node

        def selective(phase, role, project):
            if phase == "produce":
                return "fail", [f"{role}.produce: 缺"]
            return "fail", []

        monkeypatch.setattr("engine.artifact_check.run_check", selective)
        node = make_role_node("后端工程师", halt_on_failure=True)
        patch = node({"project": "p", "task": "t", "halted": False})
        assert patch["failed"] == ["后端工程师"]
        assert patch.get("halted") is True

    def test_contract_overrides_passes_context_to_run_check(self, fake_skill, monkeypatch):
        """v0.5：契约参数化调用不再跳过检查，而是把 contract_overrides/module_id 传给 run_check。"""
        from engine.role_invoke import RoleInvocation, invoke_role

        seen: list[tuple] = []

        def fake_check(phase, role, project, *, contract_overrides=None, module_id=None):
            seen.append((phase, role, project, contract_overrides, module_id))
            if phase == "consume":
                return "fail", [f"{role}.consume(contract): 缺模块清单"]
            return "fail", []

        monkeypatch.setattr("engine.artifact_check.run_check", fake_check)
        ov = {"input_contract": {"task_source": "module_manifest"}}
        result = invoke_role(RoleInvocation(
            role="后端工程师", task="t", project="p",
            module_id="T01", contract_overrides=ov,
        ))
        assert result.status == "permanent_failed"
        assert result.returncode == -3
        assert seen == [("consume", "后端工程师", "p", ov, "T01")]
        assert fake_skill == []


class TestContractOverridesCheck:
    """v0.5：契约参数化路径的真实展开校验（module_manifest）。"""

    def test_output_contract_checks_manifest_and_module_cards(self, check_vault, monkeypatch):
        from engine import role_loader

        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
        monkeypatch.setattr(role_loader, "VAULT_ROOT", check_vault)
        monkeypatch.setattr(role_loader, "role_genes_dir", lambda: check_vault / "00-系统" / "角色基因")
        role_loader.invalidate_cache()
        try:
            _write(
                check_vault / "00-系统" / "角色基因" / "se" / "角色-技术主管.md",
                "---\nrole: 技术主管\ndomain: 技术开发\nmodel: codex-cli\n"
                "outputs:\n  - 10-项目/{project}/指令/给后端-T{n}.md\n"
                "output_contract:\n  parameterizable: true\n  fields:\n"
                "    artifacts_pattern:\n      type: enum\n      values: [legacy_directives, module_manifest]\n"
                "      required: true\n      default: legacy_directives\n"
                "    module_id_template:\n      type: string\n      default: T{n}\n"
                "  templates:\n"
                "    legacy_directives:\n      outputs:\n        - 10-项目/{project}/指令/给后端-{module_id_template}.md\n"
                "    module_manifest:\n      outputs:\n        - 10-项目/{project}/模块清单.md\n"
                "        - 10-项目/{project}/模块/{module_id_template}-{title_slug}.md\n---\n# TL\n",
            )
            ov = {"output_contract": {"artifacts_pattern": "module_manifest"}}
            mode, blocking = run_check("produce", "技术主管", "demo", contract_overrides=ov)
            assert mode == "fail" and len(blocking) == 2

            _write(check_vault / "10-项目" / "demo" / "模块清单.md", "# manifest")
            _write(check_vault / "10-项目" / "demo" / "模块" / "T01-auth.md", "# T01")
            mode, blocking = run_check("produce", "技术主管", "demo", contract_overrides=ov)
            assert mode == "fail" and blocking == []
        finally:
            role_loader.invalidate_cache()

    def test_input_contract_binds_module_id_and_respects_optional(self, check_vault, monkeypatch):
        from engine import role_loader

        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
        monkeypatch.setattr(role_loader, "VAULT_ROOT", check_vault)
        monkeypatch.setattr(role_loader, "role_genes_dir", lambda: check_vault / "00-系统" / "角色基因")
        role_loader.invalidate_cache()
        try:
            _write(check_vault / "00-系统" / "产物注册表" / "se" / "UX设计.md",
                   _entry(artifact="UX设计", tpl="{proj_root}/UX设计.md", producer="UX设计师"))
            _write(
                check_vault / "00-系统" / "角色基因" / "se" / "角色-前端工程师.md",
                "---\nrole: 前端工程师\ndomain: 技术开发\nmodel: codex-cli\n"
                "inputs:\n  - 10-项目/{project}/指令/给前端-T{n}.md\n  - 10-项目/{project}/UX设计.md\n"
                "  - 10-项目/{project}/inputs/设计图/\n"
                'consumes:\n  - "[[UX设计]]?"\n'
                "input_contract:\n  parameterizable: true\n  fields:\n"
                "    task_source:\n      type: enum\n      values: [legacy_directives, module_manifest]\n"
                "      required: true\n      default: legacy_directives\n"
                "    module_id_template:\n      type: string\n      default: T{n}\n"
                "  templates:\n"
                "    legacy_directives:\n      inputs:\n        - 10-项目/{project}/指令/给前端-{module_id_template}.md\n"
                "        - 10-项目/{project}/UX设计.md\n        - 10-项目/{project}/inputs/设计图/\n"
                "    module_manifest:\n      inputs:\n        - 10-项目/{project}/模块清单.md\n"
                "        - 10-项目/{project}/模块/{module_id_template}-{title_slug}.md\n"
                "        - 10-项目/{project}/UX设计.md\n        - 10-项目/{project}/inputs/设计图/\n---\n# FE\n",
            )
            ov = {"input_contract": {"task_source": "module_manifest"}}
            _write(check_vault / "10-项目" / "demo" / "模块清单.md", "# manifest")
            _write(check_vault / "10-项目" / "demo" / "模块" / "T02-other.md", "# T02")

            # 指定 module_id=T01 时，即使存在 T02 也必须拦住
            mode, blocking = run_check("consume", "前端工程师", "demo", contract_overrides=ov, module_id="T01")
            assert mode == "fail" and len(blocking) == 1 and "T01-*.md" in blocking[0]

            # 补齐 T01 后，缺失的 UX设计.md（optional）和 inputs/设计图/（目录）均不阻断
            _write(check_vault / "10-项目" / "demo" / "模块" / "T01-ui.md", "# T01")
            mode, blocking = run_check("consume", "前端工程师", "demo", contract_overrides=ov, module_id="T01")
            assert mode == "fail" and blocking == []
        finally:
            role_loader.invalidate_cache()

    def test_contract_schema_error_is_blocking_not_silently_swallowed(self, check_vault, monkeypatch):
        """非法 contract_overrides 触发 ContractSchemaError 时不得静默当成无缺口。"""
        from engine import role_loader

        monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
        monkeypatch.setattr(role_loader, "VAULT_ROOT", check_vault)
        monkeypatch.setattr(role_loader, "role_genes_dir", lambda: check_vault / "00-系统" / "角色基因")
        role_loader.invalidate_cache()
        try:
            _write(
                check_vault / "00-系统" / "角色基因" / "se" / "角色-技术主管.md",
                "---\nrole: 技术主管\ndomain: 技术开发\nmodel: codex-cli\n"
                "outputs:\n  - 10-项目/{project}/指令/给后端-T{n}.md\n---\n# TL\n",
            )
            ov = {"output_contract": {"artifacts_pattern": "module_manifest"}}
            mode, blocking = run_check("produce", "技术主管", "demo", contract_overrides=ov)
            assert mode == "fail"
            assert len(blocking) == 1 and "契约声明或参数非法" in blocking[0]
        finally:
            role_loader.invalidate_cache()


def test_fail_mode_blocks_checker_runtime_error(check_vault, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    role = SimpleNamespace(
        name="checker", consumes=("PRD",), produces=(),
        optional_consumes=frozenset(), optional_produces=frozenset(),
    )
    monkeypatch.setattr("engine.role_loader.load_role", lambda name: role)

    def broken(*args, **kwargs):
        raise RuntimeError("fixture checker failure")

    monkeypatch.setattr(ac, "_gaps", broken)
    events = []
    monkeypatch.setattr("engine.audit.append_audit", events.append)
    mode, issues = run_check("consume", "checker", "demo")
    assert mode == "fail"
    assert len(issues) == 1 and "fixture checker failure" in issues[0]
    assert events and events[0]["blocking"] == issues


def test_warn_mode_checker_runtime_error_is_advisory(check_vault, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "warn")
    role = SimpleNamespace(
        name="checker", consumes=("PRD",), produces=(),
        optional_consumes=frozenset(), optional_produces=frozenset(),
    )
    monkeypatch.setattr("engine.role_loader.load_role", lambda name: role)

    def broken(*args, **kwargs):
        raise RuntimeError("fixture checker failure")

    monkeypatch.setattr(ac, "_gaps", broken)
    assert run_check("consume", "checker", "demo") == ("warn", [])


def test_fail_mode_blocks_registry_load_failure(check_vault, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    role = SimpleNamespace(
        name="checker", consumes=("PRD",), produces=(),
        optional_consumes=frozenset(), optional_produces=frozenset(),
    )
    monkeypatch.setattr("engine.role_loader.load_role", lambda name: role)

    def broken_registry():
        raise ar.ArtifactRegistryError("fixture registry failure")

    monkeypatch.setattr(ar, "load_registry", broken_registry)
    mode, issues = run_check("consume", "checker", "demo")
    assert mode == "fail"
    assert len(issues) == 1 and "fixture registry failure" in issues[0]


def test_fail_mode_blocks_unregistered_required_id(check_vault, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    _write(check_vault / "00-系统" / "产物注册表" / "se" / "PRD.md", _entry())
    ar.invalidate_cache()
    role = SimpleNamespace(
        name="checker", consumes=("ghost",), produces=(),
        optional_consumes=frozenset(), optional_produces=frozenset(),
    )
    monkeypatch.setattr("engine.role_loader.load_role", lambda name: role)
    mode, issues = run_check("consume", "checker", "demo")
    assert mode == "fail"
    assert len(issues) == 1 and "ghost" in issues[0]
