"""
graph/build.py — 从 vault workflow template 构建 LangGraph

Phase 4a：仅支持 type=linear 步骤，构建线性 chain。
Phase 4b：支持 type=discussion，把多角色讨论 subgraph 作为父图的一个 node。
未来：parallel / 自定义条件路由由各 step 类型对应的 make_*_node 决定。
"""

from __future__ import annotations

from langgraph.graph import StateGraph, START, END

from ..role_loader import load_role
from ..workflow import WorkflowTemplate, WorkflowStep, role_to_skill_dir
from .human_gate_node import make_human_gate_node
from .generation_node import make_generation_loop_node, make_generation_node
from .module_dev_loop_node import make_module_development_loop_node
from .nodes import make_role_node, make_discussion_node, make_brainstorm_loop_node
from .state import ProjectState


def _normalize(name_or_alias: str) -> str:
    return load_role(name_or_alias).name


def _step_node_key(step: WorkflowStep, idx: int) -> str:
    """生成 LangGraph 内部唯一节点名。"""
    if step.type == "linear":
        role = _normalize(step.role)
        try:
            key = role_to_skill_dir(role)
        except ValueError:   # in_process 角色无 skills/ 目录（与 make_role_node 同一兜底）
            if load_role(role).executor != "in_process":
                raise
            key = load_role(role).name
        return f"step_{idx:02d}_{key}"
    if step.type == "discussion":
        # 中文名转 ASCII 替代字符以避免 graph key 问题
        safe = (step.name or "discussion").replace(" ", "_").replace("/", "_")
        return f"step_{idx:02d}_disc_{safe}"
    if step.type == "brainstorm-loop":
        safe = (step.name or "brainstorm").replace(" ", "_").replace("/", "_")
        return f"step_{idx:02d}_bsloop_{safe}"
    if step.type == "human_gate":
        safe = (step.gate or "gate").replace(" ", "_").replace("/", "_")
        return f"step_{idx:02d}_hg_{safe}"
    if step.type == "module_development_loop":
        return f"step_{idx:02d}_modloop"
    if step.type == "generation":
        return f"step_{idx:02d}_gen_{step.extras.get('kind', 'task')}"
    if step.type == "generation_loop":
        return f"step_{idx:02d}_genloop"
    raise NotImplementedError(
        f"工作流步骤 type='{step.type}' 暂不支持。"
        f"已支持：linear / discussion / brainstorm-loop / human_gate / module_development_loop / "
        f"generation / generation_loop。"
    )


def _step_match_target(step: WorkflowStep, target: str) -> bool:
    """步骤是否匹配 --start-from / --end-at 目标。

    - linear：按角色名匹配（中文名或英文别名都可，统一 normalize 后比较）
    - discussion / brainstorm-loop：按 step.name 匹配
      （不按 participants 匹配——避免参与者与后续 linear 步骤角色重名时锚点歧义）
    """
    if step.type == "linear":
        try:
            return _normalize(step.role) == _normalize(target)
        except Exception:
            return False
    if step.type in ("discussion", "brainstorm-loop"):
        return (step.name or "") == target
    if step.type == "human_gate":
        return (step.name or "") == target or (step.gate or "") == target
    if step.type == "module_development_loop":
        return (step.name or "") == target or target == "module_development_loop"
    return False


def _slice_steps(
    steps: tuple[WorkflowStep, ...],
    start_from: str | None,
    end_at: str | None,
) -> list[WorkflowStep]:
    out = list(steps)
    if start_from:
        for i, s in enumerate(out):
            if _step_match_target(s, start_from):
                out = out[i:]
                break
        else:
            raise ValueError(
                f"--start-from='{start_from}' 不匹配任何步骤"
                f"（linear 用角色名 / discussion 用讨论名）"
            )
    if end_at:
        for i in range(len(out) - 1, -1, -1):
            if _step_match_target(out[i], end_at):
                out = out[: i + 1]
                break
        else:
            raise ValueError(
                f"--end-at='{end_at}' 不匹配任何步骤"
                f"（linear 用角色名 / discussion 用讨论名）"
            )
    return out


# 供 run_manifest 等调用方复用，避免平行实现两套步骤切片逻辑
slice_steps = _slice_steps


# 模板 domain → 域 adapter 目录名归一化：工作流模板 frontmatter 沿用中文域名
# （"技术开发"，与角色基因 domain 字段同口径），而域 adapter 路径是
# `00-系统/规则/{se,music}/{角色}-视角.md`——引擎侧映射，不改模板/角色声明。
_ADAPTER_DOMAIN_ALIASES = {"技术开发": "se"}


def _adapter_domain(template_domain: str) -> str | None:
    d = (template_domain or "").strip()
    if not d:
        return None
    return _ADAPTER_DOMAIN_ALIASES.get(d, d)


def _make_node_for_step(
    step: WorkflowStep, halt_on_failure: bool, domain: str | None = None,
    role_occurrence: int | None = None,
):
    if step.type == "linear":
        return make_role_node(
            _normalize(step.role),
            halt_on_failure,
            post_compress=step.post_compress,
            pre_flight=step.pre_flight if (step.pre_flight or step.auto_split) else None,
            skip_if=step.skip_if,
            contract_overrides=step.contract_overrides,
            domain=domain,
            role_occurrence=role_occurrence,
            review=step.review,
            step_skills=step.skills,
        )
    if step.type == "discussion":
        return make_discussion_node(step, halt_on_failure, domain=domain)
    if step.type == "brainstorm-loop":
        return make_brainstorm_loop_node(step, halt_on_failure)
    if step.type == "human_gate":
        return make_human_gate_node(step, halt_on_failure)
    if step.type == "generation":
        return make_generation_node(step, halt_on_failure, domain=domain)
    if step.type == "generation_loop":
        return make_generation_loop_node(step, halt_on_failure, domain=domain)
    if step.type == "module_development_loop":
        return make_module_development_loop_node(step, halt_on_failure)
    raise NotImplementedError(f"未知步骤类型：{step.type}")


def build_graph(
    template: WorkflowTemplate,
    *,
    start_from: str | None = None,
    end_at: str | None = None,
):
    """从工作流模板构建可 invoke 的 StateGraph。

    返回 compile 后的 graph，调用 `.invoke(initial_state)` 执行。
    Phase 4b 支持 type=linear 与 type=discussion 混合的步骤序列。
    """
    sliced = _slice_steps(template.steps, start_from, end_at)
    if not sliced:
        raise ValueError("链路裁剪后为空")
    occurrences = _role_occurrences(template.steps)

    g = StateGraph(ProjectState)

    node_keys: list[str] = []
    for idx, step in enumerate(sliced):
        key = _step_node_key(step, idx)
        if key in node_keys:
            # 2026-07-18 评审修复：原来静默 continue 会无声吞掉重名步骤
            # （编译出的图比模板短，用户无告警）。重名即模板配置错误，fail-closed。
            raise ValueError(
                f"工作流 '{template.name}' 存在重名步骤节点 '{key}'"
                f"（第 {idx + 1} 步）。同类型多个 step 请用不同 name 区分。"
            )
        g.add_node(
            key,
            _make_node_for_step(
                step, template.halt_on_failure,
                domain=_adapter_domain(template.domain),
                role_occurrence=occurrences.get(id(step)),
            ),
        )
        node_keys.append(key)

    g.add_edge(START, node_keys[0])
    # 2026-07-18 评审修复（用户拍板）：halt 传播上移为顶层条件路由。
    # 原为纯线性边 + 每个 node 开头自检 state.halted —— halt 后 LangGraph 仍
    # 逐个执行剩余节点（各自返回 skipped 空跑），且每个新 node 作者都必须记得
    # 写 guard，漏写即 bug。现在任一节点置 halted=True 后图直接短路到 END。
    # 各 node 内的 halted guard **保留**作二线防御（subgraph 复用等场景仍需）。
    for i in range(len(node_keys) - 1):
        g.add_conditional_edges(
            node_keys[i],
            _halt_router,
            {"halt": END, "next": node_keys[i + 1]},
        )
    g.add_edge(node_keys[-1], END)

    return g.compile()


def _role_occurrences(steps) -> dict[int, int]:
    """同一角色在**完整模板**里出现多次时，每个 step 是第几次（1 起）。

    返回 {id(step): 第几次}；只出现一次的角色不在表里（不注入信号）。按完整
    模板算而非裁剪后：`--start-from 编曲` 时末尾的音乐总监仍是第 2 次。
    用 id 而不是 step 本身做键：两个同角色 step 字段完全相同，按值比较会撞。

    消费方：music_director 靠它分首次 / 汇编，不再按文件存在性猜
    （2026-10-07 `对我说好` 第 9 步缺件后静默退回首次模式）。
    """
    by_role: dict[str, list] = {}
    for step in steps:
        if step.type == "linear":
            by_role.setdefault(_normalize(step.role), []).append(step)
    return {
        id(step): n
        for group in by_role.values() if len(group) > 1
        for n, step in enumerate(group, 1)
    }


def _halt_router(state: ProjectState) -> str:
    """顶层 halt 路由：halted=True → 短路到 END，否则进下一节点。"""
    return "halt" if state.get("halted") else "next"
