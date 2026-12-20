"""音乐域单工作流 scene 闭集路由与 4/5 件套汇编回归测试。"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / ".claude"))

from engine import music_policy_bridge as mpb  # noqa: E402


def _load_music_director():
    script = REPO_ROOT / ".claude" / "skills" / "suno_compiler" / "main.py"
    spec = importlib.util.spec_from_file_location("music_director_scene_test", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MusicSceneRoutingTests(unittest.TestCase):
    def test_mode_terminal_punctuation_preserves_explicit_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            brief = Path(tmp) / "创作简报.md"
            brief.write_text("- 模式：`instrumental`。\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_mode(brief), "instrumental")
            self.assertEqual(mpb.parse_brief_scene(brief), "instrumental")

            brief.write_text("- 模式：instrumental。\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_mode(brief), "instrumental")

            brief.write_text("- 场景：game_loop\n- 模式：with vocals.\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_mode(brief), "with_vocals")

    def test_scene_and_mode_parsing_rejects_unfilled_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            brief = Path(tmp) / "创作简报.md"
            brief.write_text(
                "- 场景：vocal_song（人声歌曲）or instrumental（纯器乐）— 默认 vocal_song\n"
                "- 模式：instrumental（无人声）or with vocals（含人声）— 默认 with vocals\n",
                encoding="utf-8",
            )
            self.assertEqual(mpb.parse_brief_mode(brief), "unspecified")
            self.assertEqual(mpb.parse_brief_scene(brief), "vocal_song")

            brief.write_text("- **场景**：`short_video_bgm`\n- **模式**：`instrumental`\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_mode(brief), "instrumental")
            self.assertEqual(mpb.parse_brief_scene(brief), "short_video_bgm")

            # 旧简报无场景字段时按模式兜底
            brief.write_text("- 模式：instrumental\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_scene(brief), "instrumental")

    def test_resolve_project_music_scene_skip_vocal_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            proj_inputs = vault / "10-项目" / "music" / "demo" / "inputs"
            proj_inputs.mkdir(parents=True)
            brief = proj_inputs / "创作简报.md"

            with patch.object(mpb, "VAULT_ROOT", vault):
                # 1. 短视频纯音乐 -> 跳过作词/和声
                brief.write_text("- 场景：short_video_bgm\n- 模式：instrumental\n", encoding="utf-8")
                info = mpb.resolve_project_music_scene("demo")
                self.assertEqual(info["scene"], "short_video_bgm")
                self.assertTrue(info["skip_vocal_roles"])

                # 2. 短视频人声流（显式 with vocals 或中文 含人声） -> 保留作词/和声
                brief.write_text("- 场景：short_video_bgm\n- 模式：with vocals\n", encoding="utf-8")
                info = mpb.resolve_project_music_scene("demo")
                self.assertEqual(info["scene"], "short_video_bgm")
                self.assertFalse(info["skip_vocal_roles"])

                brief.write_text("- 场景：short_video_bgm\n- 模式：含人声\n", encoding="utf-8")
                info_zh = mpb.resolve_project_music_scene("demo")
                self.assertEqual(info_zh["scene"], "short_video_bgm")
                self.assertEqual(info_zh["mode"], "with_vocals")
                self.assertFalse(info_zh["skip_vocal_roles"])

                # 2b. 非法场景枚举值直接报错（fail-closed）
                for bad_scene in ("podcast", "短视频 BGM"):
                    brief.write_text(f"- 场景：{bad_scene}\n- 模式：instrumental\n", encoding="utf-8")
                    with self.assertRaises(ValueError):
                        mpb.parse_brief_scene(brief)

                # 3. 常规人声歌曲 -> 保留作词/和声
                brief.write_text("- 场景：vocal_song\n- 模式：with vocals\n", encoding="utf-8")
                info = mpb.resolve_project_music_scene("demo")
                self.assertFalse(info["skip_vocal_roles"])

    def test_music_director_aggregation_uses_4_files_for_non_vocal_and_5_for_vocal(self):
        md = _load_music_director()
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            proj_dir = vault / "10-项目" / "music" / "bgm_demo"
            (proj_dir / "inputs").mkdir(parents=True)
            brief = proj_dir / "inputs" / "创作简报.md"
            (proj_dir / "艺术审定稿.md").write_text("审定：通过", encoding="utf-8")
            (proj_dir / "创作 vision.md").write_text("# vision\n", encoding="utf-8")
            for fname in ("Suno-prompt.md", "编曲-Suno补丁.md", "混音-Suno-retry补丁.md", "母带-Suno-retry补丁.md"):
                (proj_dir / fname).write_text(f"# {fname}\n", encoding="utf-8")

            def fake_resolve(rel, project):
                return vault / rel

            with patch.object(mpb, "VAULT_ROOT", vault), \
                 patch.object(md, "resolve_path", side_effect=fake_resolve), \
                 patch.dict("os.environ", {"AGENT_ROLE_OCCURRENCE": "2"}):
                # 常规人声缺 和声-Suno补丁.md -> missing_upstream
                brief.write_text("- 场景：vocal_song\n- 模式：with vocals\n", encoding="utf-8")
                self.assertEqual(md._detect_aggregation_mode("bgm_demo")[0], False)
                self.assertEqual(md._missing_aggregation_files("bgm_demo"), ["和声-Suno补丁.md"])

                # 短视频纯音乐 4 件套齐全 -> 放行进入 aggregation
                brief.write_text("- 场景：short_video_bgm\n- 模式：instrumental\n", encoding="utf-8")
                self.assertEqual(md._detect_aggregation_mode("bgm_demo")[0], True)
                ok, inputs = md._detect_aggregation_mode("bgm_demo")
                self.assertTrue(ok)
                self.assertNotIn("和声-Suno补丁.md", [p.name for p in inputs])

    def test_blank_scene_does_not_swallow_next_line_and_trailing_period_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            brief = Path(td) / "创作简报.md"
            # 场景留空不应跨行吞掉下一行的模式
            brief.write_text("- 场景：\n- 模式：instrumental。\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_mode(brief), "instrumental")
            self.assertEqual(mpb.parse_brief_scene(brief), "instrumental")

            # 场景末尾带中英文句号应与模式同口径接受
            brief.write_text("- 场景：game_loop。\n- 模式：instrumental\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_scene(brief), "game_loop")
            brief.write_text("- 场景：short_video_bgm.\n", encoding="utf-8")
            self.assertEqual(mpb.parse_brief_scene(brief), "short_video_bgm")


def test_producer_follows_scene_even_if_direction_suspends_audio(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from engine import role_runner as rr
    from engine import music_policy_bridge as policy

    roles = ("作词", "作曲", "编曲", "和声编写", "混音师", "母带工程师")
    producer = SimpleNamespace(domain="music", name="制作人", downstream=roles)
    monkeypatch.setattr(policy, "VAULT_ROOT", tmp_path)
    brief = tmp_path / "10-项目/music/demo/inputs/创作简报.md"
    brief.parent.mkdir(parents=True)
    guidance = brief.parent.parent / "创作 vision.md"
    guidance.write_text("| 混音师 | dormant | 暂缓实操 |\n| 作词、母带工程师 | dormant | 同上 |\n", encoding="utf8")
    for scene, mode, expected in [
        ("vocal_song", "with vocals", set()),
        ("short_video_bgm", "with vocals", set()),
        ("vocal_song", "instrumental", {"作词", "和声编写"}),
        ("game_loop", "instrumental", {"作词", "和声编写"}),
    ]:
        brief.write_text(f"场景：{scene}\n模式：{mode}\n", encoding="utf8")
        files, inactive = rr._expand_fanout_outputs(
            producer, ["指令/给{role}.md"], [guidance], project="demo",
        )
        assert inactive == expected
        assert files == [f"指令/给{role}.md" for role in roles]


def test_combined_role_cell_is_exact_and_never_overrides_active():
    from engine.role_runner import _parse_dormant_roles
    rows = "| **混音师、母带工程师** | dormant | 无音频 |\n| 作曲 | active | 不是 dormant |\n"
    assert _parse_dormant_roles(rows, ["混音师", "母带工程师", "作曲", "母带"]) == {"混音师", "母带工程师"}


def test_legacy_status_with_notes_is_not_a_substring_match():
    from engine.role_runner import _parse_dormant_roles
    rows = (
        "| **作词**、**和声编写** | 声部 | **dormant**（纯音乐） |\n"
        "| 作曲 | active | dormant |\n"
        "| 编曲 | 非 dormant | 独立工作 |\n"
    )
    roles = ["作词", "和声编写", "作曲", "编曲"]
    assert _parse_dormant_roles(rows, roles) == {"作词", "和声编写"}


if __name__ == "__main__":
    unittest.main()
