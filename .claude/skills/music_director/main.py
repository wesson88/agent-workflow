"""
music_director/main.py — 音乐总监执行入口（音乐域 L2-A 起步 + L3 收尾汇编节点）

双模式：

**首次模式**（链路第 1 步，inputs 只有创作简报）：
  输入：10-项目/music/{project}/inputs/创作简报.md
  输出：创作 vision.md + 指令/给制作人.md

**汇编模式**（链路末步，下游产物已全产）：
  输入：作曲产 Suno-prompt.md + 编曲/和声/混音/母带 4 份 Suno 补丁
       + 创作 vision.md（一致性参照）
       + 可选 inputs/take反馈.md（触发反馈分诊）
  输出：final-Suno-prompt.md（user 真正复制到 Suno 的最终版本，Style ≤ 1000 char）
       + 可选 反馈分诊.md（按反馈解析路由到对应角色 retry）

模式判定（`_resolve_mode`）：引擎经 env `AGENT_ROLE_OCCURRENCE` 告知本次是模板里
第几次出现的总监（1 = 首次，2 = 汇编）；汇编时 5 份 Suno 文档不齐即判失败，
不退回首次模式。直接 CLI 调用无该 env 时按文件推断，分不清时同样判失败。

汇编模式工程契约：
  - Style 段 ≤ 1000 char（JS String.length = Python len()，硬上限）
  - post-write 实测 final_style_char_count + audit 留痕
  - 汇编次序参 vault 规则 [[Suno-汇编次序]]
  - 反馈格式参 vault 规则 [[Suno-执行.schema#§5.3 总监汇编节点路径（降级 / 跨会话 / 严肃返工）]]

CLI：
  python .claude/skills/music_director/main.py --task "..." --project myproj
"""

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
from engine.role_loader import load_role
from engine.music_policy_bridge import (
    resolve_project_music_policy,
    resolve_project_music_scene,
    format_music_policy,
)
from engine.wiring_audit import render_prompt_structure

ROLE = "音乐总监"

# Style 测量函数由 role_runner 复用；上限由本次项目音乐参数快照提供。
# 旧常量仅用于历史测试构造边界样本，不作为当前判据。
from engine.role_runner import (  # noqa: E402
    _SUNO_STYLE_HARD_LIMIT, is_suno_prompt_output, measure_style_chars,
    partition_declared_outputs, report_rejected_outputs,
)

# 超限即判失败的那一份产物。只有它 —— 它是 user 直接复制进 Suno 的终稿。
# 上游的 `Suno-prompt.md` 是基线，总监本来就会收窄它，在那儿拦等于把正常
# 中间态判成失败。
_BLOCKING_ARTIFACT = "final-Suno-prompt.md"

# 首次模式只产这两份。角色基因 `outputs` 自 L3 收尾起列了 4 份（含汇编才产的
# final-Suno-prompt / 反馈分诊），原先首次模式照抄全量 → 2026-10-07 `对我说好`
# 第 1 步就凭空写出一份 v0 终稿 + 一份没有任何 take 反馈的「反馈分诊」。
_FIRST_PASS_OUTPUT_NAMES = ("创作 vision.md", "给制作人.md")

# 模式信号：引擎在同一角色于模板中出现多次时注入（graph/nodes.py），值为
# 本次是第几次出现（1 起）。本工作流里总监第 1 次 = 首次，第 2 次 = 汇编。
_OCCURRENCE_ENV = "AGENT_ROLE_OCCURRENCE"

# 汇编模式必要文件：vocal_song 需 5 份齐全；非人声场景（instrumental / short_video_bgm / game_loop）
# 豁免 和声-Suno补丁.md，4 份齐全即放行（依据 [[Suno-汇编次序]] v1.5.0）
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
    required = [resolve_path(f"{base}/{fname}", project) for fname in req_names]
    if not all(p.exists() for p in required):
        return False, []

    optional = [
        resolve_path(f"{base}/创作 vision.md", project),
        resolve_path(f"{base}/inputs/take反馈.md", project),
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


def _resolve_mode(project: str) -> str:
    """返回 first_pass / aggregation / missing_upstream。

    有引擎信号就照信号走，**不再看文件猜**。原先只按「5 份 Suno 文档齐不齐」
    推断，两头都会错：
      - 第 9 步时上游缺一份 → 静默退回首次模式、重写 vision（2026-10-07 `对我说好`
        实测，混音 / 母带把补丁写到拼错的目录，手动停链才没覆盖成）
      - 在跑完的项目上从头重跑 → 第 1 步直接进汇编
    无信号（直接 CLI 调用）时仍按文件推断，但「vision 已在、5 份不齐」这种
    分不清是哪一步的情况判 missing_upstream，宁可停下也不覆盖。
    """
    occurrence = os.environ.get(_OCCURRENCE_ENV, "").strip()
    missing = _missing_aggregation_files(project)
    if occurrence == "1":
        return "first_pass"
    if occurrence:
        return "aggregation" if not missing else "missing_upstream"
    if not missing:
        return "aggregation"
    vision = resolve_path(f"10-项目/music/{project}/创作 vision.md", project)
    return "missing_upstream" if vision.exists() else "first_pass"


def _has_take_feedback(aggregation_inputs: list[Path]) -> bool:
    return any(p.name == "take反馈.md" for p in aggregation_inputs)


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

    system_prompt = build_system_prompt(ROLE, project=project)
    context = read_input_files(input_paths)
    # 拼 rule_block 之前的项目侧文本。封闭规则：**召回只看项目侧文本，规则文本
    # 与已注入的参考资料不参与召回**。两条通道都扫这个，详见
    # ability_loader.assemble_user_context 同位注释的实测。
    project_text = context
    policy_snapshot = resolve_project_music_policy(project)
    context += "\n\n" + format_music_policy(policy_snapshot)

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
        system_prompt, user_prompt, task, project, output_rels,
        audit_extras={"mode": "first_pass", "effective_policy": policy_snapshot},
    )


def _run_aggregation(
    project: str, task: str, aggregation_inputs: list[Path], role_def,
) -> int:
    """汇编模式：聚合 5 文档 + 反馈 → final-Suno-prompt + 可选反馈分诊。"""
    has_feedback = _has_take_feedback(aggregation_inputs)

    print(
        f"[{ROLE}] [汇编模式] 5 必要文件全到位 + vision；"
        f"反馈解析：{'触发' if has_feedback else '未触发（无 take反馈.md）'}",
        flush=True,
    )

    output_rels = [f"10-项目/music/{project}/final-Suno-prompt.md"]
    if has_feedback:
        output_rels.append(f"10-项目/music/{project}/反馈分诊.md")

    system_prompt = build_system_prompt(ROLE, project=project)
    context = read_input_files(aggregation_inputs)
    project_text = context   # 同 first_pass：两条通道都只扫项目侧
    policy_snapshot = resolve_project_music_policy(project)
    context += "\n\n" + format_music_policy(policy_snapshot)

    rule_block, source_hint = load_rule_block(role_def.rule_refs)
    print(f"[{ROLE}] rule_refs 注入（汇编模式）：{source_hint}")
    if rule_block:
        context = context + "\n\n" + rule_block

    prim_block, prim_hint = load_genre_primitive_block(ROLE, task, project_text)
    print(f"[{ROLE}] 流派 primitive（汇编模式）：{prim_hint}")
    if prim_block:
        context = context + "\n\n" + prim_block

    skill_block, skill_hint = load_genre_skill_block(ROLE, task, project_text)
    print(f"[{ROLE}] skill_trigger（汇编模式）：{skill_hint}")
    if skill_block:
        context = context + "\n\n" + skill_block

    fb_section = ""
    if has_feedback:
        fb_section = (
            "\n\n**反馈分诊任务（user 已提供 take 反馈）**：\n"
            "请按 vault 规则 [[Suno-执行.schema#§5.3 总监汇编节点路径（降级 / 跨会话 / 严肃返工）]] 解析反馈：\n"
            "1. 识别反馈点的角色归属（音色 → 作曲/混音 / 段间律动 → 编曲 / 和声层 → "
            "和声编写 / 响度 → 母带 / 跨角色 → 列出全部相关角色）\n"
            "2. 判断每个反馈点是否触发返工（重大偏离 vision → 返工；小幅偏好 → user 自行调）\n"
            "3. 若触发返工，给目标角色起草 retry 指令（明确：调什么 / 不动什么 / 验收口径）\n"
            "4. 产 `反馈分诊.md`，含「反馈逐条分诊表 + 触发的 retry 指令清单」"
        )

    user_prompt = (
        f"项目名：`{project}`（写文件时把路径里的 `{{project}}` 占位符替换为本值）\n\n"
        f"{context}\n\n---\n"
        f"本轮汇编诉求：{task or '（未提供，请按默认汇编次序合成 final-Suno-prompt）'}\n\n"
        "作为音乐总监收尾汇编，请按 vault 规则 [[Suno-汇编次序]] 产 `final-Suno-prompt.md`：\n\n"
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
        f"{fb_section}\n"
        f"{render_required_outputs(output_rels)}"
    )

    return _call_and_write(
        system_prompt, user_prompt, task, project, output_rels,
        audit_extras={
            "mode": "aggregation",
            "has_feedback": has_feedback,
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
    if mode == "aggregation":
        _, aggregation_inputs = _detect_aggregation_mode(project)
        return _run_aggregation(project, task, aggregation_inputs, role_def)

    # mode == "missing_upstream"：要汇编、5 份文件不齐
    missing = _missing_aggregation_files(project)
    print(
        f"[{ROLE}] ❌ 汇编所需的 Suno 文档缺 {len(missing)} 份：{missing}。"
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
        "task": task, "result": "failed", "error": "aggregation_upstream_missing",
        "missing": missing, "mode": "aggregation",
    })
    return 1


if __name__ == "__main__":
    sys.exit(main())
