"""音乐方向制定与艺术终审。"""
from __future__ import annotations

import re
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
from engine.wiring_audit import render_prompt_structure
from engine.artifact_check import artistic_review_issues, parse_artistic_review
from engine.role_loader import load_role
from engine.music_policy_bridge import (
    resolve_project_music_scene,
    music_delivery_scope,
    music_dormant_roles,
)

ROLE = "音乐总监"
from engine.role_runner import partition_declared_outputs, report_rejected_outputs
_FIRST_PASS_OUTPUT_NAMES = ("创作 vision.md", "给制作人.md")

# 模式信号：引擎在同一角色于模板中出现多次时注入（graph/nodes.py），值为
# 本次是第几次出现（1 起）。本工作流里总监第 1 次 = 首次，第 2 次 = 艺术终审。
_OCCURRENCE_ENV = "AGENT_ROLE_OCCURRENCE"


def artistic_text(text):
    """Keep musical requirements when legacy project files also contain platform notes."""
    lines = []
    skip_depth = None
    for line in text.splitlines():
        heading = re.match(r"^(#+)\s+(.+)", line)
        if heading:
            depth = len(heading[1])
            if skip_depth is not None and depth <= skip_depth:
                skip_depth = None
            if skip_depth is None and re.search(r"生成设置|工具配置", heading[2]):
                skip_depth = depth
        if skip_depth is not None:
            continue
        # 简报 §9 混排平台参数与音乐需求，只剔除平台字段。
        if heading and "工具约束" in heading[2]:
            lines.append(heading[1] + " 创作约束")
            continue
        field = line.replace("*", "").replace("\x60", "")
        if re.match(r"^\s*[-| ]*(?:AI\s*工具|工具档位|生成工具|模型档位|生成次数|生成模型|模型版本|"
                    r"Exclude Styles|Weirdness|Style Influence|Audio Influence|More Options)\s*[:：|]",
                    field, re.I):
            continue
        line = re.sub(r"\[\[[^\]]*(?:suno|mcp)[^\]]*\]\]", "生成规范", line, flags=re.I)
        line = re.sub(r"suno(?:[- ]?prompt)?|\bMCP\b", "生成平台", line, flags=re.I)
        lines.append(line)
    return "\n".join(lines)


def director_system_prompt(project):
    static, dynamic = build_system_prompt(ROLE, project=project)
    return artistic_text(static), artistic_text(dynamic)


def _artistic_scope(project: str) -> str:
    dormant = music_dormant_roles(resolve_project_music_scene(project))
    return (
        "\n" + music_delivery_scope(dormant)
        + "只对候选角色提出启用建议，不更改正式节点状态。"
        "仅核对创作约束。适配层负责的设置已从艺术输入剥离，不作为缺项，不要求补填。"
        "制作人指令完整性与后续平台汇编不属于艺术终审范围。\n"
    )


def _review_paths(project):
    base = f"10-项目/music/{project}"
    names = ["inputs/创作简报.md", "创作 vision.md", "曲作.md", "编曲方案.md"]
    if not resolve_project_music_scene(project)["skip_vocal_roles"]:
        names.extend(["词作.md", "和声谱.md"])
    return [resolve_path(f"{base}/{name}", project) for name in names]


def _resolve_mode(project):
    signal = os.environ.get(_OCCURRENCE_ENV, "").strip()
    if signal == "1":
        return "first_pass"
    paths = _review_paths(project)
    if all(p.is_file() for p in paths):
        return "review"
    if signal or paths[1].exists():
        return "missing_upstream"
    return "first_pass"


def _run_review(project, task, role_def):
    base = f"10-项目/music/{project}"
    paths = _review_paths(project)
    for name in ("混音评估.md", "母带规格.md", "inputs/take反馈.md"):
        path = resolve_path(f"{base}/{name}", project)
        if path.is_file():
            paths.append(path)
    outputs = [f"{base}/艺术审定稿.md"]
    if paths[-1].name == "take反馈.md":
        outputs.append(f"{base}/反馈分诊.md")
    prompt = (artistic_text(read_input_files(paths)) + "\n" + artistic_text(task)
              + _artistic_scope(project) + render_prompt_structure("艺术审定稿") + "退修说明责任环节与原因。"
              "有试听反馈时另作反馈分诊。\n" + render_required_outputs(outputs))
    return _call_and_write(director_system_prompt(project),
                           prompt, task, project, outputs, {"mode": "review"})

def _run_first_pass(project: str, task: str, role_def) -> int:
    """L2-A 首次模式：读创作简报 → 产 vision + 给制作人指令。"""
    input_paths = [resolve_path(p, project) for p in role_def.inputs]
    output_rels = [
        p.replace("{project}", project) for p in role_def.outputs
        if Path(p).name in _FIRST_PASS_OUTPUT_NAMES
    ]

    existing_inputs = [p for p in input_paths if p.exists()]
    if not existing_inputs:
        print(
            f"[{ROLE}] 输入全部缺失：{[str(p) for p in input_paths]}。"
            f"请先在 inputs/ 放置创作简报。",
            file=sys.stderr,
        )
        set_role_status(
            ROLE, status="failed",
            increment_consecutive_failures=True, increment_error=True,
            enforce_transition=False,
        )
        append_audit({
            "timestamp": utc_now(), "role": ROLE, "project": project,
            "task": task, "result": "failed", "error": "missing_inputs",
            "mode": "first_pass",
        })
        return 2

    print(
        f"[{ROLE}] [首次模式] 读取到 {len(existing_inputs)} 份输入："
        f"{[p.name for p in existing_inputs]}",
        flush=True,
    )

    system_prompt = director_system_prompt(project)
    context = read_input_files(input_paths)
    # 拼 rule_block 之前的项目侧文本。封闭规则：**召回只看项目侧文本，规则文本
    # 与已注入的参考资料不参与召回**。两条通道都扫这个，详见
    # ability_loader.assemble_user_context 同位注释的实测。
    project_text = context

    rule_block, source_hint = load_rule_block(role_def.rule_refs)
    print(f"[{ROLE}] rule_refs 注入：{source_hint}")
    if rule_block:
        context = context + "\n\n" + rule_block

    # primitive 在 skill 之前：它带着「该流派全部角色技能的索引」，是下面挑
    # skill wikilink 的依据（见 user_prompt 里的 B1 约束）。顺序即阅读顺序 ——
    # 但**索引节不参与 skill 召回**，否则「菜单」会被读成「点过的菜」。
    prim_block, prim_hint = load_genre_primitive_block(ROLE, task, project_text)
    print(f"[{ROLE}] 流派 primitive：{prim_hint}")
    if prim_block:
        context = context + "\n\n" + prim_block

    skill_block, skill_hint = load_genre_skill_block(ROLE, task, project_text)
    print(f"[{ROLE}] skill_trigger：{skill_hint}")
    if skill_block:
        context = context + "\n\n" + skill_block

    user_prompt = (
        f"项目名：`{project}`（写文件时把路径里的 `{{project}}` 占位符替换为本值）\n\n"
        f"{context}\n\n---\n"
        f"本轮总监诉求：{task or '（未提供，请基于创作简报综合推导）'}\n\n"
        "请综合简报内容，作为音乐总监给出：\n"
        "1. `创作 vision.md` — 流派统一意图 / 情感主轴 / 风格锚域 / 跨角色契约要点\n"
        "2. `指令/给制作人.md` — 总监对制作人的明确交底（项目统筹边界 / 流派配比 / "
        "质量节点 / probational 角色 promote 或 dormant 决策）\n\n"
        "两份产物均按角色基因 §10 输出契约 + 产物schema §1/§2 章节要求落盘。\n\n"
        "**Skill wikilink 显式约束（B1 按需加载机制）**：在 `创作 vision.md` 和 `指令/给制作人.md` "
        "里，若你需要某 skill 文档传达统一意图（例如 `[[D1-R&B-三条工程铁律与鉴别法]]`、"
        "`[[Ar6-R&B-Fusion配比]]`），请显式写出 wikilink（格式 `[[X<编号>-<流派>-<标题>]]`）。"
        "下游制作人扇出指令时会进一步在 `给{下游}.md` 里挑选对应该下游目录的 skill wikilink。"
        "未写时退化到流派 keyword 触发整套 skill 兜底。可参考 [[F-{流派}]] §8 的 skill 索引按需挑选。"
        f"{render_required_outputs(output_rels)}"
    )

    return _call_and_write(
        system_prompt, artistic_text(user_prompt) + _artistic_scope(project), task, project, output_rels,
        audit_extras={"mode": "first_pass"},
    )


def _call_and_write(
    system_prompt, user_prompt, task: str, project: str,
    declared_rels: list[str], audit_extras: dict,
    *, _attempt: int = 0,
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
    missing = set(declared_rels) - set(output_files)
    if missing and not rejected:
        set_role_status(ROLE, status="failed", enforce_transition=False)
        append_audit({"timestamp": utc_now(), "role": ROLE, "project": project,
                      "result": "failed", "error": "missing_outputs", "missing": sorted(missing)})
        return 1

    if audit_extras.get("mode") == "review" and not rejected:
        review_entries = [
            (path, body) for path, body in output_files.items()
            if Path(path).name == "艺术审定稿.md"
        ]
        format_issues: list[str] = []
        has_revise = False
        for _, body in review_entries:
            status, issues = parse_artistic_review(body)
            if status == "format_error":
                format_issues.extend(issues)
            elif status == "revise":
                has_revise = True
        if format_issues and _attempt == 0:
            retry_note = (
                "\n\n---\n【上轮输出格式校验未通过，请仅修正格式后重新输出完整 FILE 块】\n"
                f"错误原因：{'；'.join(format_issues)}\n"
                "要求：`艺术审定稿.md` 须在 frontmatter 写 `verdict: pass` 或 `verdict: revise`"
                "（可同时在正文首行精确写「审定：通过」或「审定：退修」，不得加粗/加标题/用半角冒号或句号），"
                "且裁决后必须附非空正文依据。\n"
            )
            print(f"[{ROLE}] ⚠️ 艺术审定稿格式错误，自动重试 1 次：{format_issues}", file=sys.stderr)
            return _call_and_write(
                system_prompt, user_prompt + retry_note, task, project,
                declared_rels, {**audit_extras, "format_retry": True},
                _attempt=1,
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

    if audit_extras.get("mode") == "review":
        # role_invoke 将 2 视为需要外部干预。内部格式纠正已用尽或需上游改稿时，
        # 禁止通用子进程重试对同一份材料再次发起终审。
        if format_issues:
            set_role_status(ROLE, status="failed", enforce_transition=False)
            append_audit({
                "timestamp": utc_now(), "role": ROLE, "project": project,
                "result": "failed", "error": "artistic_review_format_error",
                "format_issues": format_issues, "outputs": written, **audit_extras,
            })
            return 2
        if has_revise:
            set_role_status(ROLE, status="failed", enforce_transition=False)
            append_audit({
                "timestamp": utc_now(), "role": ROLE, "project": project,
                "result": "failed", "error": "artistic_revision",
                "outputs": written, **audit_extras,
            })
            return 2
    set_role_status(ROLE, status="success", reset_counters=True)
    set_role_status(ROLE, status="idle")
    append_audit({
        "timestamp": utc_now(), "role": ROLE, "project": project,
        "task": task, "result": "success", "outputs": written,
        **audit_extras,
    })
    print(f"[{ROLE}] 完成，输出：{written}")
    return 0


def main() -> int:
    args = parse_args()
    task = (args.task or "").strip()
    project = resolve_project(args)

    if role_is_blocked(ROLE):
        print(f"[{ROLE}] status=blocked，跳过。", file=sys.stderr)
        return 1

    set_role_status(ROLE, status="busy", enforce_transition=False)

    role_def = load_role(ROLE)

    mode = _resolve_mode(project)
    if mode == "first_pass":
        return _run_first_pass(project, task, role_def)
    if mode == "review":
        return _run_review(project, task, role_def)

    missing = [p.name for p in _review_paths(project) if not p.is_file()]
    print(
        f"[{ROLE}] ❌ 艺术终审材料缺 {len(missing)} 份：{missing}。"
        f"本步判失败，不退回首次模式（那会覆盖第 1 步的 vision）。"
        f"补齐上游后重跑；确要重做第 1 步请设 {_OCCURRENCE_ENV}=1。",
        file=sys.stderr,
    )
    set_role_status(
        ROLE, status="failed",
        increment_consecutive_failures=True, increment_error=True,
        enforce_transition=False,
    )
    append_audit({
        "timestamp": utc_now(), "role": ROLE, "project": project,
        "task": task, "result": "failed", "error": "review_upstream_missing",
        "missing": missing, "mode": "review",
    })
    return 1


if __name__ == "__main__":
    sys.exit(main())
