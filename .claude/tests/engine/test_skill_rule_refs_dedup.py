"""
test_skill_rule_refs_dedup.py — SE 侧 skill wikilink 去重（2026-12-21）

背景：assemble_user_context 的 SE 分支把已拼上 rule_block 的 context 交给
load_skill_block 扫 wikilink，rule_block 里指向 rule_refs 文件的链接（F-<角色> 索引、
通用执行原则 等）被当 skill 再展开一遍，挤占 12000 预算。产品经理挂载 F-产品经理 后
[[角色定义依据]] 因此被挤出。修复：规则块里目标文件已在本角色 rule_refs 中的链接
（按文件路径、忽略 #section）跳过；索引 §6 叶子技能、不在 rule_refs 的二级规则文档、
以及 task / 项目侧文本显式点名的链接照常展开。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from engine import ability_loader as al

ROLE = '产品经理'


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')


def _pad(marker: str, n: int = 2900) -> str:
    return marker + '\n' + ('填充内容。' * ((n // 5) + 1))[:n]


@pytest.fixture
def dedup_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import engine
    from engine import wikilink

    rules = tmp_path / '00-系统' / '规则'
    skills = tmp_path / '20-知识' / '角色技能' / 'se'
    _write(skills / 'F-产品经理.md',
           '---\ntype: index\n---\n# F-产品经理\n\n## 1. 定位\n\nINDEX_BODY_MARKER\n\n'
           '## 6. 工程参考 skill（1 条，产品经理域）\n\n- [[M01-叶子技能]]\n')
    _write(skills / ROLE / 'M01-叶子技能.md',
           '---\ntrigger:\n  keywords: []\n---\n# M01\n\n## 核心约束\n\n' + _pad('LEAF_M01_MARKER'))
    _write(rules / '通用执行原则.md',
           '---\n---\n# 通用执行原则\n\n' + _pad('RULE_GENERAL_MARKER')
           + '\n\n参见 [[通用角色扩展原则]]、[[编排器设计原则]]、[[角色定义依据]]。\n')
    for stem, marker in [('通用角色扩展原则', 'SECONDARY_EXT_MARKER'),
                         ('编排器设计原则', 'SECONDARY_ORCH_MARKER'),
                         ('角色定义依据', 'SECONDARY_BASIS_MARKER')]:
        _write(rules / f'{stem}.md', '---\n---\n# ' + stem + '\n\n' + _pad(marker))
    (skills / ROLE).mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(engine, 'VAULT_ROOT', tmp_path)
    monkeypatch.setattr(wikilink, 'VAULT_ROOT', tmp_path)
    monkeypatch.setenv('AGENT_SKILL_RECALL', 'explicit_only')
    monkeypatch.delenv('AGENT_RUN_ID', raising=False)
    wikilink.invalidate_cache()
    yield tmp_path
    wikilink.invalidate_cache()


class _PMRole:
    name = ROLE
    domain = 'se'
    rule_refs = (
        '[[F-产品经理#6. 工程参考 skill（1 条，产品经理域）]]',
        '[[通用执行原则]]',
    )


def _skill_names(ctx: str) -> list[str]:
    return re.findall(r'^=== Skill \(wikilink:\[\[(.*?)\]\]', ctx, flags=re.M)


class TestRuleRefPaths:
    def test_resolves_by_file_ignoring_section(self, dedup_vault):
        paths = al._rule_ref_target_paths(_PMRole.rule_refs)
        assert paths == frozenset({
            (dedup_vault / '20-知识' / '角色技能' / 'se' / 'F-产品经理.md').resolve(),
            (dedup_vault / '00-系统' / '规则' / '通用执行原则.md').resolve(),
        })

    def test_empty_and_unresolved(self, dedup_vault):
        assert al._rule_ref_target_paths(()) == frozenset()
        assert al._rule_ref_target_paths(('[[不存在的文档#1]]',)) == frozenset()


class TestAssembleDedup:
    def test_index_and_rule_docs_not_reexpanded_secondary_kept(self, dedup_vault):
        ctx, hints = al.assemble_user_context(_PMRole(), '整理需求', '', domain='se')
        names = _skill_names(ctx)
        assert 'F-产品经理' not in names
        assert '通用执行原则' not in names
        assert 'M01-叶子技能' in names
        assert '角色定义依据' in names, f'角色定义依据 被挤出：{names}'
        assert {'通用角色扩展原则', '编排器设计原则'} <= set(names)
        # 规则块本身仍按 rule_refs 注入
        assert '=== [[通用执行原则]] ===' in ctx
        assert '按章节注入 2/2 段' in hints['rule_refs']

    def test_explicit_task_wikilink_to_rule_doc_preserved(self, dedup_vault):
        ctx, _ = al.assemble_user_context(
            _PMRole(), '请按 [[通用执行原则]] 和 [[F-产品经理]] 执行', '', domain='se',
        )
        names = _skill_names(ctx)
        assert '通用执行原则' in names
        assert 'F-产品经理' in names

    def test_explicit_base_context_wikilink_preserved(self, dedup_vault):
        ctx, _ = al.assemble_user_context(
            _PMRole(), '整理需求', '上游产物点名 [[通用执行原则]]', domain='se',
        )
        assert '通用执行原则' in _skill_names(ctx)


class TestLoadSkillBlockDefaultUnchanged:
    def test_default_args_still_expand_rule_links(self, dedup_vault):
        """subprocess 角色直接调用（不传新参数）→ 行为与改动前一致。"""
        upstream = ('=== [[F-产品经理#6. 工程参考 skill（1 条，产品经理域）]] ===\n- [[M01-叶子技能]]\n\n'
                    '=== [[通用执行原则]] ===\n参见 [[角色定义依据]]')
        block, hint = al.load_skill_block(ROLE, '整理需求', upstream_text=upstream, domain='se')
        names = _skill_names(block)
        assert 'F-产品经理' in names
        assert '通用执行原则' in names
        assert 'M01-叶子技能' in names

    def test_dedup_paths_skip_only_non_explicit(self, dedup_vault):
        upstream = ('=== [[通用执行原则]] ===\n参见 [[角色定义依据]]')
        paths = al._rule_ref_target_paths(_PMRole.rule_refs)
        block, _ = al.load_skill_block(
            ROLE, '整理需求', upstream_text=upstream, domain='se',
            dedup_rule_paths=paths, explicit_text='整理需求',
        )
        names = _skill_names(block)
        assert '通用执行原则' not in names and '角色定义依据' in names
        block2, _ = al.load_skill_block(
            ROLE, '看 [[通用执行原则]]', upstream_text=upstream, domain='se',
            dedup_rule_paths=paths, explicit_text='看 [[通用执行原则]]',
        )
        assert '通用执行原则' in _skill_names(block2)
