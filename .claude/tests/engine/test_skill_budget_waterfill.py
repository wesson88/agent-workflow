"""test_skill_budget_waterfill.py — 2026-12-22 SE 技能预算：16,000 总量 + 动态注水 + 边界截断

覆盖：
- 单篇长技能（~8,300）在 16,000 内 → 不截断
- 多篇合计 ≤ 16,000 → 全部完整
- 多篇合计 > 16,000 → 短篇保满，长篇均分余量
- 技能过多 → 单篇保底 1,500，按优先级只保留前 N 篇
- 截断落在标题 / 段落边界，附截断提示，不留空标题，不切进代码围栏
- 接入点：load_skill_block wikilink、dev_backend 任务卡、build_task_skill_block
"""
from __future__ import annotations

from pathlib import Path

import pytest

import engine
import engine.config as engine_config
import engine.wikilink as wl_mod
from engine.ability_loader import (
    TOTAL_SKILL_BUDGET,
    SKILL_MIN_PER_SKILL,
    allocate_skill_budgets,
    fit_skill_payloads,
    load_skill_block,
    truncate_markdown_boundary,
)
from prompt_builder import build_task_skill_block
import dev_backend.main as dev_backend_main

NOTICE = "> [已截断：受本次技能总预算限制，后续内容省略]"
FENCE = "\x60\x60\x60"
SE = "20-知识/角色技能/se"


def _doc(n: int, tag: str) -> str:
    """生成约 n 字符、带段落结构的正文。"""
    para = f"{tag}段落内容。" * 10 + "\n\n"
    out = f"# {tag}\n\n"
    while len(out) < n:
        out += para
    return out[:n]


def test_defaults():
    assert TOTAL_SKILL_BUDGET == 16_000
    assert SKILL_MIN_PER_SKILL == 1_500


def test_single_long_skill_under_budget_intact():
    assert allocate_skill_budgets([8300]) == [8300]
    t = _doc(8300, "A19")
    assert fit_skill_payloads([t]) == [t]


def test_mixed_total_under_budget_intact():
    lens = [1200, 3500, 8300]
    assert sum(lens) <= 16_000
    assert allocate_skill_budgets(lens) == lens


def test_mixed_total_over_budget_waterfill():
    lens = [1200, 3500, 8300, 6000]
    alloc = allocate_skill_budgets(lens)
    assert alloc[0] == 1200 and alloc[1] == 3500
    assert alloc[2] == alloc[3] == 5650
    assert sum(alloc) == 16_000


def test_many_skills_respect_floor_and_priority():
    alloc = allocate_skill_budgets([3000] * 12)
    assert alloc[:10] == [1600] * 10
    assert alloc[10:] == [0, 0]
    fitted = fit_skill_payloads([_doc(3000, f"S{i}") for i in range(12)])
    assert all(x is not None for x in fitted[:10])
    assert fitted[10] is None and fitted[11] is None
    assert fitted[0].startswith("# S0")


def test_caller_budget_override():
    assert allocate_skill_budgets([5000, 5000], total_budget=6000) == [3000, 3000]


def test_boundary_truncation_at_heading_and_notice():
    text = "# T\n\n引言。\n\n## 一\n" + "内容行。\n" * 40 + "\n## 二\n" + "后续行。\n" * 80
    out = truncate_markdown_boundary(text, 420)
    assert len(out) <= 420
    assert out.endswith(NOTICE)
    body = out[: -len(NOTICE)].rstrip()
    # 切点须在某一行的边界上（不切在行中间）
    assert text.startswith(body)
    assert text[len(body)] == "\n"
    assert "## 一" in body
    assert body.splitlines()[-1] in ("内容行。", "后续行。")


def test_heading_boundary_preferred_when_close_enough():
    text = "# T\n\n引言。\n\n## 一\n" + "内容行。\n" * 70 + "\n## 二\n" + "后续行。\n" * 80
    out = truncate_markdown_boundary(text, 420)
    body = out[: -len(NOTICE)].rstrip()
    assert out.endswith(NOTICE)
    assert "## 二" not in body
    assert body.endswith("内容行。")


def test_boundary_truncation_drops_dangling_heading():
    text = "正文。\n" * 30 + "\n## 空节标题\n\n" + "后面。\n" * 60
    for limit in range(200, 320, 5):
        out = truncate_markdown_boundary(text, limit)
        body = out[: -len(NOTICE)].rstrip() if out.endswith(NOTICE) else out
        last = body.splitlines()[-1] if body.splitlines() else ""
        assert not last.lstrip().startswith("#"), (limit, body[-40:])


def test_boundary_truncation_not_inside_code_fence():
    text = (
        "段落。\n\n" + FENCE + "md\n## 伪标题\n\ncode\n\nmore code\n" + FENCE
        + "\n\n## 真标题\n" + "z\n" * 300
    )
    out = truncate_markdown_boundary(text, 110)
    body = out[: -len(NOTICE)].rstrip()
    assert body.count(FENCE) % 2 == 0, body


def _write(p: Path, content: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for mod in (wl_mod, engine_config, engine, dev_backend_main):
        monkeypatch.setattr(mod, "VAULT_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(engine_config, "VAULT_ROOT", tmp_path)
    monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
    monkeypatch.delenv("AGENT_STEP_SKILLS", raising=False)
    if True:
        wl_mod.invalidate_cache()
    yield tmp_path
    if True:
        wl_mod.invalidate_cache()


def _skill(vault: Path, role: str, stem: str, n: int) -> str:
    body = _doc(n, stem)
    _write(vault / SE / role / f"{stem}.md", "---\ntype: skill\n---\n" + body)
    return body


def test_load_skill_block_long_single_skill_intact(vault: Path):
    _skill(vault, "架构师", "A90-长技能", 100)
    body = _skill(vault, "架构师", "A91-超长技能", 8300)
    block, _ = load_skill_block("架构师", "参考 [[A91-超长技能]]", domain="se")
    assert NOTICE not in block
    assert body.strip()[-30:] in block


def test_backend_task_skills_waterfill(vault: Path):
    _skill(vault, "后端工程师", "B90-短", 1200)
    mid = _skill(vault, "后端工程师", "B91-中", 3500)
    _skill(vault, "后端工程师", "B92-长", 8300)
    _skill(vault, "后端工程师", "B93-长", 6000)
    block, loaded, _ = dev_backend_main._load_task_skills(
        "[[B90-短]] [[B91-中]] [[B92-长]] [[B93-长]]"
    )
    assert loaded == ["B90-短", "B91-中", "B92-长", "B93-长"]
    # 中篇 3,500 > 旧单篇上限 3,000，新策略下应完整保留
    assert mid.strip()[-30:] in block
    assert NOTICE in block


def test_task_skill_block_short_and_long_under_budget(vault: Path):
    _skill(vault, "后端工程师", "B94-短", 1500)
    long_body = _skill(vault, "后端工程师", "B95-长", 8000)
    block = build_task_skill_block(["B94-短", "B95-长"], "后端", vault_root=vault)
    assert NOTICE not in block
    assert long_body.strip()[-30:] in block


def test_task_skill_block_budget_override(vault: Path):
    _skill(vault, "后端工程师", "B96-长", 8000)
    block = build_task_skill_block(["B96-长"], "后端", vault_root=vault, total_budget=3000)
    assert NOTICE in block
    assert len(block) < 3400


def test_load_skill_block_unified_pool_preserves_always_and_step_skills(vault: Path, monkeypatch):
    # 3 篇显式长 wikilink 合计 24,000 > 16,000；统一注水池下 always 与 step 技能不得被挤掉
    _skill(vault, "架构师", "A16-长技能一", 8000)
    _skill(vault, "架构师", "A17-长技能二", 8000)
    _skill(vault, "架构师", "A18-长技能三", 8000)
    always_body = _doc(1200, "ALWAYS_REDLINE")
    _write(
        vault / SE / "架构师" / "A01-常驻红线.md",
        "---\ntype: skill\ntrigger:\n  always: true\n  keywords: []\n---\n" + always_body,
    )
    step_body = _doc(1500, "STEP_SKILL_BODY")
    _write(
        vault / SE / "架构师" / "A02-步骤技能.md",
        "---\ntype: skill\ntrigger:\n  always: false\n  keywords: []\n---\n" + step_body,
    )
    import json
    monkeypatch.setenv("AGENT_STEP_SKILLS", json.dumps(["A02-步骤技能"], ensure_ascii=False))
    receipt: list[dict] = []
    block, _ = load_skill_block(
        "架构师",
        "请参考 [[A16-长技能一]] [[A17-长技能二]] [[A18-长技能三]]",
        domain="se",
        receipt=receipt,
    )
    # 短的 always 与 step 技能均完整保留，不被长 wikilink 挤出
    assert always_body.strip()[-30:] in block
    assert step_body.strip()[-30:] in block
    stems = {item["stem"] for item in receipt}
    assert {"A01-常驻红线", "A02-步骤技能", "A16-长技能一", "A17-长技能二", "A18-长技能三"}.issubset(stems)
