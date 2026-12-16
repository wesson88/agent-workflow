"""将艺术审定稿和工程补丁编译为 Suno 终稿。"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import (
    parse_args, resolve_project, build_system_prompt, read_input_files,
    write_output_atomic, parse_claude_output_to_files,
    call_claude, append_audit, utc_now, render_required_outputs,
    load_rule_block, load_genre_skill_block, load_genre_primitive_block,
)
from engine import (
    set_role_status, role_is_blocked,
    resolve_path, VAULT_ROOT,
)
from engine.artifact_check import artistic_review_issues
from engine.role_loader import load_role
from engine.music_policy_bridge import (
    resolve_project_music_policy,
    resolve_project_music_scene,
    format_music_policy,
)
from engine.wiring_audit import render_prompt_structure

ROLE = "Suno汇编器"
from engine.role_runner import (  # noqa: E402
    _SUNO_STYLE_HARD_LIMIT, is_suno_prompt_output, measure_style_chars,
    partition_declared_outputs, report_rejected_outputs,
)

# 超限即判失败的那一份产物。只有它 —— 它是 user 直接复制进 Suno 的终稿。
# 上游的 `Suno-prompt.md` 是基线，总监本来就会收窄它，在那儿拦等于把正常
# 中间态判成失败。
_BLOCKING_ARTIFACT = "final-Suno-prompt.md"

_AGGREGATION_REQUIRED = (
    "Suno-prompt.md",
    "编曲-Suno补丁.md",
    "和声-Suno补丁.md",
    "混音-Suno-retry补丁.md",
    "母带-Suno-retry补丁.md",
)
_AGGREGATION_REQUIRED_INSTRUMENTAL = (
    "Suno-prompt.md",
    "编曲-Suno补丁.md",
    "混音-Suno-retry补丁.md",
    "母带-Suno-retry补丁.md",
)


def _required_aggregation_files(project: str) -> tuple[str, ...]:
    scene_info = resolve_project_music_scene(project)
    if scene_info["skip_vocal_roles"]:
        return _AGGREGATION_REQUIRED_INSTRUMENTAL
    return _AGGREGATION_REQUIRED


def _measure_style_chars(output_files: dict[str, str]) -> tuple[str | None, int | None]:
    """从本轮写出的 Suno prompt 产物抽 Style 段。返回 (文件相对路径, 字符数)。

    没有该类产物 → (None, None)；有产物但抽不出代码块 → (路径, None)。
    **两种情况必须分开**：原实现都返回 `None`，调用方无从区分，于是「产物在但
    正文是 2 字节垃圾」与「本轮压根没这个产物」走同一条静默路径。
    """
    for rel_path, content in output_files.items():
        if not is_suno_prompt_output(rel_path):
            continue
        return rel_path, measure_style_chars(content)
    return None, None


def _validate_final_lyrics(output_files: dict[str, str], project: str) -> dict:
    """Use the vault's sole Lyrics contract parser for the written final prompt."""
    for rel_path in output_files:
        if Path(rel_path).name != _BLOCKING_ARTIFACT:
            continue
        script = (VAULT_ROOT / "00-系统" / "可执行技能" / "lyrics-audit"
                  / "scripts" / "lyrics_audit.py")
        if not script.is_file():
            return {"valid": False, "issues": [{"code": "validator_missing"}]}
        try:
            spec = importlib.util.spec_from_file_location("music_lyrics_contract", script)
            if spec is None or spec.loader is None:
                raise RuntimeError("cannot load Lyrics validator")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            target = resolve_path(rel_path, project)
            return module.validate_prompt_lyrics(str(target))
        except Exception as exc:
            return {"valid": False, "issues": [{"code": "validator_error",
                                                "detail": type(exc).__name__}]}
    return {"valid": False, "issues": [{"code": "missing_final_prompt"}]}


def _detect_aggregation_mode(project: str) -> tuple[bool, list[Path]]:
    """检测是否进汇编模式：按项目 scene 决定 5 件套或 4 件套必齐。

    返回 (is_aggregation, aggregation_inputs)：
    - aggregation_inputs 含必齐 Suno 文档 + 创作 vision + 可选 take反馈
    """
    base = f"10-项目/music/{project}"
    req_names = _required_aggregation_files(project)
    req_names = (*req_names, "艺术审定稿.md")
    required = [resolve_path(f"{base}/{fname}", project) for fname in req_names]
    if not all(p.exists() for p in required):
        return False, []

    optional = [
        resolve_path(f"{base}/创作 vision.md", project),
        resolve_path(f"{base}/inputs/创作简报.md", project),
    ]
    if "和声-Suno补丁.md" not in req_names:
        harmony_patch = resolve_path(f"{base}/和声-Suno补丁.md", project)
        if harmony_patch.exists():
            optional.insert(0, harmony_patch)
    inputs = required + [p for p in optional if p.exists()]
    return True, inputs


def _missing_aggregation_files(project: str) -> list[str]:
    base = f"10-项目/music/{project}"
    return [
        fname for fname in _required_aggregation_files(project)
        if not resolve_path(f"{base}/{fname}", project).exists()
    ]


def _run_aggregation(
    project: str, task: str, aggregation_inputs: list[Path], role_def,
) -> int:
    """汇编模式：聚合 5 文档 + 反馈 → final-Suno-prompt + 可选反馈分诊。"""
    output_rels = [f"10-项目/music/{project}/final-Suno-prompt.md"]

    system_prompt = build_system_prompt(ROLE, project=project)
    context = read_input_files(aggregation_inputs)
    project_text = context   # 同 first_pass：两条通道都只扫项目侧
    policy_snapshot = resolve_project_music_policy(project)
    context += "\n\n" + format_music_policy(policy_snapshot)

    rule_block, source_hint = load_rule_block(role_def.rule_refs)
    print(f"[{ROLE}] rule_refs 注入（汇编模式）：{source_hint}")
    if rule_block:
        context = context + "\n\n" + rule_block

    user_prompt = (
        f"项目名：`{project}`（写文件时把路径里的 `{{project}}` 占位符替换为本值）\n\n"
        f"{context}\n\n---\n"
        f"本轮汇编诉求：{task or '（未提供，请按默认汇编次序合成 final-Suno-prompt）'}\n\n"
        "作为平台适配器，请按 vault 规则 [[Suno-汇编次序]] 产 `final-Suno-prompt.md`：\n\n"
        "**汇编原则**：\n"
        "1. **基底**：作曲 Suno-prompt.md 的 Style + Exclude Styles + Lyrics 三字段是基底\n"
        "2. **下游补丁吸收**：编曲 / 和声 / 混音 / 母带 补丁中**确实需要修改 Style 或 Lyrics 的**条目，"
        "按以下优先级合入基底：\n"
        "   - 编曲段间 arrangement → 改 Lyrics inline tag（优先级最高，结构性变更）\n"
        "   - 和声层增补 → 改 Lyrics 对应 section inline tag（次优先级）\n"
        "   - 混音方向 → 改 Style（仅吸收非数字化方向词，如 mid-forward / round 等）\n"
        "   - 母带响度方向 → 改 Style（同上，仅方向词）\n"
        "3. **补丁声明「无需 patch」者直接跳过**\n"
        f"4. **Style 段硬上限 {policy_snapshot['values']['style_hard_chars']['value']} char**（按本次工具档案）：\n"
        f"   - 合入后用内部数一遍，超 {policy_snapshot['values']['style_hard_chars']['value']} char 必须按优先级裁剪："
        "Vocal 不可删 / Production 段最先砍 / Fusion 第 1 句可短化\n"
        f"   - **目标 ≤ {policy_snapshot['values']['style_target_chars']['value']} char**（保留配置中的人工微调余量）\n"
        "   - **禁止在 Style 段保留以 `No` / `Don't` 开头的排除词行**；明确排除项一律迁入独立 Exclude Styles 字段\n"
        "5. **Exclude Styles 独立字段**：按 [[Suno-汇编次序#4.3 Exclude Styles 输入契约 v1.0.0]] 在 §2 Style 代码块后"
        "固定输出 `### Exclude Styles` 及恰好一个代码块（不带 `No`/`Don't` 前缀的逗号分隔词；无排除项留空代码块）\n"
        "6. **Lyrics 段不受 Style 字符上限限制**；按 [[Suno-汇编次序#4.1 Lyrics 结构契约 v1.1.0（新终稿与新试验稿）]] 写结构标签、独立指令与完整唱词\n\n"
        "**输出结构**：\n"
        f"{render_prompt_structure('final-Suno-prompt')}\n"
        "艺术审定稿是本轮音乐约束；逐项对照简报、获准歌词、段落与声部，并核对红线原词。\n"
        f"{render_required_outputs(output_rels)}"
    )

    return _call_and_write(
        system_prompt, user_prompt, task, project, output_rels,
        audit_extras={
            "mode": "aggregation",
            "effective_policy": policy_snapshot,
        },
    )


def _call_and_write(
    system_prompt, user_prompt, task: str, project: str,
    declared_rels: list[str], audit_extras: dict,
) -> int:
    """LLM 调用 + 解析 FILE 块 + 落盘 + audit。两模式共享路径。"""
    try:
        raw_output = call_claude(system_prompt, user_prompt, ROLE)
    except Exception as e:
        print(f"[{ROLE}] LLM 调用失败：{e}", file=sys.stderr)
        set_role_status(
            ROLE, status="failed",
            increment_consecutive_failures=True, increment_error=True,
            enforce_transition=False,
        )
        append_audit({
            "timestamp": utc_now(), "role": ROLE, "project": project,
            "task": task, "result": "failed", "error": str(e),
            **audit_extras,
        })
        return 1

    output_files = parse_claude_output_to_files(raw_output)
    if not output_files:
        print(
            f"[{ROLE}] 未检测到 FILE 块。原始输出长度 {len(raw_output)}。",
            file=sys.stderr,
        )
        set_role_status(
            ROLE, status="failed",
            increment_consecutive_failures=True, increment_error=True,
            enforce_transition=False,
        )
        append_audit({
            "timestamp": utc_now(), "role": ROLE, "project": project,
            "task": task, "result": "failed", "error": "no_file_blocks",
            **audit_extras,
        })
        return 1

    # 声明过的照常落盘，没声明的拒写、本步判失败（同 role_runner）
    output_files, rejected = partition_declared_outputs(
        output_files, declared_rels, project,
    )
    written = []
    for rel_resolved, content in output_files.items():
        dest = resolve_path(rel_resolved, project)
        write_output_atomic(dest, content)
        print(f"[{ROLE}] 写入: {dest}")
        written.append(rel_resolved)

    if rejected:
        report_rejected_outputs(ROLE, rejected, declared_rels)
        set_role_status(
            ROLE, status="failed",
            increment_consecutive_failures=True, increment_error=True,
            enforce_transition=False,
        )
        append_audit({
            "timestamp": utc_now(), "role": ROLE, "project": project,
            "task": task, "result": "failed", "error": "undeclared_output_paths",
            "rejected_paths": rejected, "outputs": written, **audit_extras,
        })
        return 1

    extra_audit: dict = dict(audit_extras)
    policy_snapshot = audit_extras.get("effective_policy") or resolve_project_music_policy(project)
    style_limit = policy_snapshot["values"]["style_hard_chars"]["value"]
    extra_audit["effective_policy"] = policy_snapshot
    # 2026-09-03 去掉 `measure_style` 开关，改按**本轮实际写了什么**判定。
    # 原先只有 aggregation 调用点传 True；量不量取决于调用点记不记得传，
    # 与产物本身无关 —— 与 `commit_and_push(paths=None)` 同一类形状。
    style_path, style_chars = _measure_style_chars(output_files)
    if style_path is not None:
        style_oversized = (
            style_chars is not None and style_chars > style_limit
        )
        if style_chars is not None:
            marker = (f"⚠️ 超 {style_limit}"
                      if style_oversized else "✅")
            print(f"[{ROLE}] final Style 段字符数（Python len()）: "
                  f"{style_chars} {marker}")
        else:
            print(
                f"[{ROLE}] ⚠️ 产出了 {style_path} 但抽不出 Style 段"
                f"（正文无 ``` 代码块）—— 该产物大概率不可用，audit 的 "
                f"final_style_char_count 记为 null 不代表合规。",
                file=sys.stderr,
            )
        extra_audit.update({
            "final_style_path": style_path,
            "final_style_char_count": style_chars,
            "final_style_oversized": style_oversized,
        })

        if style_oversized and Path(style_path).name == _BLOCKING_ARTIFACT:
            # 2026-09-03：只拦总监的终稿，不拦中间产物。
            #
            # 依据：`final-Suno-prompt.md` 是 user 直接复制进 Suno 的那一份，
            # 超 1000 就是 Suno 侧截断 —— 拿到手才发现。而作曲的
            # `Suno-prompt.md` 是基线，总监下游本来就会收窄（实测
            # 1025→909 / 2314→868），在那儿拦等于把正常中间态判成失败。
            #
            # 文件**已经落盘**才拦：那份超限稿是排查依据（要看超在哪、砍哪段），
            # 删掉它等于把 LLM 这一轮的产出丢了。落盘 + 失败 = 证据留下、闸门关上。
            print(
                f"[{ROLE}] ❌ {style_path} 的 Style 段 {style_chars} char "
                f"超硬上限 {style_limit}。这是 user 直接复制进 Suno "
                f"的终稿，超限即被 Suno 截断。文件已落盘供排查，但本步判失败。"
                f"按 [[Suno-汇编次序]] 的优先级裁剪后重跑。",
                file=sys.stderr,
            )
            set_role_status(
                ROLE, status="failed",
                increment_consecutive_failures=True, increment_error=True,
                enforce_transition=False,
            )
            append_audit({
                "timestamp": utc_now(), "role": ROLE, "project": project,
                "task": task, "result": "failed", "error": "style_oversized",
                "outputs": written, **extra_audit,
            })
            return 1


    if audit_extras.get("mode") == "aggregation":
        lyrics_validation = _validate_final_lyrics(output_files, project)
        if lyrics_validation is not None:
            lyrics_valid = lyrics_validation.get("valid") is True
            extra_audit.update({
                "final_lyrics_format_valid": lyrics_valid,
                "final_lyrics_format_issues": lyrics_validation.get("issues", []),
            })
            if not lyrics_valid:
                print(
                    f"[{ROLE}] ❌ 终稿 Lyrics 格式校验失败；文件已留盘供排查。"
                    f"问题：{extra_audit['final_lyrics_format_issues']}",
                    file=sys.stderr,
                )
                set_role_status(
                    ROLE, status="failed",
                    increment_consecutive_failures=True, increment_error=True,
                    enforce_transition=False,
                )
                append_audit({
                    "timestamp": utc_now(), "role": ROLE, "project": project,
                    "task": task, "result": "failed", "error": "lyrics_format_invalid",
                    "outputs": written, **extra_audit,
                })
                return 1

    set_role_status(ROLE, status="success", reset_counters=True)
    set_role_status(ROLE, status="idle")
    append_audit({
        "timestamp": utc_now(), "role": ROLE, "project": project,
        "task": task, "result": "success", "outputs": written,
        **extra_audit,
    })
    print(f"[{ROLE}] 完成，输出：{written}")
    return 0



def main() -> int:
    args = parse_args()
    project = resolve_project(args)
    ready, inputs = _detect_aggregation_mode(project)
    if not ready:
        print("缺少艺术审定稿或场景所需平台补丁", file=sys.stderr)
        return 1
    review = next(p for p in inputs if p.name == "艺术审定稿.md")
    if artistic_review_issues(review.read_text(encoding="utf-8-sig")):
        print("艺术终审尚未通过", file=sys.stderr)
        return 1
    if role_is_blocked(ROLE):
        return 1
    set_role_status(ROLE, status="busy", enforce_transition=False)
    return _run_aggregation(project, args.task or "", inputs, load_role(ROLE))


if __name__ == "__main__":
    sys.exit(main())
