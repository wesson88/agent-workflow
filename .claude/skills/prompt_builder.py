"""
prompt_builder.py — 系统提示词组装（单一职责：prompt 构造）

职责：
- build_system_prompt：从 vault 角色笔记组装 system prompt
- OUTPUT_FORMAT_SPEC：Claude 输出格式约束规范
- render_required_outputs：生成强约束 FILE 块输出清单
- _extract_dynamic_patch / _strip_evidence_lines：内部辅助

不依赖任何 I/O 或 API 调用（纯字符串构造），可独立测试。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine import load_role, RoleNotFound  # noqa: E402


# ── Claude 输出格式规范 ───────────────────────────────────
OUTPUT_FORMAT_SPEC = """
## 输出格式规范（强制遵守）

当你需要产出文件时，使用以下标签格式包裹每个文件的内容：

<!-- FILE: 相对路径/文件名.ext -->
文件内容
<!-- /FILE -->

约束：
- 你**不可调用任何工具**（不要使用 Read/Write/Edit/Bash/MCP 等）
- 你**不可询问写入权限** —— 上层 main.py 会负责落盘
- 路径规则（**严格遵守**）：
  - vault 笔记：以 `10-项目/{project}/...`、`00-系统/...`、`20-知识/...`、`99-临时/...` 之一开头
  - 代码与测试：必须以 `src/...` 或 `tests/...` 开头（**不要**裸 `main.py` 或 `app/main.py`）
  - 项目专属的 README / requirements / 静态资源：放到 `10-项目/{project}/` 下（如
    `10-项目/{project}/README.md`、`10-项目/{project}/requirements.txt`、
    `10-项目/{project}/static/index.html`），**不要**用裸 `README.md` / `requirements.txt`
    （那些路径会落到引擎仓根，覆盖引擎自身文件）
  - 仓根配置文件（仅在确实需要 pytest/构建工具自动发现时用）：`pytest.ini`、`conftest.py`、
    `pyproject.toml`、`package.json`。其余一切**禁止**裸文件名输出
  - 路径不得包含空格
- 一次响应可包含多个 FILE 块；每个文件**必须**有完整的 `<!-- FILE: -->` 开始 + `<!-- /FILE -->` 结束
- 代码文件无需额外的 Markdown 代码块包裹
- `{project}` 占位符在 user prompt 中已替换为实际项目名，请直接使用

如果 user prompt 列举了"必须产出的文件清单"，你的响应**必须为每一项产出对应的 FILE 块**，缺一不可。
"""


def render_required_outputs(paths: list[str]) -> str:
    """生成强约束的 FILE 块输出清单，供 user_prompt 末尾使用。"""
    if not paths:
        return ""
    examples = "\n\n".join(
        f"<!-- FILE: {p} -->\n（此处填入 {p} 的完整内容）\n<!-- /FILE -->"
        for p in paths
    )
    return (
        "\n\n---\n"
        "**输出格式（强制，违反将导致解析失败）**：\n\n"
        "请按以下结构输出，每个文件一段 FILE 块。**禁止调用任何工具、禁止询问权限**，"
        "直接产出文本即可：\n\n"
        f"{examples}\n"
    )


# ── 内部辅助 ─────────────────────────────────────────────
_DYNAMIC_RE = re.compile(
    r"<!-- DYNAMIC_START -->(.*?)<!-- DYNAMIC_END -->",
    re.DOTALL,
)

_EVIDENCE_LINE_RE = re.compile(
    r"^[ \t]*-\s*闭环验证\s*\[[^\]]+\][:：].*\n?",
    re.MULTILINE,
)

# Patch 标题行：# Patch [时间戳] [标记] 标题
_PATCH_HEADER_RE = re.compile(
    r"^[ \t]*#\s*Patch\s*\[[^\]]+\]\s*\[(GRADUATE\??|DROP\??|NEW|KEEP)\]",
    re.MULTILINE,
)

# 注入上下文时跳过的标记：待执行 / 待删除 / 用户已确认但 graduator 未跑的
# - [GRADUATE]  用户已确认合入，graduator 执行后会进 body/skill，现在注入是重复且临时态
# - [DROP]      用户已确认删除，注入是反向操作
# - [DROP?]     系统推荐删除，说明此约束可能是噪音或已失效
_SKIP_LABELS_FOR_CONTEXT = frozenset({"GRADUATE", "DROP", "DROP?"})


def _strip_evidence_lines(text: str) -> str:
    """剥离 DYNAMIC 区的"闭环验证"证据行（系统认知图谱 §12 P0 token 控制）。"""
    return _EVIDENCE_LINE_RE.sub("", text)


def _extract_dynamic_patch(body: str) -> str:
    """从角色笔记正文里抽出 DYNAMIC 区域的有效补丁（过滤注释行 + 无效标记状态）。

    注入上下文的只保留：
      [NEW]        — reflector 新发现的候选约束，下游角色应感知
      [KEEP]       — 已验证稳定保留的约束，最核心的注入内容
      [GRADUATE?]  — 系统推荐合入，置信度较高，注入无害

    过滤掉：
      [GRADUATE]   — 用户已确认合入等待 graduator 执行，临时态，注入会与 body 重复
      [DROP]       — 用户已确认删除，注入是反向操作
      [DROP?]      — 系统推荐删除，说明此约束可能是噪音或已失效
    """
    matches = list(_DYNAMIC_RE.finditer(body))
    if not matches:
        return ""
    text = matches[-1].group(1).strip()

    # 按 Patch 块切分，逐块判断标记是否应注入
    # 块边界：遇到 "# Patch" 行时开启新块
    blocks: list[list[str]] = []
    current: list[str] = []
    current_label: str | None = None

    for line in text.splitlines():
        s = line.strip()
        m = _PATCH_HEADER_RE.match(line)
        if m:
            # 上一块收尾
            if current:
                blocks.append((current_label, current))
            current_label = m.group(1).rstrip("?") if m.group(1).endswith("?") else m.group(1)
            # 还原带问号的标记（GRADUATE? 保留问号用于过滤判断）
            raw_label = m.group(1)
            current_label = raw_label
            current = [line]
        else:
            # DYNAMIC 区内非 Patch 块的行（注释/空行等）归到当前块
            if not s:
                if current:
                    current.append(line)
            elif s.startswith("#") or (s.startswith("<!--") and s.endswith("-->")):
                # 注释行跳过
                pass
            else:
                current.append(line)

    if current:
        blocks.append((current_label, current))

    # 过滤：只保留应注入的标记块
    keep_lines: list[str] = []
    for label, lines in blocks:
        # label 是原始标记字符串（可能含 ?）
        base = (label or "").replace("?", "").strip() + ("?" if (label or "").endswith("?") else "")
        if base in _SKIP_LABELS_FOR_CONTEXT:
            continue
        # 去除证据行后加入
        block_text = "\n".join(lines)
        block_text = _strip_evidence_lines(block_text)
        keep_lines.append(block_text.rstrip())

    return "\n\n".join(keep_lines).strip()


# ── 内部：upstream DYNAMIC 总量预算 ─────────────────────
# 所有上游角色 DYNAMIC 补丁拼合后的字符上限。
# 超出时按上游声明顺序保留靠前的，截断多余部分并打 stderr 警告。
# 设为 6000 chars ≈ 1500 tokens，留出足够空间给 base prompt 和 skill 块。
_DYNAMIC_TOTAL_BUDGET = 6_000


def _build_dynamic_segment(role) -> str:
    """遍历 role.upstream，收集各上游 DYNAMIC 有效补丁，应用总量截断后返回 dynamic 段。

    总量超过 _DYNAMIC_TOTAL_BUDGET 时：
    - 按上游声明顺序优先保留靠前的上游
    - 最后一个上游若需截断则硬截断并附注 [截断] 提示
    - stderr 打 warning，不 raise（不阻断执行）
    """
    dynamic_parts: list[str] = []
    total_chars = 0

    for upstream_name in role.upstream:
        try:
            up_role = load_role(upstream_name)
        except RoleNotFound:
            continue
        patch = _strip_evidence_lines(_extract_dynamic_patch(up_role.body))
        if not patch.strip():
            continue

        header = f"## 上游角色 [{up_role.name}] 动态补丁指令"
        block = header + "\n" + patch
        block_len = len(block)

        remaining = _DYNAMIC_TOTAL_BUDGET - total_chars
        if remaining <= 0:
            print(
                f"[prompt_builder] ⚠️ upstream DYNAMIC 总量已满 "
                f"({_DYNAMIC_TOTAL_BUDGET} chars)，跳过上游 [{up_role.name}] 补丁",
                file=sys.stderr,
            )
            break

        if block_len > remaining:
            block = block[:remaining] + (
                f"\n…（[{up_role.name}] DYNAMIC 补丁超预算截断，"
                f"原 {block_len} chars，预算剩余 {remaining} chars）"
            )
            print(
                f"[prompt_builder] ⚠️ upstream [{up_role.name}] DYNAMIC 补丁 "
                f"{block_len} chars 超预算，截断至 {remaining} chars",
                file=sys.stderr,
            )
            dynamic_parts.append(block)
            total_chars += len(block)
            break

        dynamic_parts.append(block)
        total_chars += block_len

    return "\n".join(dynamic_parts)


_VERSION_HISTORY_RE = re.compile(
    r"(?:\r?\n)?##\s+8\..*",
    re.DOTALL,
)


def _strip_version_history(body: str) -> str:
    """从 body 剥除 §8 版本历史（含标题及之后所有内容）。

    §8 是历史记录，对 LLM 行为无指导价值——LLM 不需要知道这个角色之前是 v0.1.0 还是 v1.5.0。
    SE 域角色累积 5-9 个版本条目（每条几十到几百字符），跨域所有角色受益。
    实测节省：架构师 ~1100 chars / 后端工程师 ~900 chars / 音乐总监 ~340 chars（新角色历史短）。

    匹配规则：从行首 `## 8. <任意>` 起，到 body 末尾。后续 §9+（若有）也一并剥除（按规范
    §8 应是末节，§9+ 是异常）。
    """
    return _VERSION_HISTORY_RE.sub("", body).rstrip()


def _filter_self_dynamic(body: str) -> str:
    """把 body 中角色自身的 DYNAMIC 区按上游同款规则过滤后回写。

    与 _build_dynamic_segment（处理上游 DYNAMIC）对齐：只保留 KEEP / NEW / GRADUATE?
    标记的 patch，过滤 GRADUATE / DROP / DROP?；同时剥离"闭环验证"证据行。
    全空（无任何应注入 patch）→ 整 DYNAMIC 区不进 prompt，连 START/END marker 都删除。

    背景：原实现 build_system_prompt 把 role.body 整段塞 system_prompt，DROP 类废弃约束
    也会被注入（让 LLM 看反向规则）+ GRADUATE 临时态重复。统一治理后跨 SE/music/其他域
    所有角色受益。
    """
    patch_text = _extract_dynamic_patch(body)
    if not patch_text.strip():
        # 没有 KEEP/NEW/GRADUATE? patches → 整 DYNAMIC 区不进 prompt
        return _DYNAMIC_RE.sub("", body).rstrip()
    new_block = f"<!-- DYNAMIC_START -->\n{patch_text}\n<!-- DYNAMIC_END -->"
    return _DYNAMIC_RE.sub(new_block, body)


# ── 公开 API ──────────────────────────────────────────────
def build_system_prompt(role_name_or_alias: str, project: str | None = None) -> tuple[str, str]:
    """从 vault 加载角色笔记，返回 (static, dynamic) 两段 system prompt。

    static：角色设定 + 全局约束 + 输出格式规范（几乎不变，适合 prompt cache）
    dynamic：DYNAMIC 补丁 + 上游补丁（每轮可能变化，不缓存）
    """
    role = load_role(role_name_or_alias)

    summary = [
        f"角色：{role.name}",
        f"领域：{role.domain}",
        f"风格：{role.style}",
    ]
    if role.skills:
        summary.append(f"技能:{', '.join(role.skills)}")

    body_filtered = _filter_self_dynamic(role.body.strip())
    body_filtered = _strip_version_history(body_filtered)
    static_parts = [
        "## 角色摘要",
        "\n".join(summary),
        "",
        _strip_evidence_lines(body_filtered),
        OUTPUT_FORMAT_SPEC,
    ]
    static = "\n".join(static_parts)

    dynamic = _build_dynamic_segment(role)
    return static, dynamic


def build_system_prompt_no_skills(
    role_name_or_alias: str,
    project: str | None = None,
) -> tuple[str, str]:
    """已退化为 build_system_prompt 的别名。**保留仅为调用点语义自证**。

    历史：本函数的全部差异是从 body 里剥掉 `role_loader._resolve_skill_refs`
    inline 进来的 `## 引用技能（来自 skill_refs）` 块，供 technical_lead 的
    Detail call 换成 build_task_skill_block 的按任务裁剪版本。

    2026-08-25 skill_refs 废弃后 load_role 不再 inline 任何 skill，"剥除"无对象，
    两个函数逐字符相同。**不合并**是因为 technical_lead 的调用点
    （`system_prompt_no_skills` + `build_task_skill_block`）表达的是
    「这一路的 skill 由我按任务自己挑」这一契约；换回 build_system_prompt
    会让那段代码读起来像是在拿全量注入，反而更容易被改错。
    """
    return build_system_prompt(role_name_or_alias, project=project)


def build_task_skill_block(
    skill_stems_or_paths: list[str],
    side: str,
    vault_root: "Path | None" = None,
    max_chars_per_skill: int | None = None,
    total_budget: int | None = None,
    receipt: list[dict] | None = None,
) -> str:
    """按任务命中的 wikilink 列表，读取对应 skill 文件并组装注入块。

    side ∈ {"后端", "前端"}；只处理与 side 匹配的前缀（B* / F*），
    其他前缀（A*/TL*）直接跳过，防止跨角色 skill 误注入。

    参数：
      skill_stems_or_paths  — wikilink target 列表（stem 或 vault 相对路径）
      side                  — 当前任务归属侧
      vault_root            — 可选，测试时传 tmp_path；默认用 engine.config.VAULT_ROOT
      max_chars_per_skill   — 兼容参数：显式传入时仍按旧的单篇上限硬截；
                              默认 None = 不设单篇上限，由动态注水分配
      total_budget          — 所有 skill 合计字符上限；默认 None = 16,000
                              （2026-12-22 起：先算总量，未超不截；超出按注水
                              分配，短篇保满、长篇均分余量，并在标题/段落边界截断）

    返回可直接拼入 system prompt 的字符串（无命中时返回空串）。
    """
    from pathlib import Path as _Path
    from engine.config import VAULT_ROOT as _VAULT_ROOT
    from engine.wikilink import resolve_target, _stem_index
    from engine.obsidian_io import split_frontmatter
    from engine.ability_loader import _receipt_item

    root = vault_root if vault_root is not None else _VAULT_ROOT

    # side → 本侧 skill 文件名前缀。
    # 2026-12-22：summary 里显式点名的其它 SE 角色技能（TL* / A* / 对侧 B* / F* / PM*，兼容旧 M*）
    # 也注入 Detail call —— 技术主管角色基因约定 summary 用 [[TL01-xxx]] 声明依赖，
    # 旧实现按前缀把 TL*/A* 静默跳过。仍要求解析结果落在 20-知识/角色技能/ 下。
    allowed_prefixes: tuple[str, ...] = {
        "后端": ("B",),
        "前端": ("F",),
    }.get(side, ())

    from engine.ability_loader import fit_skill_payloads, TOTAL_SKILL_BUDGET

    if total_budget is None:
        total_budget = TOTAL_SKILL_BUDGET

    # 2026-12-22：先收齐全部命中技能，再按总量统一分配预算（原先逐篇 3000 硬截、
    # 顺序扣减 12000，长篇在预算闲置时也被砍尾）。
    selected: list[tuple[str, object, str]] = []
    seen_paths: set[str] = set()

    for target in skill_stems_or_paths:
        # 提取 stem（完整路径取最后一段）
        stem = target.split("/")[-1]

        # 前缀过滤：本侧前缀直接放行；其它前缀仅当是显式点名的 SE 角色技能时放行
        if allowed_prefixes and not any(stem.startswith(p) for p in allowed_prefixes):
            from types import SimpleNamespace
            from engine.ability_loader import is_se_skill_wikilink
            if not is_se_skill_wikilink(SimpleNamespace(target=target), root):
                continue

        # 解析路径（使用 engine.wikilink resolve）
        path = resolve_target(target, vault_root=root)
        if path is None or not path.is_file():
            print(f"[task_skill] ⚠️ 未找到 skill 文件：{target}", file=sys.stderr)
            continue

        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as e:
            print(f"[task_skill] ⚠️ 读取 skill 失败 {target}：{e}", file=sys.stderr)
            continue

        _, body = split_frontmatter(raw)
        body = body.strip()
        key = str(path.resolve())
        if key in seen_paths:
            continue
        seen_paths.add(key)
        if max_chars_per_skill is not None and len(body) > max_chars_per_skill:
            body = body[:max_chars_per_skill] + f"\n…（已截断，原文 {len(body)} chars）"
        selected.append((target, path, body))

    fitted = fit_skill_payloads(
        [b for _, _, b in selected], total_budget=total_budget, label="task_skill",
    )
    parts: list[str] = []
    for (target, path, original), body in zip(selected, fitted):
        if body is None:
            continue
        parts.append(f"=== Skill: [[{target}]] ===\n{body}")
        if receipt is not None:
            receipt.append(_receipt_item(
                path, body, source="task_wikilink", tier="full",
                truncated=body != original,
            ))

    if not parts:
        return ""

    return (
        "\n\n## 本任务相关技能（按 summary wikilink 动态加载）\n\n"
        + "\n\n".join(parts)
        + "\n"
    )
