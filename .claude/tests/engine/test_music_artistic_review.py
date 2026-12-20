from pathlib import Path
from types import SimpleNamespace

from music_director import main as director
from suno_compiler import main as compiler


def test_review_reads_music_and_preserves_constraints(tmp_path, monkeypatch):
    project = "demo"
    base = tmp_path / "10-项目/music/demo"
    monkeypatch.setattr(director, "resolve_path", lambda rel, project: tmp_path / rel)
    monkeypatch.setattr(director, "resolve_project_music_scene", lambda project: {"skip_vocal_roles": False})
    for path in director._review_paths(project):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("必须保留男女应答，按 Suno 生成。", encoding="utf-8")
    (base / "Suno-prompt.md").write_text("平台字段哨兵", encoding="utf-8")
    monkeypatch.setattr(director, "build_system_prompt", lambda *args, **kwargs: ("艺术终审", "Suno"))
    def capture(system, prompt, task, project, outputs, audit):
        assert "男女应答" in prompt
        assert "不作为缺项" in prompt and "混音师" in prompt
        assert "平台字段哨兵" not in prompt and "Suno" not in prompt
        assert isinstance(system, tuple) and "Suno" not in "".join(system)
        assert outputs == ["10-项目/music/demo/艺术审定稿.md"]
        return 0
    monkeypatch.setattr(director, "_call_and_write", capture)
    assert director._run_review(project, "", None) == 0


def test_adapter_refuses_returned_review_without_model_call(tmp_path, monkeypatch):
    path = tmp_path / "艺术审定稿.md"
    path.write_text("审定：退修", encoding="utf-8")
    monkeypatch.setattr(compiler, "parse_args", lambda: SimpleNamespace(task=""))
    monkeypatch.setattr(compiler, "resolve_project", lambda args: "demo")
    monkeypatch.setattr(compiler, "_detect_aggregation_mode", lambda project: (True, [path]))
    assert compiler.main() == 1


def test_music_template_real_role_prompts(monkeypatch):
    from common import build_system_prompt
    from engine.workflow import load_workflow, role_to_skill_dir

    monkeypatch.setattr("engine.llm._append_token_audit", lambda *args, **kw: None)
    skills = Path(__file__).resolve().parents[2] / "skills"
    steps = load_workflow("音乐制作").steps
    entries = [role_to_skill_dir(step.role) for step in steps]
    assert entries[-2:] == ["music_director", "suno_compiler"]
    for step, entry in zip(steps, entries):
        assert (skills / entry / "main.py").is_file(), step.role
        static, _ = build_system_prompt(step.role, project="demo")
        assert static.strip(), step.role


def test_compiler_builds_real_prompt_before_model_call(tmp_path, monkeypatch):
    monkeypatch.setattr("engine.llm._append_token_audit", lambda *args, **kw: None)
    monkeypatch.setattr("sys.argv", ["main.py", "--task", "汇编", "--project", "demo"])
    monkeypatch.setattr(compiler, "resolve_path", lambda rel, project: tmp_path / rel)
    monkeypatch.setattr(compiler, "role_is_blocked", lambda role: False)
    monkeypatch.setattr(compiler, "set_role_status", lambda *args, **kw: None)
    base = tmp_path / "10-项目/music/demo"
    base.mkdir(parents=True)
    for name in compiler._required_aggregation_files("demo"):
        (base / name).write_text(f"测试输入 {name}", encoding="utf-8")
    review = base / "艺术审定稿.md"
    review.write_text("审定：通过\n保留副歌人群应答", encoding="utf-8")

    def capture(system, prompt, task, project, outputs, audit_extras):
        assert "红线穿透核对表" in system[0]
        assert "保留副歌人群应答" in prompt
        assert "测试输入 Suno-prompt.md" in prompt
        assert "Exclude Styles" in prompt
        assert outputs == ["10-项目/music/demo/final-Suno-prompt.md"]
        return 0

    monkeypatch.setattr(compiler, "_call_and_write", capture)
    assert compiler.main() == 0


def test_mixed_brief_keeps_artistic_requirements():
    brief = """## 9. 工具约束
- AI 工具：Suno
- 模型档位：v6-wild
- 生成次数：3
- 时长上限秒：90
- 场景：game_loop
- 模式：instrumental
- 语言：中文
## Suno 生成设置
- Weirdness：30
## 其他
保留弦乐"""
    clean = director.artistic_text(brief)
    for token in ("90", "game_loop", "instrumental", "中文", "保留弦乐"):
        assert token in clean
    for token in ("Suno", "模型档位", "生成次数", "Weirdness", "v6-wild"):
        assert token not in clean


def test_old_rejection_only_blocks_review(tmp_path, monkeypatch):
    from engine import artifact_check as ac
    monkeypatch.setenv("AGENT_ARTIFACT_CHECK", "fail")
    monkeypatch.setattr(ac, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr("engine.llm._append_token_audit", lambda *a, **kw: None)
    project = "demo"
    base = tmp_path / "10-项目/music/demo"
    (base / "指令").mkdir(parents=True)
    for name in ("创作 vision.md", "指令/给制作人.md"):
        (base / name).write_text("本轮已完成", encoding="utf8")
    review = base / "艺术审定稿.md"
    review.write_text("审定：退修\n段落需调整", encoding="utf8")

    def issues(n):
        return ac.run_check("produce", director.ROLE, project, occurrence=n)[1]

    assert not issues("1")
    assert issues("2")
    assert issues(None)
    review.unlink()
    assert issues("2")
    review.write_text("审定：通过\n段落符合简报", encoding="utf8")
    assert not issues("2")
    (base / "创作 vision.md").unlink()
    assert issues("1")


def test_legacy_brief_markdown_and_platform_only_sections():
    text = ("## 9. 工具约束\n- **AI 工具**：品牌代号\n- **模型档位**：v6-wild\n"
            "- **场景**：game_loop\n- **模式**：instrumental\n"
            "## 生成设置\n### 私有参数\nplatform_only\n## 10. 结尾\n保留尾奏")
    clean = director.artistic_text(text)
    assert "game_loop" in clean and "instrumental" in clean and "保留尾奏" in clean
    assert "品牌代号" not in clean and "v6-wild" not in clean and "platform_only" not in clean


def test_parse_artistic_review_three_states_and_strict_boundaries():
    from engine.artifact_check import artistic_review_issues, parse_artistic_review

    # 1. frontmatter 与首行（含行尾空白宽容）正常通过/退修
    assert parse_artistic_review("---\nverdict: pass\n---\n旋律与段落合规")[0] == "pass"
    assert parse_artistic_review("---\nverdict: pass\n---\n审定：通过   \n旋律与段落合规")[0] == "pass"
    assert parse_artistic_review("审定：通过   \n旋律与段落合规")[0] == "pass"
    assert parse_artistic_review("---\nverdict: revise\n---\n副歌节奏偏散")[0] == "revise"
    assert parse_artistic_review("审定：退修  \n副歌节奏偏散")[0] == "revise"

    # 2. 装饰/标题/半角冒号/句号/无正文/矛盾双写均判 format_error（绝不扫全文）
    for bad in (
        "**审定：通过**\n正文依据",
        "# 审定：通过\n正文依据",
        "审定: 通过\n正文依据",
        "审定：通过。\n正文依据",
        "审定：通过\n   ",
        "---\nverdict: pass\n---\n   ",
        "---\nverdict: pass\n---\n审定：退修\n自相矛盾",
        "前言说明\n审定：通过\n后续段落",
    ):
        status, issues = parse_artistic_review(bad)
        assert status == "format_error", (bad, status, issues)
        assert issues
        assert artistic_review_issues(bad) == issues


def test_director_review_retries_format_error_once_and_never_retries_revise(tmp_path, monkeypatch):
    monkeypatch.setattr(director, "resolve_path", lambda rel, project: tmp_path / rel)
    monkeypatch.setattr(director, "set_role_status", lambda *a, **kw: None)
    audits = []
    monkeypatch.setattr(director, "append_audit", lambda rec: audits.append(rec))
    rel = "10-项目/music/demo/艺术审定稿.md"

    # Case A: 首次格式错（Markdown 标题）-> 自动重试 1 次后通过
    calls = []
    responses = [
        f"<!-- FILE: {rel} -->\n# 审定：通过\n段落完整\n<!-- /FILE -->",
        f"<!-- FILE: {rel} -->\n---\nverdict: pass\n---\n审定：通过\n段落完整\n<!-- /FILE -->",
    ]
    def fake_call_a(sys_p, user_p, role):
        calls.append(user_p)
        return responses.pop(0)
    monkeypatch.setattr(director, "call_claude", fake_call_a)
    rc = director._call_and_write(("sys", ""), "base prompt", "终审", "demo", [rel], {"mode": "review"})
    assert rc == 0 and len(calls) == 2
    assert "上轮输出格式校验未通过" in calls[1]
    assert audits[-1]["result"] == "success" and audits[-1].get("format_retry") is True

    # Case B: 重试后仍格式错 -> 硬停并记 artistic_review_format_error（不混进 artistic_revision）
    audits.clear()
    calls_b = []
    def fake_call_b(sys_p, user_p, role):
        calls_b.append(user_p)
        return f"<!-- FILE: {rel} -->\n**审定：通过**\n段落完整\n<!-- /FILE -->"
    monkeypatch.setattr(director, "call_claude", fake_call_b)
    rc_b = director._call_and_write(("sys", ""), "base prompt", "终审", "demo", [rel], {"mode": "review"})
    from engine import role_invoke
    assert rc_b in role_invoke._PERMANENT_RC and len(calls_b) == 2
    assert audits[-1]["error"] == "artistic_review_format_error"

    # Case C: 真退修 -> 不重试，直接停链并记 artistic_revision
    audits.clear()
    calls_c = []
    def fake_call_c(sys_p, user_p, role):
        calls_c.append(user_p)
        return f"<!-- FILE: {rel} -->\n---\nverdict: revise\n---\n审定：退修\n编曲副歌能量不足\n<!-- /FILE -->"
    monkeypatch.setattr(director, "call_claude", fake_call_c)
    # 退修必须穿透外层进程重试，交给上游改稿。
    def launch(*args, **kwargs):
        rc = director._call_and_write(("sys", ""), "base prompt", "终审", "demo", [rel], {"mode": "review"})
        return SimpleNamespace(returncode=rc)
    monkeypatch.setattr(role_invoke.subprocess, "run", launch)
    monkeypatch.setattr(role_invoke.time, "sleep", lambda _: None)
    rc_c = role_invoke._execute_single(Path("main.py"), "终审", "demo", {})
    assert rc_c in role_invoke._PERMANENT_RC and len(calls_c) == 1
    assert audits[-1]["error"] == "artistic_revision"


def test_first_pass_keeps_only_musical_scope(tmp_path, monkeypatch):
    brief = tmp_path / "创作简报.md"
    brief.write_text("## 工具约束\n- AI 工具：Suno\n- 模型档位：v6\n- 场景：game_loop\n", encoding="utf8")
    monkeypatch.setattr(director, "resolve_path", lambda rel, project: brief)
    monkeypatch.setattr(director, "resolve_project_music_scene", lambda project: {"skip_vocal_roles": True})
    monkeypatch.setattr(director, "build_system_prompt", lambda *a, **kw: ("艺术方向", ""))
    for loader in ("load_rule_block", "load_genre_skill_block", "load_genre_primitive_block"):
        monkeypatch.setattr(director, loader, lambda *a: ("", ""))
    prompts = []
    monkeypatch.setattr(director, "_call_and_write", lambda sys, prompt, *a, **kw: prompts.append(prompt))
    role = SimpleNamespace(inputs=["创作简报.md"], outputs=["创作 vision.md"], rule_refs=[])
    director._run_first_pass("demo", "暂缓音频", role)
    prompt, = prompts
    assert "game_loop" in prompt and "Suno" not in prompt and "v6" not in prompt
    assert "不作为缺项" in prompt and "混音师" in prompt and "母带工程师" in prompt
    assert "作词、和声编写" in prompt and "仅交停用占位" in prompt
