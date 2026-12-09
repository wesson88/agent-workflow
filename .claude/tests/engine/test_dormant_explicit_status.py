from pathlib import Path

from engine.role_runner import _detect_dormant


def test_active_role_can_mention_other_dormant_role(tmp_path: Path):
    instruction = tmp_path / "给作曲.md"
    instruction.write_text(
        "---\nrole: 作曲\nstatus: active\n---\n\n"
        "# 给作曲\n作词 dormant，不等待词作。\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False


def test_frontmatter_dormant_status_is_explicit(tmp_path: Path):
    instruction = tmp_path / "给作词.md"
    instruction.write_text(
        "---\nrole: 作词\nstatus: dormant\n---\n\n# 给作词\n纯器乐项目。\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is True


def test_body_marker_is_explicit_and_other_no_start_is_not(tmp_path: Path):
    instruction = tmp_path / "给作词.md"
    instruction.write_text(
        "---\nrole: 作词\n---\n\n**本项目状态：dormant**\n\n# 给作词\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is True
    instruction.write_text(
        "---\nrole: 作曲\nstatus: active\n---\n\n# 给作曲\n本项目不启动作词。\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False
