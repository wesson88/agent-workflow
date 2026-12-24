"""Unit tests for capability_executor hardening (#1 sandbox, #2 output_path, #3 archived, #4 {name})."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from engine.capability_executor import manifest_loader as ml
from engine.capability_executor import sandbox
from engine.capability_executor.base import ManifestValidationError, SandboxViolationError
from engine.capability_executor.executors import _common
from engine.capability_executor.invoke import _validate_output_paths, invoke_capability


def _base_manifest(**overrides) -> dict:
    m = {
        "id": "demo-tool/crawl",
        "version": "0.1.0",
        "source": "test",
        "runtime": {"type": "python", "entry": "run.py --out {{output_path}}"},
        "triggers": ["测试触发"],
        "inputs": [
            {
                "name": "output_path",
                "type": "text",
                "required": False,
                "default": "10-项目/{project}/交付物/out.json",
            }
        ],
        "outputs": [
            {
                "name": "result",
                "type": "file",
                "path_pattern": "{input.output_path}",
            }
        ],
        "sandbox": {"allowed_paths": ["10-项目/*/交付物/"], "network": "disabled"},
        "audit": {"log_to": "20-知识/能力注册表/demo-tool/调用日志/{ts}-{project}.md"},
    }
    m.update(overrides)
    return m


# ── #1: sandbox path traversal & segment-scoped glob ──────────────────────

def test_sandbox_blocks_relative_traversal_and_cross_segment_star(tmp_path: Path):
    sandbox.invalidate_cache()
    patterns = ["10-项目/*/交付物/*"]
    # 相对路径 .. 穿越必须拒绝
    assert not sandbox.check_path_within(
        "10-项目/demo/交付物/../../../00-系统/角色基因/se/角色-架构师.md",
        patterns,
        vault_root=tmp_path,
    )
    assert not sandbox.check_path_within("../evil.json", patterns, vault_root=tmp_path)
    # 单层 * 不得跨 / 匹配多层子目录
    assert not sandbox.check_path_within(
        "10-项目/demo/交付物/sub/out.json", patterns, vault_root=tmp_path,
    )
    # 合法单层文件放行
    assert sandbox.check_path_within(
        "10-项目/demo/交付物/out.json", patterns, vault_root=tmp_path,
    )
    # 目录后缀 / 允许其子孙，但 * 仍不跨 /
    dir_patterns = ["10-项目/*/交付物/"]
    assert sandbox.check_path_within(
        "10-项目/demo/交付物/sub/out.json", dir_patterns, vault_root=tmp_path,
    )
    assert not sandbox.check_path_within(
        "10-项目/a/b/交付物/out.json", dir_patterns, vault_root=tmp_path,
    )


# ── #2: output_path bound to outputs.path_pattern blocks sandbox bypass ───

def test_output_path_bound_to_path_pattern_blocks_evil_out_and_resolves_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    sandbox.invalidate_cache()
    monkeypatch.setattr(sandbox, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(_common, "VAULT_ROOT", tmp_path)
    manifest = _base_manifest()

    with pytest.raises(SandboxViolationError):
        _validate_output_paths(manifest, {"output_path": "/tmp/evil.json"}, "demo")
    with pytest.raises(SandboxViolationError):
        _validate_output_paths(manifest, {"output_path": "../../evil.json"}, "demo")
    # 空串、纯空白、目录本身及尾斜杠均不得绕过沙箱校验
    for bad in ("", "   ", "10-项目/demo/交付物", "10-项目/demo/交付物/"):
        with pytest.raises(SandboxViolationError):
            _validate_output_paths(manifest, {"output_path": bad}, "demo")
    # 已存在的子目录也不能当作 type=file 输出
    sub_dir = tmp_path / "10-项目" / "demo" / "交付物" / "nested_dir"
    sub_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(SandboxViolationError):
        _validate_output_paths(manifest, {"output_path": "10-项目/demo/交付物/nested_dir"}, "demo")

    # 默认值含 {project} 时应正确展开并通过校验 + 解析产物路径
    default_inputs = {"output_path": "10-项目/{project}/交付物/out.json"}
    _validate_output_paths(manifest, default_inputs, "demo")
    target = tmp_path / "10-项目" / "demo" / "交付物" / "out.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}", encoding="utf-8")
    resolved = _common.resolve_artifact_paths(manifest, default_inputs, "demo")
    assert resolved == [target]


# ── #3: archived manifest blocked fail-closed & skipped in role summary ───

def test_archived_python_manifest_blocked_before_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    ml.invalidate_cache()
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(_base_manifest(status="archived")), encoding="utf-8")

    # 即使 runtime.type == "python"，invoke_capability 也必须在前置校验直接拦截
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("archived capability must not invoke executor")

    monkeypatch.setattr("engine.capability_executor.invoke.get_executor", fail_if_called)
    with pytest.raises(ManifestValidationError, match="archived"):
        invoke_capability(str(mpath), "demo", {})
    assert not called


def test_archived_manifest_skipped_in_role_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    skills_dir = Path(__file__).resolve().parent.parent.parent / "skills"
    if str(skills_dir) not in sys.path:
        sys.path.insert(0, str(skills_dir))
    import common as common_mod
    from engine import config as engine_config

    monkeypatch.setattr(engine_config, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(ml, "VAULT_ROOT", tmp_path)
    common_mod.invalidate_capability_summary_cache()
    ml.invalidate_cache()

    reg = tmp_path / "20-知识" / "能力注册表" / "demo-tool"
    reg.mkdir(parents=True)
    (reg / "manifest.json").write_text(
        json.dumps(_base_manifest(status="archived")), encoding="utf-8",
    )

    class FakeRole:
        capability_refs = ("[[demo-tool/manifest]]",)

    assert common_mod._render_capability_summary(FakeRole(), "demo") == ""
    common_mod.invalidate_capability_summary_cache()
    ml.invalidate_cache()


# ── #4: _render_output_path expands {name} placeholder ───────────────────

def test_render_output_path_expands_capability_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    sandbox.invalidate_cache()
    monkeypatch.setattr(sandbox, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(_common, "VAULT_ROOT", tmp_path)
    manifest = _base_manifest(
        id="web-scraper/crawl",
        outputs=[{
            "name": "result",
            "type": "file",
            "path_pattern": "10-项目/{project}/交付物/{name}.json",
        }],
    )
    rendered = _common._render_output_path(
        manifest["outputs"][0]["path_pattern"],
        {},
        "demo",
        capability_id=manifest["id"],
    )
    assert rendered == "10-项目/demo/交付物/crawl.json"
    assert "{name}" not in rendered
    _validate_output_paths(manifest, {}, "demo")


def test_resolve_working_dir_prefers_agent_tools_root_over_project_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    manifest = _base_manifest(id="web-scraper/crawl")
    monkeypatch.setenv("AGENT_TOOLS_ROOT", str(tmp_path / "my_tools"))
    assert _common.resolve_working_dir(manifest) == (tmp_path / "my_tools" / "web-scraper")

    monkeypatch.delenv("AGENT_TOOLS_ROOT", raising=False)
    assert _common.resolve_working_dir(manifest) == (_common.PROJECT_ROOT / "tools" / "web-scraper")
