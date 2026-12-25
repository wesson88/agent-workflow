"""独立「技能目录召回」通道（load_skill_catalog_block）回归测试。

验证：
1. 独立预算（SKILL_CATALOG_BUDGET）不挤占 rule_refs 的 20,000 char；
2. 按相关性取 Top-K，过滤 always: true 与 disable-model-invocation: true；
3. 无命中时输出 obsidian_search 兜底检索指引；
4. assemble_user_context 注入目录块后，不会把目录中的 [[skill]] 误喂给 load_skill_block 展开。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import engine
from engine import ability_loader as al
from engine import wikilink


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def catalog_vault(tmp_path, monkeypatch):
    rules = tmp_path / "00-系统" / "规则"
    se = tmp_path / "20-知识" / "角色技能" / "se"
    _write(rules / "通用执行原则.md", "---\n---\n# 通用执行原则\n\n通用硬规则正文。\n")

    # 3 条后端技能：普通命中 / 常驻 / 仅手动
    _write(
        se / "后端工程师" / "B01-缓存策略.md",
        "---\ntype: skill\nrole: 后端工程师\nskill_id: B01\n"
        "trigger:\n  always: false\n  keywords:\n    - Redis缓存\n    - 缓存击穿\n  file_patterns: []\n"
        "intent: 解决 Redis 缓存穿透与击穿问题。\n---\n# B01\n\nBODY_B01_MARKER\n",
    )
    _write(
        se / "后端工程师" / "B02-常驻红线.md",
        "---\ntype: skill\nrole: 后端工程师\nskill_id: B02\n"
        "trigger:\n  always: true\n  keywords: []\n  file_patterns: []\n"
        "intent: 常驻红线不应出现在目录候选中。\n---\n# B02\n\nBODY_B02_MARKER\n",
    )
    _write(
        se / "后端工程师" / "B03-仅手动.md",
        "---\ntype: skill\nrole: 后端工程师\nskill_id: B03\n"
        "disable-model-invocation: true\n"
        "trigger:\n  always: false\n  keywords: []\n  file_patterns: []\n"
        "intent: 禁止自动召回。\n---\n# B03\n\nBODY_B03_MARKER\n",
    )
    # 1 条技术主管技能
    _write(
        se / "技术主管" / "TL01-发布门禁.md",
        "---\ntype: skill\nrole: 技术主管\nskill_id: TL01\n"
        "trigger:\n  always: false\n  keywords:\n    - Redis缓存\n    - 灰度发布\n  file_patterns: []\n"
        "intent: 控制高风险发布门禁。\n---\n# TL01\n\nBODY_TL01_MARKER\n",
    )

    monkeypatch.setattr(engine, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wikilink, "VAULT_ROOT", tmp_path)
    monkeypatch.delenv("AGENT_RUN_ID", raising=False)
    wikilink.invalidate_cache()
    yield tmp_path
    wikilink.invalidate_cache()


class _TechLeadRole:
    name = "技术主管"
    domain = "技术开发"
    rule_refs = ("[[通用执行原则]]",)


class TestSkillCatalogChannel:
    def test_catalog_recalls_relevant_top_k_and_filters_always_and_disabled(
        self, catalog_vault,
    ):
        block, hint = al.load_skill_catalog_block(
            "技术主管", "需要排查 Redis缓存 击穿并安排灰度发布", "",
            top_k=10,
        )
        assert "[[B01-缓存策略]]" in block
        assert "[[TL01-发布门禁]]" in block
        assert "B02-常驻红线" not in block
        assert "B03-仅手动" not in block
        assert "BODY_B01_MARKER" not in block
        assert "目录召回 2 条" in hint

    def test_catalog_respects_top_k_and_char_budget(self, catalog_vault):
        block, _ = al.load_skill_catalog_block(
            "技术主管", "Redis缓存 灰度发布", "", top_k=1,
        )
        items = re.findall(r"^- 【", block, flags=re.M)
        assert len(items) == 1

    def test_catalog_zero_hit_returns_obsidian_search_fallback(self, catalog_vault):
        block, hint = al.load_skill_catalog_block(
            "技术主管", "完全无关的文案", "",
        )
        assert "obsidian_search" in block
        assert "目录召回 0/" in hint

    def test_assemble_user_context_catalog_does_not_leak_into_skill_expansion(
        self, catalog_vault, monkeypatch,
    ):
        monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
        ctx, hints = al.assemble_user_context(
            _TechLeadRole(), "排查 Redis缓存 与灰度发布方案", "", domain="se",
        )
        # 目录通道注入了候选清单
        assert "skill_catalog" in hints
        assert "[[TL01-发布门禁]]" in ctx
        # 但目录里的 [[TL01-发布门禁]] / [[B01-缓存策略]] 绝不能被 load_skill_block 展开正文
        assert "BODY_TL01_MARKER" not in ctx
        assert "BODY_B01_MARKER" not in ctx
        assert "=== Skill (wikilink:" not in ctx
