"""SE 侧 assemble_user_context 技能召回隔离规则块的回归测试。

封闭规则（与 music 域一致）：
  skill 召回（wikilink 展开与 keyword 触发）只看项目侧文本（task + base_context），
  不看 rule_block。F-<角色> §6 索引清单与规则文档里的延伸阅读链接只供阅读参考，
  不被引擎误判为"已点名技能"整批展开；按业务任务点名、关键词或常驻级精准加载。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from engine import ability_loader as al
from engine import wikilink
import engine


ROLE = '产品经理'


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _pad(label: str, n: int = 800) -> str:
    return f'{label} ' + ('内容' * (n // 2))


@pytest.fixture()
def isolated_se_vault(tmp_path, monkeypatch):
    rules = tmp_path / '00-系统' / '规则'
    skills = tmp_path / '20-知识' / '角色技能' / 'se'
    _write(
        skills / 'F-产品经理.md',
        '---\ntype: domain_primitive\n---\n# F-产品经理\n\n'
        '## 6. 工程参考 skill（3 条，产品经理域）\n\n'
        '- [[M01-需求文档写作]] — PRD 协作撰写\n'
        '- [[M02-定价策略分析]] — 商业化定价\n'
        '- [[M03-底线红线]] — 常驻红线\n',
    )
    _write(
        skills / ROLE / 'M01-需求文档写作.md',
        '---\ntype: skill\nrole: 产品经理\nskill_id: M01\n'
        'trigger:\n  always: false\n  keywords:\n    - 协作写PRD\n  file_patterns: []\n---\n'
        '# M01\n\n' + _pad('LEAF_M01_MARKER'),
    )
    _write(
        skills / ROLE / 'M02-定价策略分析.md',
        '---\ntype: skill\nrole: 产品经理\nskill_id: M02\n'
        'trigger:\n  always: false\n  keywords:\n    - 订阅定价\n  file_patterns: []\n---\n'
        '# M02\n\n' + _pad('LEAF_M02_MARKER'),
    )
    _write(
        skills / ROLE / 'M03-底线红线.md',
        '---\ntype: skill\nrole: 产品经理\nskill_id: M03\n'
        'trigger:\n  always: true\n  keywords: []\n  file_patterns: []\n---\n'
        '# M03\n\n' + _pad('ALWAYS_M03_MARKER'),
    )
    _write(
        rules / '通用执行原则.md',
        '---\n---\n# 通用执行原则\n\n' + _pad('RULE_GENERAL_MARKER')
        + '\n\n参见 [[通用角色扩展原则]]、[[编排器设计原则]]、[[角色定义依据]]。\n',
    )
    for stem in ('通用角色扩展原则', '编排器设计原则', '角色定义依据'):
        _write(rules / f'{stem}.md', f'---\n---\n# {stem}\n\n' + _pad(stem))

    monkeypatch.setattr(engine, 'VAULT_ROOT', tmp_path)
    monkeypatch.setattr(wikilink, 'VAULT_ROOT', tmp_path)
    monkeypatch.delenv('AGENT_RUN_ID', raising=False)
    wikilink.invalidate_cache()
    yield tmp_path
    wikilink.invalidate_cache()


class _PMRole:
    name = ROLE
    domain = '技术开发'
    rule_refs = (
        '[[F-产品经理#6. 工程参考 skill（3 条，产品经理域）]]',
        '[[通用执行原则]]',
    )


def _wikilink_names(ctx: str) -> list[str]:
    return re.findall(r'^=== Skill \(wikilink:\[\[(.*?)\]\]', ctx, flags=re.M)


def _all_skill_headers(ctx: str) -> list[str]:
    return re.findall(r'^=== Skill .*$', ctx, flags=re.M)


class TestSERuleBlockIsolation:
    def test_rule_block_index_and_secondary_rules_not_expanded(
        self, isolated_se_vault, monkeypatch,
    ):
        monkeypatch.setenv('AGENT_SKILL_RECALL', 'explicit_only')
        ctx, hints = al.assemble_user_context(_PMRole(), '整理普通需求', '', domain='se')
        # rule_refs 正常注入，但不把其中的索引和二级延伸阅读当 skill 展开
        assert '按章节注入 2/2 段' in hints['rule_refs']
        assert _wikilink_names(ctx) == []
        # 仅常驻级 M03 通过 keyword(always) 路径加载
        assert 'ALWAYS_M03_MARKER' in ctx
        assert 'LEAF_M01_MARKER' not in ctx
        assert 'LEAF_M02_MARKER' not in ctx
        assert '=== Skill (wikilink:[[角色定义依据]]' not in ctx

    def test_different_business_explicit_wikilinks_load_different_skills(
        self, isolated_se_vault, monkeypatch,
    ):
        monkeypatch.setenv('AGENT_SKILL_RECALL', 'explicit_only')
        ctx_a, _ = al.assemble_user_context(
            _PMRole(), '按 [[M01-需求文档写作]] 起草 PRD', '', domain='se',
        )
        ctx_b, _ = al.assemble_user_context(
            _PMRole(), '评估商业化方案', '上游要求参考 [[M02-定价策略分析]]', domain='se',
        )
        assert _wikilink_names(ctx_a) == ['M01-需求文档写作']
        assert 'LEAF_M01_MARKER' in ctx_a and 'LEAF_M02_MARKER' not in ctx_a
        assert _wikilink_names(ctx_b) == ['M02-定价策略分析']
        assert 'LEAF_M02_MARKER' in ctx_b and 'LEAF_M01_MARKER' not in ctx_b

    def test_auto_keyword_mode_not_polluted_by_rule_block(
        self, isolated_se_vault, monkeypatch,
    ):
        monkeypatch.setenv('AGENT_SKILL_RECALL', 'auto')
        # 普通任务不命中 M01/M02 关键词，即便 F-产品经理 摘要里有 PRD/定价字样也不误触发
        ctx_plain, _ = al.assemble_user_context(_PMRole(), '梳理用户反馈', '', domain='se')
        assert 'LEAF_M01_MARKER' not in ctx_plain
        assert 'LEAF_M02_MARKER' not in ctx_plain
        assert 'ALWAYS_M03_MARKER' in ctx_plain

        # 不同业务关键词分别命中不同技能
        ctx_prd, _ = al.assemble_user_context(_PMRole(), '需要协作写PRD', '', domain='se')
        ctx_price, _ = al.assemble_user_context(_PMRole(), '设计订阅定价阶梯', '', domain='se')
        assert 'LEAF_M01_MARKER' in ctx_prd and 'LEAF_M02_MARKER' not in ctx_prd
        assert 'LEAF_M02_MARKER' in ctx_price and 'LEAF_M01_MARKER' not in ctx_price
        assert len(_all_skill_headers(ctx_prd)) == 2  # M01 + always M03
        assert len(_all_skill_headers(ctx_price)) == 2  # M02 + always M03
