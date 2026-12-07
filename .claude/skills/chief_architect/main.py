"""
chief_architect/main.py — 首席架构师执行入口（Phase 2b vault-based）

输入（vault）：
  - 10-项目/{project}/PRD.md          产品需求文档
  - 00-系统/规则/se/技术栈.md             技术栈约束
  - 00-系统/规则/架构分解规则.md       分解方法论

输出（vault）：
  - 10-项目/{project}/系统设计.md
  - 10-项目/{project}/指令/给技术主管.md

CLI：
  python .claude/skills/chief_architect/main.py --task "..." --project myproj
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common import (
    parse_args, resolve_project, build_system_prompt, read_input_files,
    write_output_atomic, parse_claude_output_to_files,
    call_claude, append_audit, utc_now, render_required_outputs,
    load_rule_block, load_skill_block,
)
from engine import (
    set_role_status, role_is_blocked,
    project_dir, rules_dir, resolve_path,
)
from engine.role_loader import load_role

ROLE = "架构师"


def main() -> int:
    args = parse_args()
    task = (args.task or "").strip()
    project = resolve_project(args)

    if role_is_blocked(ROLE):
        print(f"[{ROLE}] status=blocked，跳过。", file=sys.stderr)
        return 1

    set_role_status(ROLE, status="busy", enforce_transition=False)

    proj_dir = project_dir(project)
    prd = proj_dir / "PRD.md"
    tech_stack = rules_dir() / "se" / "技术栈.md"
    decomp_rules = rules_dir() / "se" / "架构分解规则.md"
    role_def = load_role(ROLE)

    if not prd.exists():
        print(
            f"[{ROLE}] PRD 缺失：{prd}。请先跑产品经理生成 PRD。",
            file=sys.stderr,
        )
        set_role_status(
            ROLE, status="failed",
            increment_consecutive_failures=True, increment_error=True,
            enforce_transition=False,
        )
        append_audit({
            "timestamp": utc_now(), "role": ROLE, "project": project,
            "task": task, "result": "failed", "error": "missing_prd",
        })
        return 2

    system_prompt = build_system_prompt(ROLE, project=project)

    # Token 治理 v0.2 day2：架构分解规则 12K 全量读 → rule_refs 按章节展开。
    # 架构师在 frontmatter 自己声明依赖章节（§2/§3/§4/§5），剥离 §1/§6/§7/§8 水分。
    # rule_refs 缺失或全部展开失败 → 回退全量读，保持向后兼容。
    rule_block, source_hint = load_rule_block(role_def.rule_refs)
    print(f"[{ROLE}] 架构分解规则注入：{source_hint}")
    if rule_block:
        context = read_input_files([prd, tech_stack]) + "\n\n" + rule_block
    else:
        context = read_input_files([prd, tech_stack, decomp_rules])

    # D3 双路径 skill 加载：扫 task 描述 + PRD 关键词触发 A1-A5 等架构师 skill
    prd_text = prd.read_text(encoding="utf-8") if prd.exists() else ""
    skill_block, skill_hint = load_skill_block(
        ROLE, task or "", upstream_text=prd_text, domain="se",
    )
    if skill_block:
        print(f"[{ROLE}] 📚 skill_trigger（双路径）：{skill_hint}")
        context = context + "\n\n" + skill_block
    else:
        print(f"[{ROLE}] skill_trigger：{skill_hint}")

    base_prompt = (
        f"项目名：`{project}`\n\n"
        f"{context}\n\n---\n"
        f"本轮任务：{task or '按 PRD 完成架构分解'}\n\n"
        "技术栈约束严格按 `00-系统/规则/se/技术栈.md`，禁止引入未授权的库。\n"
    )

    design_prompt = base_prompt + (
        "**本次只输出系统设计文档**，不要输出任务清单，不要输出「给技术主管.md」内容。\n"
        "严格遵循『架构分解规则.md』，产出系统设计：含架构图、模块划分、数据流、API 契约；"
        "模块按业务域划分；技术选型严格对照技术栈。\n\n"
        "**禁止在系统设计中出现**：\n"
        "- 任务分配（哪位工程师做什么）\n"
        "- 工作量估算（estimate_hours）\n"
        "- 验收标准清单（Acceptance Criteria）\n"
        "- 任何给技术主管的指令性内容\n\n"
        "**系统设计文档体积约束**：\n"
        "- 总字符数 ≤ 12,000（约 6,000 汉字）\n"
        "- 每个模块说明 ≤ 500 字，精炼核心接口和数据结构即可\n"
        "- 严禁冗余重复：API 契约只写一次，不在多处重复列举\n"
        + render_required_outputs([f"10-项目/{project}/系统设计.md"])
    )

    from engine.skill_trigger import render_candidate_hints

    candidate_hints = render_candidate_hints(
        {
            "后端工程师": VAULT_ROOT / "20-知识" / "角色技能" / "se" / "后端工程师",
            "前端工程师": VAULT_ROOT / "20-知识" / "角色技能" / "se" / "前端工程师",
        },
        task or "",
        upstream_text=prd_text,
    )

    task_prompt = base_prompt + (
        "**本次只输出给技术主管的任务清单**，不要重复系统设计内容，"
        "不要输出架构图或模块拓扑。\n"
        "每项标注归属角色（后端/前端）、输入输出、验收标准、工作量（不超过 4 小时）。\n\n"
        "**派活 skill wikilink 约束（B1 D4 推广）**：\n"
        "- 在每个任务描述里**显式写出**该任务依赖的 skill `[[skill 文件名]]` wikilink\n"
        "- skill wikilink **只能从上文 §6 工程参考 skill 索引（F-技术主管 / F-后端 / F-前端 / F-架构）中挑**\n"
        "- 命名规约：`A<N>-标题` 架构师域 / `TL<N>-标题` 技术主管域 / `B<N>-标题` 后端域 / `F<N>-标题` 前端域\n"
        "- **禁止编造文件名**——不在索引里出现的 wikilink 一律不写\n"
        "- 不确定时对照 §6 索引显式判断是否需要写入（`explicit_only` 工作流不会靠下游 keyword 触发器兜底）\n"
        "- 用法示例：`任务 T01 实现用户登录 API，依赖 [[B07-FastAPI共享资源async]] + [[B05-空集守卫]]`\n"
        + (candidate_hints + "\n" if candidate_hints else "\n")
        + "**禁止在给技术主管文件中出现**：\n"
        "- 架构图（Mermaid / 文字图）\n"
        "- 数据库 Schema 详细字段列表（应在系统设计.md 中）\n"
        "- API 完整文档（仅需契约摘要即可）\n"
        "- 系统设计.md 中已有的大段重复内容\n\n"
        "**给技术主管文件体积约束**：\n"
        "- 总字符数 ≤ 8,000\n"
        "- 每个任务条目 ≤ 200 字，清晰标注 id/title/role/estimate_hours/depends_on\n\n"
        "**文件首部 frontmatter 必须包含 `project_type` 字段**（用于驱动技术主管"
        "的对称跳过判断）：\n"
        "- `project_type: backend-only` — CLI / 库 / 工具 / 数据管线 / 后台 job / "
        "API-only 服务（无浏览器或移动端 UI）\n"
        "- `project_type: frontend-only` — 静态站 / 纯前端 SPA / 浏览器扩展 "
        "（无服务端业务逻辑）\n"
        "- `project_type: full-stack` — 同时含前端 UI 与后端服务\n\n"
        "frontmatter 模板示例：\n"
        "```yaml\n"
        "---\n"
        "type: tech-lead-brief\n"
        "project_type: backend-only   # 必填，driving 技术主管对称跳过\n"
        "from: 架构师\n"
        "to: 技术主管\n"
        "---\n"
        "```\n\n"
        + render_required_outputs([f"10-项目/{project}/指令/给技术主管.md"])
    )

    written = []
    for pass_name, user_prompt, fallback_name in [
        ("系统设计", design_prompt, "系统设计.md"),
        ("任务清单", task_prompt, "指令/给技术主管.md"),
    ]:
        print(f"[{ROLE}] 📝 生成{pass_name}...")
        try:
            raw_output = call_claude(system_prompt, user_prompt, ROLE)
        except Exception as e:
            print(f"[{ROLE}] Claude API 调用失败（{pass_name}）：{e}", file=sys.stderr)
            set_role_status(
                ROLE, status="failed",
                increment_consecutive_failures=True, increment_error=True,
                enforce_transition=False,
            )
            append_audit({
                "timestamp": utc_now(), "role": ROLE, "project": project,
                "task": task, "result": "failed", "error": str(e),
            })
            return 1

        output_files = parse_claude_output_to_files(raw_output)
        if not output_files:
            dest = proj_dir / fallback_name
            dest.parent.mkdir(parents=True, exist_ok=True)
            write_output_atomic(dest, raw_output)
            written.append(f"10-项目/{project}/{fallback_name}")
            print(f"[{ROLE}] 未检测到 FILE 标签，降级写入 {dest}")
        else:
            for rel_path, content in output_files.items():
                rel_resolved = rel_path.replace("{project}", project)
                dest = resolve_path(rel_resolved, project)
                write_output_atomic(dest, content)
                print(f"[{ROLE}] 写入: {dest}")
                written.append(rel_resolved)

    # 架构师 status 保持 monitoring（角色基因里的初始值），
    # 仅刷新 last_run + 重置失败计数；不强行转 idle，否则破坏 monitoring 语义
    set_role_status(
        ROLE, status="monitoring",
        reset_counters=True, enforce_transition=False,
    )
    append_audit({
        "timestamp": utc_now(), "role": ROLE, "project": project,
        "task": task, "result": "success", "outputs": written,
    })
    print(f"[{ROLE}] 完成，输出：{written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
