"""
test_role_runner.py — 声明驱动角色执行器 PoC（架构演进第 3 步）

策略：真实 vault 角色（母带工程师）+ 一次性 fixture 项目 + canned LLM 输出。
状态机/审计 monkeypatch 捕获，不触真实 .runtime-state / audit.jsonl。

覆盖：
- 八步流水行为等价核心点：指令内容进 context（v0.2 迁移回归的守卫）、
  rule_refs 注入、输出清单 = 声明 outputs、FILE 块写盘、audit success
- 注册表正文产出指引（D2 红利）
- dormant 识别 → 降级 scenario
- blocked 短路 / 无 FILE 块 → failed
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from engine.config import VAULT_ROOT

ROLE = "母带工程师"
PROJECT = "_runner-unit-test"


@pytest.fixture
def runner_env(monkeypatch):
    """fixture 项目 + 捕获钩子。真实 vault 只读（角色基因/注册表），
    项目目录一次性建删（10-项目 已 gitignore）。"""
    import engine.role_runner as rr

    proj = VAULT_ROOT / "10-项目" / "music" / PROJECT
    (proj / "指令").mkdir(parents=True, exist_ok=True)
    (proj / "指令" / f"给{ROLE}.md").write_text(
        "# 给母带工程师\n目标响度走流媒体基线，保持混音动态意图。",
        encoding="utf-8",
    )
    (proj / "创作 vision.md").write_text("# vision\n温暖民谣", encoding="utf-8")
    (proj / "Suno-prompt.md").write_text("# Suno\nfolk ballad", encoding="utf-8")
    (proj / "混音评估.md").write_text("# 混音评估\n低频略糊，其余达标", encoding="utf-8")

    captured: dict = {"status": [], "audit": []}
    monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
    monkeypatch.setattr(
        rr, "set_role_status",
        lambda name, **kw: captured["status"].append((name, kw.get("status"))),
    )
    monkeypatch.setattr(rr, "append_audit", captured["audit"].append)

    canned = (
        f"<!-- FILE: 10-项目/music/{{project}}/母带规格.md -->\n"
        f"# 母带规格\n流媒体响度基线\n<!-- /FILE -->\n"
        f"<!-- FILE: 10-项目/music/{{project}}/母带-Suno-retry补丁.md -->\n"
        f"无需 retry patch\n<!-- /FILE -->\n"
    )

    def fake_call(system_prompt, user_prompt, role_name):
        captured["system"] = system_prompt
        captured["user"] = user_prompt
        return canned

    monkeypatch.setattr(rr, "call_claude", fake_call)
    yield captured
    shutil.rmtree(proj, ignore_errors=True)


class TestRunRole:
    def test_full_pipeline(self, runner_env):
        from engine.role_runner import run_role

        result = run_role(ROLE, "常规母带", PROJECT)
        assert result.ok and result.returncode == 0
        # 声明 outputs 全部写盘 + RoleResult 携带
        spec = VAULT_ROOT / "10-项目" / "music" / PROJECT / "母带规格.md"
        patch = VAULT_ROOT / "10-项目" / "music" / PROJECT / "母带-Suno-retry补丁.md"
        assert spec.exists() and patch.exists()
        assert result.outputs and len(result.outputs) == 2

        user = runner_env["user"]
        # 指令内容真实进 context（v0.2 迁移回归守卫：{role} 已绑定）
        assert "目标响度走流媒体基线" in user
        assert "混音评估" in user
        # 输出清单 = 声明 outputs（{project} 已绑定）
        assert f"10-项目/music/{PROJECT}/母带规格.md" in user
        assert f"10-项目/music/{PROJECT}/母带-Suno-retry补丁.md" in user
        # 注册表正文产出指引（母带规格 已注册；补丁类未注册回退通用句）
        assert "最终交付规格" in user or "响度" in user
        # 状态机 + 审计
        assert ("母带工程师", "busy") in runner_env["status"]
        assert ("母带工程师", "success") in runner_env["status"]
        audit = runner_env["audit"][-1]
        assert audit["result"] == "success" and audit["runner"] == "in_process"

    def test_dormant_degrades(self, runner_env):
        from engine.role_runner import run_role

        instr = VAULT_ROOT / "10-项目" / "music" / PROJECT / "指令" / f"给{ROLE}.md"
        instr.write_text("本项目状态：dormant（不发布，不启动母带）", encoding="utf-8")
        result = run_role(ROLE, "", PROJECT)
        assert result.ok
        user = runner_env["user"]
        assert "dormant" in user and "严禁伪造完整业务内容" in user

    def test_blocked_short_circuit(self, monkeypatch):
        import engine.role_runner as rr
        from engine.role_runner import run_role

        monkeypatch.setattr(rr, "role_is_blocked", lambda name: True)
        result = run_role(ROLE, "t", PROJECT)
        assert result.status == "failed" and result.returncode == 1
        assert "blocked" in (result.error or "")

    def test_fanout_expands_dormant_roles_too(self):
        """2026-09-06 契约变更：dormant 角色**照样扇出指令**，只是内容标 dormant。

        原用例断言 dormant 角色被从扇出里剔掉。那条路整链必挂：dormant 角色收不到
        `指令/给<自己>.md` → 角色基因声明的 `consumes: [[给音乐角色]]` 实例缺失 →
        artifact_check 判 consume:fail → exit -3 → halt_on_failure 中断全链
        （2026-09-06「黄金三秒」实测，挂在第 3 节点 作词）。

        也不能改成"跳过 dormant 节点"：下游要吃它的产物（`角色-作曲` 的 inputs 含
        `词作.md`、consumes 含 `[[词作]]`），跳过只是把同一个 consume:fail 挪给作曲。
        """
        from engine.role_runner import _expand_fanout_outputs, _parse_dormant_roles

        text = (
            "| 角色 | 决策 | 依据 |\n"
            "| **混音师** | **dormant** | Suno 一体出 |\n"
            "| 母带工程师 | dormant | 同上 |\n"
            "| 作词 | active | - |\n"
        )
        assert _parse_dormant_roles(
            text, ["作词", "混音师", "母带工程师"]
        ) == {"混音师", "母带工程师"}

        class FanRole:
            name = "制作人"
            downstream = ("作词", "作曲", "混音师")
            outputs = ("x/制作计划.md", "x/指令/给{role}.md")

        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory() as d:
            f = P(d) / "vision.md"
            f.write_text(text, encoding="utf-8")
            rels, dormant = _expand_fanout_outputs(
                FanRole(), ["x/制作计划.md", "x/指令/给{role}.md"], [f],
            )
        # dormant 集照常返回（供 prompt 层决定怎么写那份指令）
        assert dormant == {"混音师"}
        # 但扇出一份都不少 —— 混音师 dormant 也在里面
        assert rels == [
            "x/制作计划.md",
            "x/指令/给作词.md", "x/指令/给作曲.md", "x/指令/给混音师.md",
        ]

    def test_dormant_fanout_note_carries_marker(self):
        """扇出说明必须把工程判据（frontmatter status + 正文双写 marker）交给上游，
        否则它写的 dormant 指令检测不到 —— dormant 角色会当正常角色跑，伪造出一份不该存在的产物。"""
        from engine.role_runner import _DORMANT_MARKER, _build_user_prompt

        class R:
            name = "制作人"
            style = ""

        prompt = _build_user_prompt(
            R(), "p", "t", "ctx",
            ["x/指令/给作词.md", "x/指令/给作曲.md"],
            False, fanout_dormant={"作词"},
        )
        assert "status: dormant" in prompt
        assert "status: active" in prompt
        assert "以 frontmatter 的 `status` 字段为准" in prompt
        assert _DORMANT_MARKER in prompt
        assert "一份都不能少" in prompt
        assert "不扇出" not in prompt, "旧措辞会让上游漏写 dormant 角色的指令"

        active_only_prompt = _build_user_prompt(
            R(), "p", "t", "ctx",
            ["x/指令/给作词.md", "x/指令/给作曲.md"],
            False, fanout_dormant=set(),
        )
        assert "status: active" in active_only_prompt

    def test_detect_dormant_ignores_late_mention(self, tmp_path):
        """裸词 `dormant` 只在**正文开头**才算数。

        改成"照扇出、标 dormant"后，指令文件里讨论 dormant 会变常见（例如制作人
        在 `给作曲.md` 里说明"作词 dormant，歌词层约束已翻译进 Style 段"）。旧的
        2000 char 窗口会把这种提及误判成"作曲自己 dormant"，整轮降级输出。
        """
        from engine.role_runner import _detect_dormant

        active = tmp_path / "给作曲.md"
        active.write_text(
            "---\nrole: 作曲\n---\n\n# 给作曲\n\n"
            + "正常业务指令。" * 40                      # 推到 300 char 之外
            + "\n\n## 附注\n本项目 作词 已判 dormant，歌词层约束见 §3。\n",
            encoding="utf-8",
        )
        assert _detect_dormant(active) is False

        真 = tmp_path / "给作词.md"
        真.write_text(
            "---\nrole: 作词\n---\n\n**本项目状态：dormant**\n\n理由：instrumental。\n",
            encoding="utf-8",
        )
        assert _detect_dormant(真) is True

    def test_no_file_blocks_fails(self, runner_env, monkeypatch):
        import engine.role_runner as rr
        from engine.role_runner import run_role

        monkeypatch.setattr(rr, "call_claude", lambda s, u, r: "没有产出块的闲聊")
        result = run_role(ROLE, "t", PROJECT)
        assert result.status == "failed" and result.returncode == 1
        assert "no_file_blocks" in (result.error or "")
        audit = runner_env["audit"][-1]
        assert audit["result"] == "failed"


class TestSunoStyleMeasurement:
    """Style 段实测收编回归锁。

    历史背景（2026-07-26 CLI 壳瘦身时发现）：该实测原来只在
    music_composer/main.py（post-write 兜底），批量收编切 runner 后
    生产路径 audit 静默丢失 style_char_count / style_oversized 字段
    （凌晨四点 2026-07-25 实跑作曲 audit 实证）。本类锁定收编版行为。
    """

    def test_measure_helper(self):
        from engine.role_runner import _measure_suno_style_chars

        style = "acoustic folk, warm male smoky vocal, reggae offbeat"
        files = {
            "10-项目/music/x/曲作.md": "# 曲作\n正文",
            "10-项目/music/x/Suno-prompt.md": f"# Suno\n```\n{style}\n```\n尾注",
        }
        assert _measure_suno_style_chars(files) == len(style)
        # Suno-prompt.md 无 ``` 代码块 → None（不误报 0）
        assert _measure_suno_style_chars(
            {"10-项目/music/x/Suno-prompt.md": "没有代码块"}
        ) is None
        # 仅按文件名精确匹配：final-Suno-prompt.md（总监汇编产物）不在测量范围
        assert _measure_suno_style_chars(
            {"10-项目/music/x/final-Suno-prompt.md": "```\nabc\n```"}
        ) is None

    def test_composer_audit_carries_style_fields(self, monkeypatch):
        """作曲（outputs 声明含 Suno-prompt.md）经 runner 跑完，audit 必须带
        has_suno_prompt / style_char_count / style_oversized 三字段。"""
        import shutil as _shutil

        import engine.role_runner as rr
        from engine.role_runner import run_role

        proj = VAULT_ROOT / "10-项目" / "music" / PROJECT
        (proj / "指令").mkdir(parents=True, exist_ok=True)
        (proj / "指令" / "给作曲.md").write_text("# 给作曲\n写一首民谣", encoding="utf-8")
        (proj / "词作.md").write_text("# 词作\n歌词正文", encoding="utf-8")

        captured: dict = {"audit": []}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", captured["audit"].append)
        style = "warm folk ballad, male vocal, fingerpicked guitar"
        canned = (
            "<!-- FILE: 10-项目/music/{project}/曲作.md -->\n# 曲作\n<!-- /FILE -->\n"
            "<!-- FILE: 10-项目/music/{project}/Suno-prompt.md -->\n"
            f"# Suno\n```\n{style}\n```\n<!-- /FILE -->\n"
        )
        monkeypatch.setattr(rr, "call_claude", lambda s, u, r: canned)
        try:
            result = run_role("作曲", "写歌", PROJECT)
            assert result.ok
            audit = captured["audit"][-1]
            assert audit["has_suno_prompt"] is True
            assert audit["style_char_count"] == len(style)
            assert audit["style_oversized"] is False
        finally:
            _shutil.rmtree(proj, ignore_errors=True)

    def test_产物在但抽不出Style段时告警(self, monkeypatch, capsys):
        """2026-09-03：原先「产物在但正文没代码块」与「压根没这个产物」都走
        `None` 分支，**什么都不打印**，audit 记 null，整轮 success。实测
        `10-项目/music/湖向/Suno-prompt.md` 正文就是 `'x\\n'`（2 字节）。"""
        import shutil as _shutil

        import engine.role_runner as rr
        from engine.role_runner import run_role

        proj = VAULT_ROOT / "10-项目" / "music" / PROJECT
        (proj / "指令").mkdir(parents=True, exist_ok=True)
        (proj / "指令" / "给作曲.md").write_text("# 给作曲\n民谣", encoding="utf-8")
        (proj / "词作.md").write_text("# 词作\n歌词", encoding="utf-8")

        captured: dict = {"audit": []}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", captured["audit"].append)
        monkeypatch.setattr(rr, "call_claude", lambda s, u, r: (
            "<!-- FILE: 10-项目/music/{project}/曲作.md -->\n# 曲作\n<!-- /FILE -->\n"
            "<!-- FILE: 10-项目/music/{project}/Suno-prompt.md -->\n"
            "x\n<!-- /FILE -->\n"
        ))
        try:
            result = run_role("作曲", "写歌", PROJECT)
            assert result.ok, "仍算成功（本条只管告警，拦不拦是另一件事）"
            audit = captured["audit"][-1]
            assert audit["has_suno_prompt"] is True
            assert audit["style_char_count"] is None
            err = capsys.readouterr().err
            assert "抽不出 Style 段" in err
            assert "不代表合规" in err
        finally:
            _shutil.rmtree(proj, ignore_errors=True)

    def test_没有该产物时不告警(self, runner_env, capsys):
        """母带（outputs 不含 Suno-prompt.md）跑完不该冒出这条告警。"""
        from engine.role_runner import run_role

        run_role(ROLE, "常规母带", PROJECT)
        assert "抽不出 Style 段" not in capsys.readouterr().err

    def test_限额只有一个出处(self):
        """1000 此前在 role_runner 常量 / music_director 字面量 / 规则文档
        三处各写一遍。代码这两处已并到 `_SUNO_STYLE_HARD_LIMIT`。"""
        from pathlib import Path as _P

        import engine.role_runner as rr

        assert rr._SUNO_STYLE_HARD_LIMIT == 1000
        src = _P(rr.__file__).parent.parent / "skills" / "music_director" / "main.py"
        text = src.read_text(encoding="utf-8")
        assert "_SUNO_STYLE_HARD_LIMIT" in text
        code = [ln for ln in text.split("\n")
                if not ln.lstrip().startswith("#") and "> 1000" in ln]
        assert code == [], f"music_director 仍有字面量 1000 比较：{code}"

    def test_final前缀也算Suno产物(self):
        """判据从「精确等于 Suno-prompt.md」放宽到「以它结尾」，
        覆盖总监的 final-Suno-prompt.md；各环节补丁仍排除在外。"""
        from engine.role_runner import is_suno_prompt_output

        assert is_suno_prompt_output("10-项目/music/x/Suno-prompt.md")
        assert is_suno_prompt_output("10-项目/music/x/final-Suno-prompt.md")
        assert not is_suno_prompt_output("10-项目/music/x/编曲-Suno补丁.md")
        assert not is_suno_prompt_output("10-项目/music/x/混音-Suno-retry补丁.md")
        assert not is_suno_prompt_output("10-项目/music/x/W5-L1-Suno-prompt候选.md")


class TestFrontmatterLinkNormalization:
    """落盘前 frontmatter 链接规范化（治理三层的"主循环层"）。

    根因见 engine/frontmatter_links.py docstring：LLM 连 frontmatter 一起产出，
    引擎原样落盘，写错不报错但 Dataview 静默读到错值。
    """

    def test_contract_reaches_prompt(self, runner_env):
        """提示词层：frontmatter 契约必须进 user_prompt（不能再指望域 rule_refs）。"""
        from engine.role_runner import run_role

        run_role(ROLE, "常规母带", PROJECT)
        user = runner_env["user"]
        assert "frontmatter 硬约束" in user
        assert '禁止 `upstream: "[[a]], [[b]]"`' in user

    def test_c_class_output_is_normalized_on_disk(self, monkeypatch):
        """主循环层：LLM 产出 C 类写法 → 落盘时已被改成 block list。"""
        import shutil as _shutil

        import yaml

        import engine.role_runner as rr
        from engine.role_runner import run_role

        proj = VAULT_ROOT / "10-项目" / "music" / PROJECT
        (proj / "指令").mkdir(parents=True, exist_ok=True)
        (proj / "指令" / "给作曲.md").write_text("# 给作曲\n写一首民谣", encoding="utf-8")
        (proj / "词作.md").write_text("# 词作\n歌词正文", encoding="utf-8")

        captured: dict = {"audit": []}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", captured["audit"].append)
        canned = (
            "<!-- FILE: 10-项目/music/{project}/曲作.md -->\n"
            "---\n"
            "type: composition\n"
            'upstream: "[[创作 vision]], [[词作]]"\n'
            "---\n# 曲作\n<!-- /FILE -->\n"
            "<!-- FILE: 10-项目/music/{project}/Suno-prompt.md -->\n"
            "# Suno\n<!-- /FILE -->\n"
        )
        monkeypatch.setattr(rr, "call_claude", lambda s, u, r: canned)
        try:
            assert run_role("作曲", "写歌", PROJECT).ok
            written = (proj / "曲作.md").read_text(encoding="utf-8")
            fm = yaml.safe_load(written.split("---", 2)[1])
            # 落盘后是两个链接的 list，而不是一个字符串
            assert fm["upstream"] == ["[[创作 vision]]", "[[词作]]"]
            assert fm["type"] == "composition"
            audit = captured["audit"][-1]
            assert len(audit["frontmatter_link_fixes"]) == 1
            assert "曲作.md" in audit["frontmatter_link_fixes"][0]
            assert audit["frontmatter_problems"] == []
        finally:
            _shutil.rmtree(proj, ignore_errors=True)

    def test_clean_output_records_no_fixes(self, runner_env):
        """正确写法不该被改，audit 两个字段留空（避免噪声）。"""
        from engine.role_runner import run_role

        run_role(ROLE, "常规母带", PROJECT)
        audit = runner_env["audit"][-1]
        assert audit["frontmatter_link_fixes"] == []
        assert audit["frontmatter_problems"] == []


class TestMaterialDirScan:
    """素材目录扫描输入源（SE 收编批 1 · 原 PM collect_input_docs 收编）。"""

    def test_material_dir_scan_rules(self, tmp_path):
        """素材目录扫描约定（原 PM collect_input_docs）：排除 + 置顶排序。"""
        from engine.role_runner import _scan_material_dir

        (tmp_path / "zeta.md").write_text("z", encoding="utf-8")
        (tmp_path / "business_brief.md").write_text("brief", encoding="utf-8")
        (tmp_path / "alpha.md").write_text("a", encoding="utf-8")
        (tmp_path / "README.md").write_text("readme", encoding="utf-8")
        (tmp_path / "x.example.md").write_text("ex", encoding="utf-8")
        (tmp_path / ".hidden.md").write_text("h", encoding="utf-8")
        (tmp_path / "empty.md").write_text("  \n", encoding="utf-8")

        names = [p.name for p in _scan_material_dir(tmp_path)]
        assert names == ["business_brief.md", "alpha.md", "zeta.md"]
        assert _scan_material_dir(tmp_path / "不存在") == []

    def test_pm_e2e_material_scan_and_declared_inputs(self, monkeypatch):
        """PM（SE 收编批 1）经 runner：素材扫描进 context + 参考资料强制段 +
        声明 inputs（技术栈/PRD-输出模板）真被消费（修 T2.7 起两处声明-实施漂移）。"""
        import shutil as _shutil

        import engine.role_runner as rr
        from engine.role_runner import run_role

        pm_project = "_runner-pm-unit-test"
        proj = VAULT_ROOT / "10-项目" / pm_project
        (proj / "inputs").mkdir(parents=True, exist_ok=True)
        (proj / "inputs" / "business_brief.md").write_text(
            "# 业务简报\n做一个待办清单 API", encoding="utf-8",
        )
        (proj / "inputs" / "会议纪要.md").write_text(
            "# 纪要\n优先做增删改查", encoding="utf-8",
        )

        captured: dict = {"audit": []}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", captured["audit"].append)
        canned = (
            "<!-- FILE: 10-项目/{project}/PRD.md -->\n# PRD\n正文\n<!-- /FILE -->\n"
        )

        def fake_call(system_prompt, user_prompt, role_name):
            captured["user"] = user_prompt
            return canned

        monkeypatch.setattr(rr, "call_claude", fake_call)
        try:
            result = run_role("产品经理", "做待办 API", pm_project, domain="se")
            assert result.ok
            user = captured["user"]
            # 素材扫描进 context（business_brief 置顶由扫描顺序保证）
            assert "做一个待办清单 API" in user
            assert "优先做增删改查" in user
            # 参考资料章节强制段 + 相对链接（原 PM source_list 语义）
            assert "参考资料（Source Materials）" in user
            assert "- `business_brief.md` → `inputs/business_brief.md`" in user
            # 声明 inputs 真被消费：技术栈 + PRD-输出模板（旧 main.py 两处漂移的修复守卫）
            assert "=== 技术栈.md ===" in user
            assert "=== PRD-输出模板.md ===" in user
            audit = captured["audit"][-1]
            assert audit["result"] == "success"
            assert audit["outputs"] == [f"10-项目/{pm_project}/PRD.md"]
            assert audit["runner"] == "in_process"
        finally:
            _shutil.rmtree(proj, ignore_errors=True)

    def test_pm_missing_input_permanent_fail(self, monkeypatch):
        """素材目录空 + task 无效（占位值）→ rc=2 permanent（原 PM missing_input 语义）。"""
        import shutil as _shutil

        import engine.role_runner as rr
        from engine.role_runner import run_role

        pm_project = "_runner-pm-unit-test"
        proj = VAULT_ROOT / "10-项目" / pm_project
        (proj / "inputs").mkdir(parents=True, exist_ok=True)

        captured: dict = {"audit": []}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", captured["audit"].append)
        monkeypatch.setattr(
            rr, "call_claude",
            lambda *a: (_ for _ in ()).throw(AssertionError("不应触发 LLM 调用")),
        )
        try:
            result = run_role("产品经理", "", pm_project)
            assert result.returncode == 2 and result.status == "permanent_failed"
            assert "missing_input" in (result.error or "")
            assert captured["audit"][-1]["error"] == "missing_input"
        finally:
            _shutil.rmtree(proj, ignore_errors=True)


class TestAdapterDomainWiring:
    """域 adapter 生产接线（批 1 捆绑项）：模板 domain → adapter 目录名归一化。"""

    def test_adapter_domain_normalization(self):
        from engine.graph.build import _adapter_domain

        assert _adapter_domain("技术开发") == "se"   # SE 模板沿用中文域名
        assert _adapter_domain("music") == "music"
        assert _adapter_domain("se") == "se"
        assert _adapter_domain("") is None
        assert _adapter_domain("  ") is None


class TestModuleIdBinding:
    """module_id → {n} 绑定封闭规则（2026-10-15 视频域 prompt工程师按镜调用）。"""

    ENTRIES = ["a/{n}/{n}.image.md", "a/模式库.md"]

    def test_with_module_id_outputs_only_parameterized(self):
        from engine.role_runner import bind_module_id

        assert bind_module_id(self.ENTRIES, "S01", keep_unparameterized=False) == [
            "a/S01/S01.image.md",
        ]

    def test_with_module_id_inputs_keep_shared(self):
        from engine.role_runner import bind_module_id

        assert bind_module_id(self.ENTRIES, "S01", keep_unparameterized=True) == [
            "a/S01/S01.image.md", "a/模式库.md",
        ]

    def test_without_module_id_drops_parameterized(self):
        from engine.role_runner import bind_module_id

        for keep in (True, False):
            assert bind_module_id(self.ENTRIES, None, keep_unparameterized=keep) == [
                "a/模式库.md",
            ]

    @pytest.mark.parametrize("bad", ["../S01", "S01/x", "S 01", ""])
    def test_rejects_path_like_module_id(self, bad):
        from engine.role_runner import bind_module_id

        # 空串也拒：显式传空是调用方 bug，不静默当成未传
        with pytest.raises(ValueError):
            bind_module_id(self.ENTRIES, bad, keep_unparameterized=False)


class TestRunRoleModuleId:
    """真实 vault 基因 prompt工程师 v0.3.0：按镜调用只落本镜产物，越权写模式库被拒。"""

    PROMPT_ROLE = "prompt工程师"

    @pytest.fixture
    def video_env(self, monkeypatch):
        import engine.role_runner as rr

        proj = VAULT_ROOT / "10-项目" / "video" / PROJECT
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "分镜表.md").write_text("# 分镜表\n| S01 | 近景 | 3s |", encoding="utf-8")
        (proj / "视觉设定.md").write_text("# 视觉设定\n## 风格锚", encoding="utf-8")
        (proj / "prompt-模式库.md").write_text("# 模式库\n负向基线：blurry", encoding="utf-8")

        captured: dict = {"canned": ""}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", lambda rec: None)

        def fake_call(system_prompt, user_prompt, role_name):
            captured["user"] = user_prompt
            return captured["canned"]

        monkeypatch.setattr(rr, "call_claude", fake_call)
        yield proj, captured
        shutil.rmtree(proj, ignore_errors=True)

    @staticmethod
    def _file(rel: str, body: str) -> str:
        return f"<!-- FILE: {rel} -->\n{body}\n<!-- /FILE -->\n"

    def test_per_shot_call_writes_shot_dir(self, video_env):
        from engine.role_runner import run_role

        proj, captured = video_env
        base = "10-项目/video/{project}"
        captured["canned"] = (
            self._file(f"{base}/prompt/S01/S01.image.md", "# S01 image")
            + self._file(f"{base}/prompt/S01/S01.video.md", "# S01 video")
            + self._file(f"{base}/prompt/候选模式/S01.候选模式.md", "无")
        )
        result = run_role(self.PROMPT_ROLE, "按镜产包", PROJECT, module_id="S01")
        assert result.ok, result.error
        assert (proj / "prompt" / "S01" / "S01.image.md").exists()
        assert (proj / "prompt" / "S01" / "S01.video.md").exists()
        user = captured["user"]
        # 声明清单收窄：本镜三份，模式库不在产出清单、但作为输入进 context
        assert f"10-项目/video/{PROJECT}/prompt/S01/S01.image.md" in user
        assert f"10-项目/video/{PROJECT}/prompt-模式库.md" not in user.split("负向基线")[-1]
        assert "负向基线：blurry" in user

    def test_per_shot_call_cannot_write_pattern_library(self, video_env):
        from engine.role_runner import run_role

        proj, captured = video_env
        base = "10-项目/video/{project}"
        captured["canned"] = (
            self._file(f"{base}/prompt/S01/S01.image.md", "# S01 image")
            + self._file(f"{base}/prompt-模式库.md", "# 被逐镜覆盖")
        )
        result = run_role(self.PROMPT_ROLE, "按镜产包", PROJECT, module_id="S01")
        assert not result.ok and "undeclared_output_paths" in (result.error or "")
        assert "负向基线" in (proj / "prompt-模式库.md").read_text(encoding="utf-8")

    def test_strategy_call_declares_only_shared_outputs(self, video_env):
        from engine.role_runner import run_role

        proj, captured = video_env
        captured["canned"] = self._file(
            "10-项目/video/{project}/prompt-模式库.md", "# 模式库 v2",
        )
        result = run_role(self.PROMPT_ROLE, "定一致性策略", PROJECT)
        assert result.ok, result.error
        assert result.outputs == (f"10-项目/video/{PROJECT}/prompt-模式库.md",)
        assert "{n}" not in captured["user"]

    def test_module_id_on_role_without_n_outputs_fails_fast(self, monkeypatch):
        import engine.role_runner as rr
        from engine.role_runner import run_role

        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", lambda rec: None)
        monkeypatch.setattr(
            rr, "call_claude",
            lambda *a: (_ for _ in ()).throw(AssertionError("不应调用 LLM")),
        )
        result = run_role(ROLE, "t", PROJECT, module_id="S01")
        assert result.status == "permanent_failed" and "{n}" in (result.error or "")


class TestExternalAssets:
    """external_inputs 清单化注入 / external_outputs 不进 FILE 清单（2026-10-15 视频域）。"""

    @pytest.mark.parametrize("bad", ["/abs/x", "D:/x", "../x", "a/../b", ""])
    def test_rejects_non_relative_entries(self, bad):
        from engine.role_runner import validate_external_entry

        with pytest.raises(ValueError):
            validate_external_entry(bad)

    def test_note_lists_files_without_content(self, tmp_path, monkeypatch):
        import engine.config as cfg
        from engine.role_runner import external_assets_note

        monkeypatch.setattr(cfg, "ASSET_ROOT_TEMPLATE", str(tmp_path / "{domain}" / "{project}"))
        sel = tmp_path / "video" / "p1" / "assets" / "selected"
        sel.mkdir(parents=True)
        (sel / "S01_key.png").write_bytes(b"\x89PNG" + b"0" * 4096)
        note = external_assets_note("video", "p1", ["assets/selected/", "assets/voice/"], ["final/master.mp4"])
        assert "`assets/selected/S01_key.png`（4 KB" in note
        assert "`assets/voice/`（目录不存在或为空）" in note
        assert "不要为这些路径写 FILE 块" in note and "`final/master.mp4`" in note
        assert "PNG" not in note   # 只列清单不读内容

    def test_note_without_asset_root_degrades(self, monkeypatch):
        import engine.config as cfg
        from engine.role_runner import external_assets_note

        monkeypatch.setattr(cfg, "ASSET_ROOT_TEMPLATE", None)
        note = external_assets_note("video", "p1", ["assets/selected/"], [])
        assert "ASSET_ROOT 未配置" in note

    def test_editor_gene_external_outputs_not_in_file_list(self, tmp_path, monkeypatch):
        """真实基因 剪辑师：master.mp4 不再出现在必产 FILE 清单，selected/ 素材以清单注入。"""
        import engine.config as cfg
        import engine.role_runner as rr
        from engine.role_runner import run_role

        monkeypatch.setattr(cfg, "ASSET_ROOT_TEMPLATE", str(tmp_path / "{domain}" / "{project}"))
        sel = tmp_path / "video" / PROJECT / "assets" / "selected"
        sel.mkdir(parents=True)
        (sel / "S01_take.mp4").write_bytes(b"0" * 2048)
        proj = VAULT_ROOT / "10-项目" / "video" / PROJECT
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "分镜表.md").write_text("# 分镜表\n| S01 |", encoding="utf-8")

        captured: dict = {}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", lambda rec: None)

        def fake_call(system_prompt, user_prompt, role_name):
            captured["user"] = user_prompt
            return ("<!-- FILE: 10-项目/video/{project}/剪辑时间线.md -->\n"
                    "# 剪辑时间线\n<!-- /FILE -->\n")

        monkeypatch.setattr(rr, "call_claude", fake_call)
        try:
            result = run_role("剪辑师", "组装成片", PROJECT)
        finally:
            shutil.rmtree(proj, ignore_errors=True)
        assert result.ok, result.error
        assert result.outputs == (f"10-项目/video/{PROJECT}/剪辑时间线.md",)
        user = captured["user"]
        assert "请产出以下 1 份 FILE 块" in user
        assert "`assets/selected/S01_take.mp4`" in user
        assert "<!-- FILE: final/master.mp4" not in user and "### 1. `final/master.mp4`" not in user


class TestArtifactDirVsMaterialDir:
    """`/` 结尾目录分两类：`/inputs/` 素材目录才有 PM 综合提示与空素材底线（2026-10-16）。"""

    def test_classification(self):
        from engine.role_runner import is_material_dir

        assert is_material_dir("10-项目/{project}/inputs/")
        assert is_material_dir("10-项目/{project}/inputs/设计图/")
        assert not is_material_dir("10-项目/video/{project}/prompt/候选模式/")
        assert not is_material_dir("10-项目/video/{project}/审阅/")

    def test_empty_artifact_dir_neither_fails_nor_gets_pm_note(self, monkeypatch):
        """真实基因 prompt工程师 策略调用：候选模式/ 为空 + 占位 task 不判 missing_input，不注入参考资料章节。"""
        import engine.role_runner as rr
        from engine.role_runner import run_role

        proj = VAULT_ROOT / "10-项目" / "video" / PROJECT
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "分镜表.md").write_text("# 分镜表\n| S01 | G01 |", encoding="utf-8")
        (proj / "视觉设定.md").write_text("# 视觉设定", encoding="utf-8")
        captured: dict = {}
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", lambda rec: None)

        def fake_call(system_prompt, user_prompt, role_name, **kw):
            captured["user"] = user_prompt
            return "<!-- FILE: 10-项目/video/{project}/prompt-模式库.md -->\n# 模式库\n<!-- /FILE -->\n"

        monkeypatch.setattr(rr, "call_claude", fake_call)
        try:
            result = run_role("prompt工程师", "", PROJECT)
        finally:
            shutil.rmtree(proj, ignore_errors=True)
        assert result.ok, result.error
        assert "参考资料（Source Materials）" not in captured["user"]


class TestPathCorrectionRetry:
    """FILE 路径笔误 → 一次纠错重试（2026-10-18 视频域真实首跑：样片审阅漏写 video/ 段）。"""

    def test_wrong_path_then_corrected(self, monkeypatch):
        import engine.role_runner as rr
        from engine.role_runner import run_role

        proj = VAULT_ROOT / "10-项目" / "video" / PROJECT
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "分镜表.md").write_text("# 分镜表", encoding="utf-8")
        (proj / "视觉设定.md").write_text("# 视觉设定", encoding="utf-8")
        monkeypatch.setattr(rr, "role_is_blocked", lambda name: False)
        monkeypatch.setattr(rr, "set_role_status", lambda name, **kw: None)
        monkeypatch.setattr(rr, "append_audit", lambda rec: None)
        prompts: list[str] = []

        def fake_call(system_prompt, user_prompt, role_name, **kw):
            prompts.append(user_prompt)
            root = f"10-项目/{PROJECT}" if len(prompts) == 1 else f"10-项目/video/{PROJECT}"
            return f"<!-- FILE: {root}/审阅/资产审阅.md -->\n# 资产审阅\n<!-- /FILE -->\n"

        monkeypatch.setattr(rr, "call_claude", fake_call)
        try:
            result = run_role("样片审阅", "资产审阅", PROJECT)
            assert result.ok, result.error
            assert len(prompts) == 2 and "路径纠错" in prompts[1]
            assert (proj / "审阅" / "资产审阅.md").is_file()
            assert not (VAULT_ROOT / "10-项目" / PROJECT / "审阅" / "资产审阅.md").exists()
        finally:
            shutil.rmtree(proj, ignore_errors=True)
            shutil.rmtree(VAULT_ROOT / "10-项目" / PROJECT, ignore_errors=True)
