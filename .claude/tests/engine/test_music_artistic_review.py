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
