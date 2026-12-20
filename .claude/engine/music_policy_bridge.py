"""Read the vault's versioned music policy once for each project run."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from .config import VAULT_ROOT

SCENE_VALUES = ("vocal_song", "instrumental", "short_video_bgm", "game_loop")
NON_VOCAL_SCENES = frozenset({"instrumental", "short_video_bgm", "game_loop"})
_BRIEF_MODE_LINE = re.compile(r"(?im)^[ \t]*[-*]?[ \t]*(?:\*\*)?模式(?:\*\*)?[ \t]*[:：][ \t]*([^\r\n]*?)[ \t]*$")
_BRIEF_SCENE_LINE = re.compile(r"(?im)^[ \t]*[-*]?[ \t]*(?:\*\*)?场景(?:\*\*)?[ \t]*[:：][ \t]*([^\r\n]*?)[ \t]*$")
_UNRESOLVED_MODE_RE = re.compile(r"(?i)(?:\bor\b|/|[{}\[\]]|默认)")
_UNRESOLVED_SCENE_RE = re.compile(r"(?i)(?:\bor\b|/|[{}\[\]]|默认)")
_INSTRUMENTAL_VAL_RE = re.compile(r"(?i)^[`*]*instrumental[`*]*(?:\s*(?:[（(][^）)]*[）)])?(?:\s*[。.])?\s*)$")
_WITH_VOCALS_VAL_RE = re.compile(r"(?i)^[`*]*(?:with\s+vocals|含人声)[`*]*(?:\s*(?:[（(][^）)]*[）)])?(?:\s*[。.])?\s*)$")
_SCENE_VAL_RE = re.compile(
    r"(?i)^[`*]*(vocal_song|instrumental|short_video_bgm|game_loop)[`*]*(?:\s*(?:[（(][^）)]*[）)])?(?:\s*[。.])?\s*)$"
)


def parse_brief_mode(brief_path: Path) -> str:
    """解析创作简报 §9 模式字段（与 vault music-workbench 同口径）：
    返回 'instrumental' / 'with_vocals' / 'unspecified'；拒绝未填模板分隔符。"""
    if not brief_path.is_file():
        return "unspecified"
    text = brief_path.read_text(encoding="utf-8-sig", errors="replace")
    match = _BRIEF_MODE_LINE.search(text)
    if not match:
        return "unspecified"
    raw = match.group(1).strip()
    if _UNRESOLVED_MODE_RE.search(raw):
        return "unspecified"
    if _INSTRUMENTAL_VAL_RE.match(raw):
        return "instrumental"
    if _WITH_VOCALS_VAL_RE.match(raw):
        return "with_vocals"
    return "unspecified"


def parse_brief_scene(brief_path: Path) -> str:
    """解析创作简报 §9 显式场景枚举（封闭 4 选 1）；未填或为未决模板时按模式兜底，非法值直接报错。"""
    if brief_path.is_file():
        text = brief_path.read_text(encoding="utf-8-sig", errors="replace")
        match = _BRIEF_SCENE_LINE.search(text)
        if match:
            raw = match.group(1).strip()
            if raw and not _UNRESOLVED_SCENE_RE.search(raw):
                val = _SCENE_VAL_RE.match(raw)
                if val:
                    return val.group(1).lower()
                raise ValueError(
                    f"创作简报 场景 字段值非法：{raw!r}（允许值：{', '.join(SCENE_VALUES)}）"
                )
    return "instrumental" if parse_brief_mode(brief_path) == "instrumental" else "vocal_song"


def resolve_project_music_scene(project: str) -> dict:
    """返回项目音乐场景路由信息：
    - scene: vocal_song / instrumental / short_video_bgm / game_loop
    - mode: instrumental / with_vocals / unspecified
    - skip_vocal_roles: 非人声场景（且未显式声明 with vocals）时为 True，跳过/休眠作词与和声编写
    """
    brief = VAULT_ROOT / "10-项目/music" / project / "inputs/创作简报.md"
    mode = parse_brief_mode(brief)
    scene = parse_brief_scene(brief)
    skip_vocal_roles = (mode == "instrumental") or (
        scene in NON_VOCAL_SCENES and mode != "with_vocals"
    )
    return {
        "scene": scene,
        "mode": mode,
        "skip_vocal_roles": skip_vocal_roles,
        "brief": str(brief) if brief.is_file() else None,
    }


def music_dormant_roles(scene_info: dict) -> frozenset[str]:
    """工作流模板的场景表是正式节点启停依据，是否已有音频不参与判断。"""
    return frozenset({"作词", "和声编写"}) if scene_info["skip_vocal_roles"] else frozenset()


def music_delivery_scope(dormant: set[str] | frozenset[str]) -> str:
    vocal = ("、".join(sorted(dormant)) + " 仅交停用占位，其余正式角色启用。"
             if dormant else "全部正式角色启用。")
    return (
        f"工作流按简报场景指定文字交付范围，优先于任务或上游文字里的停用建议。{vocal}"
        "暂缓生成或没有音频只影响实操和实测，混音师、母带工程师仍须交付书面方案。"
    )


def resolve_project_music_policy(project: str) -> dict:
    script = VAULT_ROOT / "00-系统/可执行技能/lyrics-audit/scripts/music_policy.py"
    if not script.is_file():
        return _legacy_vault_snapshot(project)
    spec = importlib.util.spec_from_file_location("vault_music_policy", script)
    if spec is None or spec.loader is None:
        raise RuntimeError("music policy resolver could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    brief = VAULT_ROOT / "10-项目/music" / project / "inputs/创作简报.md"
    return module.resolve_policy(brief_path=brief if brief.is_file() else None)


def _legacy_vault_snapshot(project: str) -> dict:
    """Temporary compatibility for engine main while the vault agent PR awaits merge.

    These are the prior documented v6 values, with their old-vault source explicit.
    Remove this bridge after the vault resolver is available in every deployment.
    """
    brief = VAULT_ROOT / "10-项目/music" / project / "inputs/创作简报.md"
    duration = 240  # 用户 2026-11-01 确认的普通歌曲默认交付上限。
    model = "v6"
    if brief.is_file():
        text = brief.read_text(encoding="utf-8-sig")
        match = re.search(r"^\s*-\s*时长上限秒\s*[：:]\s*(\d+)\b", text, re.M)
        if match:
            duration = int(match.group(1))
        model_match = re.search(r"^\s*-\s*模型档位\s*[：:]\s*(v6(?:-wild|-mini)?)\b", text, re.I | re.M)
        if model_match:
            model = model_match.group(1).lower()
    if not 0 < duration <= 480:
        raise ValueError("旧版 vault 项目交付上限须大于零且不超过既有 v6 单次能力档案 480 秒")
    def item(value, basis):
        return {"value": value, "basis": basis, "source": "legacy_vault_fallback"}
    source = "旧版 vault 的 Suno-执行.schema 与 Suno-UI-字符上限记录；等待 vault agent PR 合并"
    values = {
        "max_duration_s": item(duration, "用户确认默认值或项目简报 §9 覆盖；" + source),
        "style_hard_chars": item(1000, "既有 v6 Style 输入框核验值；" + source),
        "style_target_chars": item(950, "既有 1000 上限减 50 人工余量；" + source),
        "lyrics_hard_chars": item(5000, "既有 v6 Lyrics 输入框核验值；" + source),
        "title_hard_chars": item(100, "既有 v6 Title 输入框核验值；" + source),
        "tool_max_duration_s": item(480, "既有 v6 官方单次能力记录；" + source),
    }
    return {"schema_version": "legacy-vault-compat", "model": model,
            "brief": str(brief) if brief.is_file() else None, "values": values,
            "acoustic_guidance": {"status": "unspecified"},
            "compatibility_note": "vault 参数解析器未安装；使用旧版已记录值，待 vault agent PR 合并"}


def format_music_policy(snapshot: dict) -> str:
    values = snapshot["values"]
    keys = ("max_duration_s", "style_hard_chars", "style_target_chars",
            "lyrics_hard_chars", "title_hard_chars", "tool_max_duration_s")
    rows = [f"- {key}: {values[key]['value']}（{values[key]['source']}；{values[key]['basis']}）"
            for key in keys]
    if snapshot.get("compatibility_note"):
        rows.append(f"- 兼容状态：{snapshot['compatibility_note']}")
    guidance = snapshot["acoustic_guidance"]
    if guidance["status"] == "advisory":
        rows.append(f"- 发布平台声学建议：{guidance['platform']}，目标 {guidance['integrated_lufs_target']} LUFS，真峰值低于 {guidance['true_peak_dbtp_below']} dBTP；仅建议，依据：{guidance['basis']}")
    elif guidance["status"] == "unconfigured":
        rows.append(f"- 发布平台 {guidance['platform']} 尚无声学档案；请人工核定目标，不凭空推断数字")
    return "本次生效音乐参数（来自同一份版本化快照；§3 Lyrics 只放可复制内容）：\n" + "\n".join(rows)
