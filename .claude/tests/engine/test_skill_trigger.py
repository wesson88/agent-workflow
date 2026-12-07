"""
tests/engine/test_skill_trigger.py — skill keyword 触发器单测

覆盖：
- extract_core_section：抽 `## 核心约束` 章节 / fallback 全文 / 同级标题边界
- match_skill：always / keywords / file_patterns / 缺失字段 / 大小写
- discover_role_skills：多 skill 部分命中 / 目录不存在 / 跨角色不误命中
- render_triggered_block：渲染 / 空命中 / 截断
"""

from __future__ import annotations

from pathlib import Path

import pytest

from engine.skill_trigger import (
    extract_core_section,
    match_skill,
    discover_role_skills,
    render_triggered_block,
)


def _write(p: Path, content: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _skill_md(*, trigger: dict | None = None, body: str = "## 核心约束\n禁止裸取。\n") -> str:
    """快速造一个 skill 文件内容（含可选 trigger frontmatter）。"""
    if trigger is None:
        return f"---\ntype: skill\nrole: 后端工程师\n---\n\n{body}"

    lines = ["type: skill", "role: 后端工程师", "trigger:"]
    for k, v in trigger.items():
        if isinstance(v, list):
            lines.append(f"  {k}:")
            for item in v:
                lines.append(f"    - {item!r}")
        else:
            lines.append(f"  {k}: {v}")
    fm = "\n".join(lines)
    return f"---\n{fm}\n---\n\n{body}"


# ── 1. extract_core_section ─────────────────────────────────────────
class TestExtractCoreSection:
    def test_hits_core_section(self):
        text = (
            "# B5 标题\n\n"
            "## 核心约束\n"
            "禁止 None 取值。\n\n"
            "## 强制写法\n"
            "if row is None: raise\n"
        )
        out = extract_core_section(text)
        assert "## 核心约束" in out
        assert "禁止 None 取值" in out
        assert "强制写法" not in out  # 同级标题切断
        assert "if row is None" not in out

    def test_fallback_when_no_core_section(self):
        text = "# B5\n\n## 强制写法\n代码示例。\n"
        out = extract_core_section(text)
        assert out == text  # fallback 全文

    def test_h3_core_section_still_hits(self):
        """h3 级标题含『核心约束』也应命中（与 wikilink 一致：包含即命中）。"""
        text = "# B5\n\n### 核心约束\n禁止 X。\n\n### 别的\n.\n"
        out = extract_core_section(text)
        assert "禁止 X" in out
        assert "别的" not in out

    def test_h2_section_stops_at_next_h1(self):
        text = "## 核心约束\nA\n\n# 新页\nB\n"
        out = extract_core_section(text)
        assert "A" in out
        assert "B" not in out  # 更高级标题切断

    def test_section_keeps_subheadings(self):
        """## 核心约束 内部可包含 h3 子标题，应一并保留。"""
        text = (
            "## 核心约束\n"
            "### 子点 1\nA\n"
            "### 子点 2\nB\n\n"
            "## 强制写法\nC\n"
        )
        out = extract_core_section(text)
        assert "子点 1" in out and "A" in out
        assert "子点 2" in out and "B" in out
        assert "强制写法" not in out and "C" not in out


# ── 2. match_skill ───────────────────────────────────────────────────
class TestMatchSkill:
    def test_always_true_bypasses_others(self, tmp_path: Path):
        sk = _write(tmp_path / "B5.md", _skill_md(trigger={"always": True}))
        ok, reason = match_skill(sk, "完全无关 task 文本")
        assert ok is True
        assert reason == "always"

    def test_keyword_hits_in_task_text(self, tmp_path: Path):
        sk = _write(tmp_path / "B6.md", _skill_md(trigger={"keywords": ["StaticFiles"]}))
        ok, reason = match_skill(sk, "用 StaticFiles 挂载 /static 目录")
        assert ok is True
        assert "keyword:StaticFiles" in reason

    def test_keyword_hits_in_upstream_text(self, tmp_path: Path):
        sk = _write(tmp_path / "B1.md", _skill_md(trigger={"keywords": ["os.environ"]}))
        ok, _ = match_skill(
            sk,
            task_text="实现配置加载",
            upstream_text="技术栈：使用 os.environ 读 ENV",
        )
        assert ok is True

    def test_keyword_case_insensitive(self, tmp_path: Path):
        sk = _write(tmp_path / "B7.md", _skill_md(trigger={"keywords": ["FastAPI"]}))
        ok, _ = match_skill(sk, "用 fastapi 搭后端")
        assert ok is True

    def test_keyword_no_match_returns_false(self, tmp_path: Path):
        sk = _write(tmp_path / "B1.md", _skill_md(trigger={"keywords": ["redis"]}))
        ok, reason = match_skill(sk, "处理本地文件")
        assert ok is False
        assert reason == ""

    def test_file_pattern_hits(self, tmp_path: Path):
        sk = _write(tmp_path / "B6.md", _skill_md(trigger={"file_patterns": ["**/static/*.css"]}))
        code_root = tmp_path / "project_code"
        _write(code_root / "src/backend/static/style.css", "body {}")
        ok, reason = match_skill(sk, "任意 task", project_code_root=code_root)
        assert ok is True
        assert "file_pattern" in reason

    def test_file_pattern_skipped_when_code_root_none(self, tmp_path: Path):
        sk = _write(tmp_path / "B6.md", _skill_md(trigger={"file_patterns": ["**/*.py"]}))
        ok, _ = match_skill(sk, "任意 task", project_code_root=None)
        assert ok is False

    def test_trigger_missing_is_fail_closed(self, tmp_path: Path):
        """trigger 字段缺失 → 视为不加载（与 plan 决策一致）。"""
        sk = _write(tmp_path / "B_old.md", "---\ntype: skill\n---\n\n## 核心约束\n.\n")
        ok, reason = match_skill(sk, "任何 task")
        assert ok is False
        assert reason == "no-trigger"

    def test_trigger_all_empty_no_match(self, tmp_path: Path):
        """trigger 存在但 always=false + keywords/patterns 空 → 不命中。"""
        sk = _write(tmp_path / "B.md", _skill_md(trigger={
            "always": False, "keywords": [], "file_patterns": [],
        }))
        ok, _ = match_skill(sk, "任意 task")
        assert ok is False

    def test_no_frontmatter_is_fail_closed(self, tmp_path: Path):
        """裸 markdown 没有 --- 围栏 → fm={} → trigger 缺失 → 不命中。"""
        sk = _write(tmp_path / "B_bare.md", "# B 内容直接写")
        ok, _ = match_skill(sk, "任意 task")
        assert ok is False


# ── 3. discover_role_skills ─────────────────────────────────────────
class TestDiscoverRoleSkills:
    def test_partial_hits(self, tmp_path: Path):
        role_dir = tmp_path / "后端工程师"
        _write(role_dir / "B1.md", _skill_md(trigger={"keywords": ["redis"]}))
        _write(role_dir / "B5.md", _skill_md(trigger={"always": True}))
        _write(role_dir / "B6.md", _skill_md(trigger={"keywords": ["StaticFiles"]}))
        hits = discover_role_skills(role_dir, task_text="用 StaticFiles 挂载")
        assert {p.stem for p, _ in hits} == {"B5", "B6"}

    def test_missing_dir_returns_empty(self, tmp_path: Path):
        hits = discover_role_skills(tmp_path / "不存在", "task")
        assert hits == []

    def test_results_sorted_by_filename(self, tmp_path: Path):
        role_dir = tmp_path / "后端工程师"
        _write(role_dir / "B6.md", _skill_md(trigger={"always": True}))
        _write(role_dir / "B1.md", _skill_md(trigger={"always": True}))
        _write(role_dir / "B5.md", _skill_md(trigger={"always": True}))
        hits = discover_role_skills(role_dir, "task")
        assert [p.stem for p, _ in hits] == ["B1", "B5", "B6"]

    def test_does_not_scan_other_role_dirs(self, tmp_path: Path):
        """只扫指定 role_dir，其他角色目录不误命中。"""
        backend_dir = tmp_path / "后端工程师"
        frontend_dir = tmp_path / "前端工程师"
        _write(backend_dir / "B5.md", _skill_md(trigger={"always": True}))
        _write(frontend_dir / "F1.md", _skill_md(trigger={"always": True}))
        hits = discover_role_skills(backend_dir, "task")
        assert [p.stem for p, _ in hits] == ["B5"]


# ── 4. render_triggered_block ───────────────────────────────────────
class TestRenderTriggeredBlock:
    def test_basic_render(self, tmp_path: Path):
        sk = _write(
            tmp_path / "B5.md",
            _skill_md(trigger={"always": True}, body="## 核心约束\n禁止裸取 row[0]。\n"),
        )
        block, loaded = render_triggered_block([(sk, "always")])
        assert "## 自动触发技能" in block
        assert "auto-trigger:always" in block
        assert "[[B5]]" in block
        assert "禁止裸取" in block
        assert loaded == ["B5"]

    def test_empty_hits_returns_empty(self):
        block, loaded = render_triggered_block([])
        assert block == ""
        assert loaded == []

    def test_truncates_long_skill(self, tmp_path: Path):
        long_body = "## 核心约束\n" + "x" * 5000 + "\n"
        sk = _write(tmp_path / "B.md", _skill_md(trigger={"always": True}, body=long_body))
        block, _ = render_triggered_block([(sk, "always")], max_chars_per_skill=500)
        assert "截断" in block
        assert "x" * 5001 not in block

    def test_fallback_to_full_body_when_no_core_section(self, tmp_path: Path):
        body = "# B 内容\n\n## 别的章节\n仅此而已。\n"
        sk = _write(tmp_path / "B.md", _skill_md(trigger={"always": True}, body=body))
        block, _ = render_triggered_block([(sk, "always")])
        assert "仅此而已" in block

    def test_total_char_budget_caps_accumulation(self, tmp_path: Path, capsys):
        """命中过多 skill 时 total_char_budget 兜底，超 budget 的跳过 + 警告。

        ⚠️ 2026-08-17 规模改了，契约没改。改造前是单遍填充（每张直接给
        `## 核心约束` 全段），故 5 张 × 1500 chars / budget 5000 就能触发溢出。
        改造后第 1 遍只给指针（本例被 `max_chars_per_pointer=500` 钉住），
        5 × 500 = 2500 装得下 —— 那是**改进**（低相关的降级为指针而非整张丢弃），
        不是回归。要验"预算兜底仍在"，需把 budget 压到指针总量之下。
        新增的两遍填充契约另见 `test_skill_relevance_tiering.py::TestTwoPassBudget`。
        """
        skills = []
        for i in range(5):
            body = f"## 核心约束\n" + ("约束" * 750) + "\n"  # ~1500 字符
            sk = _write(
                tmp_path / f"B{i}.md",
                _skill_md(trigger={"always": True}, body=body),
            )
            skills.append((sk, "always"))
        # 指针各 ~500（撞 max_chars_per_pointer）；budget 1200 → 装 2 张，跳 3 张
        block, loaded = render_triggered_block(skills, total_char_budget=1200)
        assert len(loaded) <= 4, f"至少不该全 5 张都进，实得 {loaded}"
        err = capsys.readouterr().err
        assert "total_char_budget" in err
        assert "用满" in err


class TestAutoInvocationPolicy:
    """方案 A：引擎侧硬拦截声明禁止自动调用的技能（frontmatter 或正文声明均生效）。"""

    def test_frontmatter_disable_blocks_even_with_always_and_keywords(self, tmp_path: Path):
        sk = _write(
            tmp_path / "B12.md",
            "---\ntype: skill\ndisable-model-invocation: true\n"
            "trigger:\n  always: true\n  keywords: [spec]\n---\n# B12\n",
        )
        matched, reason = match_skill(sk, "implement spec")
        assert matched is False
        assert reason == "disabled-auto-invocation"

    def test_trigger_invocation_manual_only_blocks(self, tmp_path: Path):
        sk = _write(
            tmp_path / "B13.md",
            _skill_md(trigger={"invocation": "manual_only", "always": True, "keywords": ["sql"]}),
        )
        matched, reason = match_skill(sk, "write sql")
        assert matched is False
        assert reason == "disabled-auto-invocation"

    def test_body_disable_declaration_blocks_auto_recall(self, tmp_path: Path):
        sk = _write(
            tmp_path / "B14.md",
            _skill_md(
                trigger={"always": False, "keywords": ["retrospective"]},
                body="# 回顾\n该技能设置了 disable-model-invocation: true，即禁止模型自动调用。\n",
            ),
        )
        matched, reason = match_skill(sk, "run retrospective")
        assert matched is False
        assert reason == "disabled-auto-invocation"


class TestAsciiWholeWordDefault:
    """2026-12-07：纯 ASCII keyword 默认整词边界匹配，避免子串误触发；中文照旧子串匹配。"""

    def test_short_ascii_keyword_does_not_match_inside_longer_word(self, tmp_path: Path):
        sk = _write(
            tmp_path / "A06.md",
            _skill_md(trigger={"always": False, "keywords": ["spec", "RED", "LOC", "None"]}),
        )
        # respect / redirect / block / component 均不应触发
        matched, _ = match_skill(sk, "respect redirect block component")
        assert matched is False

        # 独立整词正常触发
        matched_ok, reason = match_skill(sk, "write a spec for this module")
        assert matched_ok is True and reason == "keyword:spec"

    def test_chinese_keyword_still_matches_as_substring(self, tmp_path: Path):
        sk = _write(
            tmp_path / "B01.md",
            _skill_md(trigger={"always": False, "keywords": ["慢查询排查"]}),
        )
        matched, reason = match_skill(sk, "请帮我做一次数据库慢查询排查方案")
        assert matched is True and reason == "keyword:慢查询排查"


class TestExplicitOnlyRecallMode:
    """2026-12-07：explicit_only 模式下关掉自由文本关键词/文件模式自动召回，仅放行 always: true。"""

    def test_explicit_only_blocks_keyword_and_pattern_but_keeps_always(self, tmp_path: Path, monkeypatch):
        from engine.skill_trigger import score_skill

        kw_sk = _write(
            tmp_path / "B01.md",
            _skill_md(trigger={"always": False, "keywords": ["慢查询排查"], "file_patterns": ["*.py"]}),
        )
        always_sk = _write(
            tmp_path / "B05.md",
            _skill_md(trigger={"always": True, "keywords": []}),
        )
        monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")

        m_kw = score_skill(kw_sk, "做一次慢查询排查")
        assert m_kw.matched is False and m_kw.reason == "explicit-only"

        m_always = score_skill(always_sk, "任意任务")
        assert m_always.matched is True and m_always.reason == "always"

        # 显式传 recall_mode="auto"（供 run_manifest 预览用）仍可产出建议
        m_preview = score_skill(kw_sk, "做一次慢查询排查", recall_mode="auto")
        assert m_preview.matched is True and m_preview.reason == "keyword:慢查询排查"


class TestStepDeclaredSkills:
    """2026-12-07：工作流步骤级 skills 声明在 explicit_only 下直接放行、自动去重、并支持 env 透传。"""

    def test_step_skill_passes_explicit_only_and_dedupes_with_always(self, tmp_path: Path, monkeypatch):
        import json
        from engine.skill_trigger import discover_role_skills_scored

        step_sk = _write(
            tmp_path / "B32-Python测试.md",
            _skill_md(trigger={"always": False, "keywords": ["pytest"]}),
        )
        always_sk = _write(
            tmp_path / "B05-空集守卫.md",
            _skill_md(trigger={"always": True, "keywords": []}),
        )
        other_sk = _write(
            tmp_path / "B26-异步.md",
            _skill_md(trigger={"always": False, "keywords": ["asyncio"]}),
        )
        monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
        monkeypatch.setenv(
            "AGENT_STEP_SKILLS",
            json.dumps(["[[B32-Python测试]]", "B05-空集守卫"], ensure_ascii=False),
        )

        hits = discover_role_skills_scored(tmp_path, "使用 asyncio 写异步接口")
        by_stem = {m.path.stem: m for m in hits}
        assert set(by_stem.keys()) == {step_sk.stem, always_sk.stem}
        assert other_sk.stem not in by_stem
        assert by_stem[step_sk.stem].reason == "step"
        assert by_stem[step_sk.stem].step_declared is True
        # 同时在 always 和 step.skills 时去重，reason 保持 always
        assert by_stem[always_sk.stem].reason == "always"
        assert by_stem[always_sk.stem].always is True
        assert by_stem[always_sk.stem].step_declared is True

    def test_workflow_step_parses_skills_and_engineer_skills(self):
        from engine.workflow import WorkflowStep

        linear = WorkflowStep.from_yaml({
            "role": "后端工程师",
            "skills": ["[[B32-Python 测试策略与 pytest 实践]]", "B07-FastAPI共享资源async.md", "[[B32-Python 测试策略与 pytest 实践]]"],
        })
        assert linear.skills == ("B32-Python 测试策略与 pytest 实践", "B07-FastAPI共享资源async")

        loop = WorkflowStep.from_yaml({
            "type": "module_development_loop",
            "manifest_path": "10-项目/{project}/模块清单.md",
            "engineer_skills": {
                "backend": ["[[B32-Python 测试策略与 pytest 实践]]"],
            },
        })
        assert loop.engineer_skills == {"backend": ("B32-Python 测试策略与 pytest 实践",)}

    def test_role_invoke_build_env_sets_and_pops_step_skills(self, monkeypatch):
        import json
        from engine.role_invoke import RoleInvocation, _build_env

        monkeypatch.setenv("AGENT_STEP_SKILLS", '["stale"]')
        env_empty = _build_env(RoleInvocation(role="后端工程师", task="t", project="p"))
        assert "AGENT_STEP_SKILLS" not in env_empty

        env_with = _build_env(RoleInvocation(
            role="后端工程师", task="t", project="p",
            step_skills=("B32-Python测试",),
        ))
        assert json.loads(env_with["AGENT_STEP_SKILLS"]) == ["B32-Python测试"]


class TestUpstreamCandidateHints:
    """2026-12-07：上游候选提示（Recall-Assist）只输出非强制候选名，过滤 always/disabled 并限条数。"""

    def test_render_candidate_hints_filters_always_disabled_and_caps_limit(self, tmp_path: Path, monkeypatch):
        from engine.skill_trigger import render_candidate_hints

        _write(tmp_path / "B05-常驻.md", _skill_md(trigger={"always": True, "keywords": []}))
        _write(
            tmp_path / "B12-禁用.md",
            "---\ntype: skill\ndisable-model-invocation: true\ntrigger:\n  always: false\n  keywords: [asyncio]\n---\n# B12\n",
        )
        _write(tmp_path / "B26-异步.md", _skill_md(trigger={"always": False, "keywords": ["asyncio"]}))
        _write(tmp_path / "B27-队列.md", _skill_md(trigger={"always": False, "keywords": ["队列"]}))
        _write(tmp_path / "B28-风格.md", _skill_md(trigger={"always": False, "keywords": ["ruff"]}))

        # 即使当前处于 explicit_only 模式，候选提示仍能为上游产出初筛建议
        monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
        hints = render_candidate_hints(
            {"后端工程师": tmp_path},
            "用 asyncio 和队列做后台任务，再用 ruff 检查",
            max_items_per_role=2,
        )
        assert "系统候选技能提示（仅供参考，不会自动加载）" in hints
        assert "B05-常驻" not in hints
        assert "B12-禁用" not in hints
        # 限最多 2 条
        bullet_lines = [ln for ln in hints.splitlines() if ln.startswith("- 【后端工程师】")]
        assert len(bullet_lines) == 2

        # 无命中时返回空字符串
        assert render_candidate_hints({"后端工程师": tmp_path}, "完全无关的文案") == ""
