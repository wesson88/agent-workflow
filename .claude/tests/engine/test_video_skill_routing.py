"""视频域（domain='video'）assemble_user_context 技能路由回归测试。

验证：
1. role.domain == 'video' 时，assemble_user_context 扫描 20-知识/角色技能/video/<角色>/
   而不是默认回退到 20-知识/角色技能/se/<角色>/；
2. 显式 wikilink 仅展开 video 域角色技能，不把项目文档/规则文档（如 [[视觉设定]]）
   误当作技能展开；
3. auto 模式下关键词可正常召回 video 域本角色技能，且不被 rule_block 污染。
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
def video_vault(tmp_path, monkeypatch):
    rules = tmp_path / "00-系统" / "规则"
    vskills = tmp_path / "20-知识" / "角色技能" / "video"
    proj = tmp_path / "10-项目" / "video" / "demo"

    _write(rules / "通用执行原则.md", "---\n---\n# 通用执行原则\n\n通用约束正文。\n")
    _write(proj / "视觉设定.md", "---\n---\n# 视觉设定\n\nNON_SKILL_PROJECT_DOC\n")
    _write(
        vskills / "prompt工程师" / "运镜词表与相机参数映射.md",
        "---\ntype: skill\nrole: prompt工程师\n"
        "trigger:\n  always: false\n  keywords:\n    - 运镜\n    - 推拉摇移\n  file_patterns: []\n---\n"
        "# 运镜词表与相机参数映射\n\nVIDEO_CAMERA_SKILL_MARKER\n",
    )
    _write(
        vskills / "分镜师" / "镜头机位与空间调度.md",
        "---\ntype: skill\nrole: 分镜师\n"
        "trigger:\n  always: false\n  keywords:\n    - 机位调度\n  file_patterns: []\n---\n"
        "# 镜头机位与空间调度\n\nVIDEO_STORYBOARD_SKILL_MARKER\n",
    )

    monkeypatch.setattr(engine, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(wikilink, "VAULT_ROOT", tmp_path)
    monkeypatch.delenv("AGENT_RUN_ID", raising=False)
    wikilink.invalidate_cache()
    yield tmp_path
    wikilink.invalidate_cache()


class _VideoPromptRole:
    name = "prompt工程师"
    domain = "video"
    rule_refs = ("[[通用执行原则]]",)


def _wikilink_names(ctx: str) -> list[str]:
    return re.findall(r"^=== Skill \(wikilink:\[\[(.*?)\]\]", ctx, flags=re.M)


class TestVideoSkillRouting:
    def test_video_role_auto_recalls_from_video_dir(self, video_vault, monkeypatch):
        monkeypatch.setenv("AGENT_SKILL_RECALL", "auto")
        ctx, hints = al.assemble_user_context(
            _VideoPromptRole(), "为第一场设计推拉摇移运镜", "", domain="video",
        )
        assert "VIDEO_CAMERA_SKILL_MARKER" in ctx
        assert "skill 目录不存在" not in hints["skill"]
        assert "keyword=1" in hints["skill"]

    def test_video_explicit_wikilink_filters_non_skill_docs(self, video_vault, monkeypatch):
        monkeypatch.setenv("AGENT_SKILL_RECALL", "explicit_only")
        ctx, _ = al.assemble_user_context(
            _VideoPromptRole(),
            "按 [[视觉设定]] 与 [[运镜词表与相机参数映射]] 生成镜头提示词",
            "跨角色参考 [[镜头机位与空间调度]]",
            domain="video",
        )
        names = _wikilink_names(ctx)
        assert "运镜词表与相机参数映射" in names
        assert "镜头机位与空间调度" in names
        assert "视觉设定" not in names
        assert "NON_SKILL_PROJECT_DOC" not in ctx
        assert "VIDEO_CAMERA_SKILL_MARKER" in ctx
        assert "VIDEO_STORYBOARD_SKILL_MARKER" in ctx
