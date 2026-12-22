
"""test_se_recall_chain_fixes.py — 2026-12-22 SE 召回链路修复回归

覆盖：
- #3 后端任务卡显式点名跨角色 SE 技能（TL*/A*/F*）可加载；非技能笔记不加载
- #3 load_skill_block（前端 / 架构师 / 产品经理）SE 域只展开角色技能 wikilink
- #3/#5a 技术主管 Detail 注入 summary 里点名的 TL*/A* 技能
- #5b 架构师加载角色基因正文以文件名声明的本角色技能（不含版本历史）
- #5c Plan summary 点名的技能 wikilink 确定性写进任务卡，下游后端 / 前端可加载
- explicit_only 下无点名时不额外加载
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import engine
import engine.config as engine_config
import engine.wikilink as wl_mod
from engine.ability_loader import is_se_skill_wikilink, load_skill_block
from prompt_builder import build_task_skill_block
import dev_backend.main as dev_backend_main
from technical_lead import main as tl_mod
from chief_architect import main as arch_mod

SE = "20-知识/角色技能/se"
_REAL_VAULT = engine_config.VAULT_ROOT


def _write(p: Path, content: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for mod in (wl_mod, engine_config, dev_backend_main, tl_mod):
        monkeypatch.setattr(mod, "VAULT_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(engine_config, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(engine, "VAULT_ROOT", tmp_path, raising=False)
    monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
    monkeypatch.delenv("AGENT_STEP_SKILLS", raising=False)
    wl_mod.invalidate_wikilink_cache() if hasattr(wl_mod, "invalidate_wikilink_cache") else None
    _write(tmp_path / SE / "后端工程师" / "B05-空集守卫.md", "---\ntrigger:\n  always: true\n---\nB05 内容")
    _write(tmp_path / SE / "后端工程师" / "B11-深模块设计.md", "---\ntype: skill\n---\nB11 内容")
    _write(tmp_path / SE / "前端工程师" / "F01-fetch响应检查.md", "---\ntype: skill\n---\nF01 内容")
    _write(tmp_path / SE / "技术主管" / "TL01-任务文件完整性校验.md", "---\ntype: skill\n---\nTL01 内容")
    _write(tmp_path / SE / "架构师" / "A02-失败模式表穷举非框架异常.md", "---\ntype: skill\n---\nA02 内容")
    _write(tmp_path / SE / "架构师" / "A07-API接口设计.md", "---\ntype: skill\n---\nA07 内容")
    _write(tmp_path / "10-项目" / "p" / "PRD.md", "PRD 正文")
    yield tmp_path
    if hasattr(wl_mod, "invalidate_wikilink_cache"):
        wl_mod.invalidate_wikilink_cache()


# ── #3 backend ─────────────────────────────────────────────
def test_backend_loads_cross_role_explicit_skill(vault: Path):
    block, loaded, _ = dev_backend_main._load_task_skills(
        "依赖 [[TL01-任务文件完整性校验]] 与 [[A02-失败模式表穷举非框架异常]]"
    )
    assert "TL01 内容" in block and "A02 内容" in block


def test_backend_does_not_load_non_skill_notes(vault: Path):
    block, loaded, _ = dev_backend_main._load_task_skills("参见 [[PRD]]")
    assert "PRD 正文" not in block


def test_backend_explicit_only_without_mention_only_always(vault: Path):
    block, loaded, _ = dev_backend_main._load_task_skills("普通任务，无点名")
    assert loaded == ["B05-空集守卫"]
    assert "B11 内容" not in block


# ── #3 load_skill_block ────────────────────────────────────
def test_frontend_loads_cross_role_but_not_project_notes(vault: Path):
    block, _ = load_skill_block(
        "前端工程师", "依赖 [[B11-深模块设计]]，参见 [[PRD]]", "", domain="se"
    )
    assert "B11 内容" in block
    assert "PRD 正文" not in block


def test_frontend_explicit_only_without_mention_loads_nothing(vault: Path):
    block, _ = load_skill_block("前端工程师", "普通任务", "", domain="se")
    assert block == ""


# ── #3 / #5a TL detail ─────────────────────────────────────
def test_tl_detail_injects_tl_and_architect_skills(vault: Path):
    block = build_task_skill_block(
        ["B11-深模块设计", "TL01-任务文件完整性校验", "A02-失败模式表穷举非框架异常"],
        "后端", vault_root=vault,
    )
    assert "B11 内容" in block and "TL01 内容" in block and "A02 内容" in block


def test_tl_detail_skips_non_skill_links(vault: Path):
    block = build_task_skill_block(["PRD"], "后端", vault_root=vault)
    assert block == ""


# ── #5c carry ──────────────────────────────────────────────
def test_carry_plan_skill_links_adds_missing_only(vault: Path):
    out = tl_mod._carry_plan_skill_links(
        "# 任务\n已写 [[B11-深模块设计]]\n",
        "依赖 [[B11-深模块设计]] + [[TL01-任务文件完整性校验]]，参见 [[PRD]]",
        vault_root=vault,
    )
    assert out.count("[[B11-深模块设计]]") == 1
    assert "[[TL01-任务文件完整性校验]]" in out
    assert "[[PRD]]" not in out


def test_carry_plan_skill_links_noop_without_skill(vault: Path):
    assert tl_mod._carry_plan_skill_links("# 任务\n", "无点名 [[PRD]]", vault_root=vault) == "# 任务\n"


def _run_detail(vault: Path, side: str, project: str, summary: str) -> Path:
    plan = {"tasks": [{"id": "T01", "title": "任务", "summary": summary,
                       "estimate_hours": 2, "depends_on": []}]}
    pc = tl_mod._plan_cache_path(project, side)
    pc.parent.mkdir(parents=True, exist_ok=True)
    pc.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    def fake_llm(sp, prompt, model=None, max_tokens=None, **kw):
        return (f"<!-- FILE: 10-项目/{project}/指令/给{side}-T01.md -->\n"
                "---\ntype: task-detail\n---\n# 任务\n细节，模型没有复述技能链接\n<!-- /FILE -->")

    orig = tl_mod.call_llm
    tl_mod.call_llm = fake_llm
    try:
        ok, _ = tl_mod._run_pass_split(side, ("s", "d"), "base\n", project,
                                       vault / "10-项目" / project)
    finally:
        tl_mod.call_llm = orig
    assert ok
    return vault / "10-项目" / project / "指令" / f"给{side}-T01.md"


def test_detail_card_carries_summary_links_to_backend(vault: Path):
    card = _run_detail(vault, "后端", "carryb",
                       "实现接口，依赖 [[B11-深模块设计]] + [[TL01-任务文件完整性校验]]")
    text = card.read_text(encoding="utf-8")
    assert "[[B11-深模块设计]]" in text and "[[TL01-任务文件完整性校验]]" in text
    block, loaded, _ = dev_backend_main._load_task_skills(text)
    assert "B11-深模块设计" in loaded and "TL01-任务文件完整性校验" in loaded


def test_detail_card_carries_summary_links_to_frontend(vault: Path):
    card = _run_detail(vault, "前端", "carryf", "实现页面，依赖 [[F01-fetch响应检查]]")
    text = card.read_text(encoding="utf-8")
    block, _ = load_skill_block("前端工程师", text, "", domain="se")
    assert "F01 内容" in block


# ── #5b architect step.skills ──────────────────────────────
# 2026-12-22：架构师 A01–A05 不再由 chief_architect 扫角色基因正文带入，
# 改由工作流 linear 步骤 `skills:` 声明 → graph 节点 → RoleInvocation.step_skills
# → 子进程 env AGENT_STEP_SKILLS → load_skill_block 的 step 通道加载。
import os
import subprocess

from engine.workflow import WorkflowStep
from engine.role_invoke import RoleInvocation, _build_env


def _arch_skill(name: str, marker: str, size: int = 0) -> str:
    pad = ("补充说明。\n\n" * (size // 6)) if size else ""
    return (
        f"---\ntype: skill\ntrigger:\n  always: false\n  keywords: []\n---\n"
        f"# {name}\n\n## 核心约束\n{marker}\n{pad}\n"
    )


def _seed_arch(vault: Path) -> None:
    d = vault / SE / "架构师"
    for p in d.glob("*.md"):
        p.unlink()
    for i, sid in enumerate(["A01", "A02", "A03", "A04", "A05"], 1):
        _write(d / f"{sid}-架构技能{i}.md", _arch_skill(sid, f"{sid}_MARKER"))
    # 角色基因用真实文件（子进程需要完整 §1–§6）；其正文以文件名点名 A01–A05，
    # 撤掉扫描后，不应再因此加载。
    gene_dir = vault / "00-系统" / "角色基因" / "se"
    gene_dir.mkdir(parents=True, exist_ok=True)
    real_gene = _REAL_VAULT / "00-系统" / "角色基因" / "se" / "角色-架构师.md"
    if real_gene.is_file():
        (gene_dir / "角色-架构师.md").write_text(real_gene.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        _write(
            gene_dir / "角色-架构师.md",
            "---\nrole: 架构师\naliases:\n  - chief_architect\n---\n# 架构师\n\n## 6. 执行工作流\n"
            + "\n".join(f"- 详见 skill `A0{i}-架构技能{i}.md`" for i in range(1, 6)),
        )


def _env_from_step(step_data) -> dict:
    step = WorkflowStep.from_yaml(step_data)
    return _build_env(RoleInvocation(role="架构师", task="t", project="p", step_skills=step.skills))


def test_workflow_step_skills_parsed_and_passed_as_env():
    env = _env_from_step({
        "role": "架构师",
        "skills": ["[[A01-架构技能1]]", "A02-架构技能2.md", "20-知识/角色技能/se/架构师/A03-架构技能3"],
    })
    assert json.loads(env["AGENT_STEP_SKILLS"]) == ["A01-架构技能1", "A02-架构技能2", "A03-架构技能3"]


def test_workflow_step_without_skills_clears_env(monkeypatch):
    monkeypatch.setenv("AGENT_STEP_SKILLS", '["stale"]')
    for data in ("架构师", {"role": "架构师"}, {"role": "架构师", "skills": []}):
        assert "AGENT_STEP_SKILLS" not in _env_from_step(data)


def test_architect_loads_step_declared_skills(vault: Path, monkeypatch):
    _seed_arch(vault)
    env = _env_from_step({"role": "架构师", "skills": [f"[[A0{i}-架构技能{i}]]" for i in range(1, 6)]})
    monkeypatch.setenv("AGENT_STEP_SKILLS", env["AGENT_STEP_SKILLS"])
    block, hint = load_skill_block("架构师", "按 PRD 完成架构分解", "PRD 正文", domain="se")
    for i in range(1, 6):
        assert f"A0{i}_MARKER" in block
    assert "union=5" in hint


def test_architect_without_step_skills_ignores_role_gene(vault: Path):
    _seed_arch(vault)
    block, _ = load_skill_block("架构师", "按 PRD 完成架构分解", "PRD 正文", domain="se")
    assert block == ""
    assert not hasattr(arch_mod, "_role_declared_architect_skills")
    assert not hasattr(arch_mod, "_load_role_declared_skill_block")
    src = Path(arch_mod.__file__).read_text(encoding="utf-8")
    assert "_role_declared" not in src and "角色定义声明" not in src


def test_architect_step_skills_share_waterfill_budget(vault: Path, monkeypatch):
    _seed_arch(vault)
    d = vault / SE / "架构师"
    _write(d / "A06-长技能.md", _arch_skill("A06", "A06_MARKER", 9000))
    _write(d / "A07-长技能.md", _arch_skill("A07", "A07_MARKER", 9000))
    monkeypatch.setenv("AGENT_STEP_SKILLS", json.dumps(["A06-长技能", "A07-长技能"], ensure_ascii=False))
    block, _ = load_skill_block("架构师", "", "", domain="se")
    assert "A06_MARKER" in block and "A07_MARKER" in block
    # 两篇合计约 18K > 16,000：动态注水后两篇都保留且总块不超预算太多（含信封与截断提示）
    assert len(block) <= 16000 + 1500
    assert len(block) > 12000


def test_architect_subprocess_receives_step_skills(vault: Path, tmp_path: Path):
    """真实子进程：chief_architect/main.py 继承 AGENT_STEP_SKILLS 并加载声明技能。"""
    _seed_arch(vault)
    _write(vault / "10-项目" / "p" / "PRD.md", "PRD 正文")
    _write(vault / "00-系统" / "规则" / "se" / "技术栈.md", "技术栈")
    _write(vault / "00-系统" / "规则" / "se" / "架构分解规则.md", "分解规则")
    main_py = Path(arch_mod.__file__).resolve()
    env = os.environ.copy()
    env.update(_env_from_step({"role": "架构师", "skills": ["[[A01-架构技能1]]", "[[A03-架构技能3]]"]}))
    env["AGENT_SKILL_RECALL"] = "explicit_only"
    env["VAULT_ROOT"] = str(vault)
    env["OBSIDIAN_VAULT_PATH"] = str(vault)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, str(main_py), "--task", "按 PRD 完成架构分解", "--project", "p"],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    out = proc.stdout + proc.stderr
    assert "skill_trigger" in out, out
    assert "union=2" in out, out


# ── PM 前缀（产品经理技能 M01 → PM01 改名）─────────────────────
def test_is_se_skill_wikilink_accepts_pm_prefix_and_legacy_m(vault: Path):
    from types import SimpleNamespace

    _write(
        vault / SE / "产品经理" / "PM01-结构化协作文档撰写与读者测试.md",
        "---\ntype: skill\nskill_id: PM01\n---\nPM01 内容",
    )
    _write(
        vault / SE / "产品经理" / "M09-旧前缀兼容.md",
        "---\ntype: skill\nskill_id: M09\n---\nM09 内容",
    )
    # stem 索引带 lru_cache：前面的用例已建过索引，新写入的文件需清缓存后才可见
    wl_mod.invalidate_cache()
    assert is_se_skill_wikilink(
        SimpleNamespace(target="PM01-结构化协作文档撰写与读者测试"), vault
    ) is True
    # 旧 M<N>- 前缀保持向后兼容
    assert is_se_skill_wikilink(SimpleNamespace(target="M09-旧前缀兼容"), vault) is True
    # 非技能笔记仍不识别
    assert is_se_skill_wikilink(SimpleNamespace(target="PRD"), vault) is False
