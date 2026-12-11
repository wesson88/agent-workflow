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


def test_frontmatter_active_overrides_body_dormant_marker(tmp_path: Path, capsys):
    instruction = tmp_path / "给作曲.md"
    instruction.write_text(
        "---\nrole: 作曲\nstatus: active\n---\n\n**本项目状态：dormant**\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False
    err = capsys.readouterr().err
    assert "dormant 状态冲突" in err


def test_fallback_skips_at_most_one_h1_heading(tmp_path: Path):
    instruction = tmp_path / "给作词.md"
    instruction.write_text(
        "---\nrole: 作词\n---\n\n# 给作词\n\n**本项目状态：dormant**\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is True

    # Two H1 headings -> only the first is skipped, second is not marker
    instruction.write_text(
        "---\nrole: 作词\n---\n\n# 标题一\n# 标题二\n**本项目状态：dormant**\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False

    # H2 heading is not skipped
    instruction.write_text(
        "---\nrole: 作词\n---\n\n## 二级标题\n**本项目状态：dormant**\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False

    # Plain paragraph before marker is not skipped
    instruction.write_text(
        "---\nrole: 作词\n---\n\n说明段落。\n**本项目状态：dormant**\n",
        encoding="utf-8",
    )
    assert _detect_dormant(instruction) is False
