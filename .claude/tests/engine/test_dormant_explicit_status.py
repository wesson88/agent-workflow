from pathlib import Path

from engine.role_runner import _detect_dormant, _validate_fanout_instructions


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


def test_validate_fanout_instructions_requires_explicit_status_and_matches_dormant():
    valid_outputs = {
        "10-项目/music/demo/指令/给作曲.md": "---\nrole: 作曲\nstatus: active\n---\n\n# 给作曲\n正常执行。\n",
        "10-项目/music/demo/指令/给作词.md": "---\nrole: 作词\nstatus: dormant\n---\n\n**本项目状态：dormant**\n纯音乐项目。\n",
        "10-项目/music/demo/非指令文档.md": "# 普通文档\n不需要 status。\n",
    }
    assert _validate_fanout_instructions(valid_outputs, fanout_dormant={"作词"}) == []

    # 缺失 status
    missing_status = {
        "10-项目/music/demo/指令/给作曲.md": "---\nrole: 作曲\n---\n\n# 给作曲\n",
    }
    errs = _validate_fanout_instructions(missing_status, fanout_dormant=set())
    assert len(errs) == 1 and "status" in errs[0]

    # 非法 status 枚举值
    bad_enum = {
        "10-项目/music/demo/指令/给作曲.md": "---\nrole: 作曲\nstatus: draft\n---\n\n# 给作曲\n",
    }
    errs = _validate_fanout_instructions(bad_enum, fanout_dormant=set())
    assert len(errs) == 1 and "draft" in errs[0]

    # 漏标 dormant 与误标 dormant
    mismatch = {
        "10-项目/music/demo/指令/给作词.md": "---\nrole: 作词\nstatus: active\n---\n\n# 给作词\n",
        "10-项目/music/demo/指令/给作曲.md": "---\nrole: 作曲\nstatus: dormant\n---\n\n# 给作曲\n",
    }
    errs = _validate_fanout_instructions(mismatch, fanout_dormant={"作词"})
    assert len(errs) == 2
    assert any("作词" in e and "须写 status: dormant" in e for e in errs)
    assert any("作曲" in e and "误标 status: dormant" in e for e in errs)

    # status 与正文首行标记不一致（双向拦截）
    body_mismatch = {
        "10-项目/music/demo/指令/给作词.md": "---\nrole: 作词\nstatus: dormant\n---\n\n# 给作词\n纯音乐项目。\n",
        "10-项目/music/demo/指令/给作曲.md": "---\nrole: 作曲\nstatus: active\n---\n\n**本项目状态：dormant**\n",
    }
    errs = _validate_fanout_instructions(body_mismatch, fanout_dormant={"作词"})
    assert len(errs) == 2
    assert any("作词" in e and "缺少" in e for e in errs)
    assert any("作曲" in e and "冲突" in e for e in errs)
