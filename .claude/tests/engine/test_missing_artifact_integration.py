"""真实产物检查贯通角色调用与模块完成确认的隔离回归。"""

from pathlib import Path
import sys
from types import SimpleNamespace

from engine import artifact_check, artifact_registry, config, human_gate, role_invoke, role_loader, workflow
from engine.graph import human_gate_node, module_dev_loop_node
from engine.graph.module_dev_loop_node import make_module_development_loop_node
from engine.manifest_render import parse_manifest
from engine.workflow import WorkflowStep


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_missing_required_output_blocks_module_confirmation(tmp_path, monkeypatch):
    """仅模拟子进程退出 0；注册表检查、角色调用和模块节点均运行真实代码。"""
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    for module in (config, artifact_check, artifact_registry, role_loader, workflow, module_dev_loop_node, human_gate_node):
        monkeypatch.setattr(module, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr("engine.obsidian_io.VAULT_ROOT", tmp_path)
    monkeypatch.setattr(role_loader, "role_genes_dir", lambda: tmp_path / "00-系统" / "角色基因")
    monkeypatch.setattr(human_gate, "project_dir", lambda project: tmp_path / "10-项目" / project)
    monkeypatch.setattr(role_invoke, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(workflow, "role_to_skill_dir", lambda role: "dev_backend")
    monkeypatch.setattr(role_invoke.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()

    _write(
        tmp_path / "00-系统" / "产物注册表" / "_config.md",
        '---\nproj_roots:\n  se: "10-项目/{project}"\n---\n',
    )
    _write(
        tmp_path / "00-系统" / "产物注册表" / "se" / "交付产物.md",
        '---\nartifact: 交付产物\ndomain: se\npath_template: "{proj_root}/交付产物.md"\n'
        'format: md\nproducer: 后端工程师\nconsumers: []\n---\n',
    )
    _write(
        tmp_path / "00-系统" / "角色基因" / "se" / "角色-后端工程师.md",
        '---\nrole: 后端工程师\naliases: [dev_backend]\ndomain: 技术开发\nmodel: codex-cli\n'
        'inputs:\n  - "10-项目/{project}/模块清单.md"\n'
        'outputs:\n  - "10-项目/{project}/交付产物.md"\n'
        'produces:\n  - "[[交付产物]]"\n'
        'input_contract:\n  parameterizable: true\n  fields:\n'
        '    task_source:\n      type: enum\n      values: [module_manifest]\n'
        '      default: module_manifest\n'
        '  templates:\n    module_manifest:\n      inputs:\n'
        '        - "10-项目/{project}/模块清单.md"\n'
        '---\n# 后端工程师\n',
    )
    _write(tmp_path / ".claude" / "skills" / "dev_backend" / "main.py", "print('ok')\n")
    manifest = tmp_path / "10-项目" / "demo" / "模块清单.md"
    _write(
        manifest,
        '---\ntype: module-manifest\nproject: demo\n---\n\n'
        '# 模块清单\n\n## 结构化（DAG）\n\n```yaml\n'
        'nodes:\n  - {id: T01, role: backend, title: 登录 API, depends_on: [], status: pending, estimate_hours: 3}\n'
        '```\n',
    )

    from engine.human_gate import emit_gate, list_gates, resolve_gate

    selected = emit_gate(
        project="demo", type="human_gate", mode="passive", reason="test",
        gate="select_module", options=[{"id": "T01"}],
    )
    resolve_gate(project="demo", gate_id=selected.id, action="approve", user_response="T01")
    overrides = {"input_contract": {"task_source": "module_manifest"}}
    invocation = role_invoke.RoleInvocation(
        role="dev_backend", task="test", project="demo", module_id="T01",
        contract_overrides=overrides,
    )
    result = role_invoke.invoke_role(invocation)
    assert result.status == "failed"
    assert result.returncode == -4
    assert "交付产物" in (result.error or "")

    step = WorkflowStep.from_yaml({
        "type": "module_development_loop",
        "name": "模块开发循环",
        "manifest_path": "10-项目/{project}/模块清单.md",
        "engineer_contract_overrides": overrides,
    })
    node = make_module_development_loop_node(step, halt_on_failure=True)
    patch = node({"project": "demo", "task": "test"})
    assert patch.get("failed") == ["模块开发循环"]
    assert patch.get("halted") is True
    assert parse_manifest(manifest)[0]["status"] == "pending"
    assert not any(g.gate == "confirm_module_done" for g in list_gates("demo"))

    _write(
        tmp_path / "00-系统" / "工作流模板" / "工作流-缺产物验收.md",
        '---\ntype: workflow-template\nname: 缺产物验收\ndomain: 技术开发\n'
        'halt_on_failure: true\nsteps:\n'
        '  - type: module_development_loop\n    name: 模块开发循环\n'
        '    manifest_path: 10-项目/{project}/模块清单.md\n'
        '    engineer_contract_overrides:\n'
        '      input_contract:\n        task_source: module_manifest\n'
        '---\n# 缺产物验收\n',
    )
    workflow.invalidate_cache()
    from engine import run_chain
    monkeypatch.setattr(run_chain, "dirty_paths", lambda: set())
    # 本用例只验证产物失败传递；隔离本地试跑的 Git/远端审计预检。
    monkeypatch.setattr(
        run_chain, "build_run_manifest",
        lambda *args, **kwargs: {"run_id": "artifact-integration", "allowed_to_run": True},
    )
    monkeypatch.setattr(run_chain, "record_manifest", lambda manifest: None)
    monkeypatch.setattr(run_chain, "render_manifest_text", lambda manifest: "local test")
    monkeypatch.setattr(
        sys, "argv",
        ["run_chain.py", "--workflow", "缺产物验收", "--project", "demo", "--task", "test", "--skip-git", "--local-unverified"],
    )
    assert run_chain.main() == 1
    assert parse_manifest(manifest)[0]["status"] == "pending"
    assert not any(g.gate == "confirm_module_done" for g in list_gates("demo"))

    _write(tmp_path / "10-项目" / "demo" / "交付产物.md", "# 交付产物\n")
    patch = node({"project": "demo", "task": "test"})
    assert patch.get("halted") is True
    assert not patch.get("failed")
    assert parse_manifest(manifest)[0]["status"] == "in_progress"
    assert any(g.gate == "confirm_module_done" for g in list_gates("demo"))

    role_loader.invalidate_cache()
    artifact_registry.invalidate_cache()
    workflow.invalidate_cache()
