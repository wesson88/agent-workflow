"""
engine/artifact_check.py — 产物注册表 v0.3 校验模式（运行时消费端/产出端检查）

规范：vault `00-系统/规则/产物注册表规范.md` §4 演进表 v0.3。
接线点：role_invoke.invoke_role（消费端在 spawn 前、产出端在 rc==0 后）。

模式（env `AGENT_ARTIFACT_CHECK`，运行期读取）：
- off  ：跳过全部检查
- warn ：缺口打 stderr + audit.jsonl `artifact_check` 事件，不改行为
- fail ：**默认（v0.4 全量化）**——消费端 required 缺口 → invoke_role 直接
         permanent_failed（不起 subprocess）；产出端 required 缺口 →
         RoleResult 降为 failed

缺口分级（本轮收紧）：必需产物实例缺失、必需 ID 未登记、注册表无法加载，以及 fail 档校验器异常均阻断；可选产物缺失或未登记仍仅告警。非 blocking lint 仅告警，声明 lint_blocking 的 lint 问题阻断。

不检查的调用（封闭规则，非角色特例）：
- discussion 节点参与者（批判者/用户体验者）不走 invoke_role，天然不触发

契约参数化调用（v0.5 起，不再跳过）：
- `contract_overrides` 含 `input_contract` 时，消费端按 `role_loader.load_role(..., contract_overrides)`
  展开的 `resolved_input_contract.outputs` 做路径存在性检查（静态 `optional_consumes` 对应路径及
  以 `/` 结尾的可选目录缺失归 advisory，其余 required 路径缺失为 blocking）；
- `contract_overrides` 含 `output_contract` 时，产出端按 `resolved_output_contract.outputs`
  做路径存在性检查；
- 未被 `contract_overrides` 覆盖的另一侧（如技术主管仅覆盖 output_contract 时的消费端、
  工程师仅覆盖 input_contract 时的产出端）照常走静态注册表检查。

占位符绑定（集合封闭，规范 §2b.2——{proj_root} 由注册表解析、{project} 绑
调用项目，此处只处理剩余两个）：
- 消费端：`{role}` → 消费者角色中文名（作曲 读 给作曲.md）；`{n}` → glob `*`
- 产出端：`{role}` / `{n}` → glob `*`（扇出/任务卡产出至少一个实例即算命中）

lint 分发：条目 frontmatter `lint: <名>` → `_LINTS` 查函数执行；未知名称与执行异常按该条目的 `lint_blocking` 声明分流。当前内置 lint 见 `_LINTS`。
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import re
import sys
from pathlib import Path
from typing import Callable

from .config import VAULT_ROOT

_PLACEHOLDER_RE = re.compile(r"\{[^{}]+\}")

_MODE_ENV = "AGENT_ARTIFACT_CHECK"
_VALID_MODES = ("off", "warn", "fail")
_DEFAULT_MODE = "fail"  # v0.4 全量化（2026-07-19）；escape hatch：warn / off


def _lint_music_final_suno_prompt(
    content: str,
    *,
    project: str,
    path: Path,
) -> list[str]:
    """音乐终稿 final-Suno-prompt.md 产物门禁：
    1) Style 段字符数 ≤ 项目生效参数 style_hard_chars（动态读取，不写死数值）
    2) §3 Lyrics 通过 vault lyrics-audit 契约校验
    """
    from .music_policy_bridge import resolve_project_music_policy
    from .role_runner import measure_style_chars

    issues: list[str] = []
    policy = resolve_project_music_policy(project)
    style_limit = policy["values"]["style_hard_chars"]["value"]
    style_chars = measure_style_chars(content)
    if style_chars is None:
        issues.append("无法从终稿抽取 Style 代码块")
    elif style_chars > style_limit:
        issues.append(f"Style 段 {style_chars} char 超项目生效硬上限 {style_limit}")

    script = VAULT_ROOT / "00-系统" / "可执行技能" / "lyrics-audit" / "scripts" / "lyrics_audit.py"
    if not script.is_file():
        issues.append(f"Lyrics 校验脚本缺失：{script}")
        return issues

    spec = importlib.util.spec_from_file_location("music_lyrics_contract", script)
    if spec is None or spec.loader is None:
        issues.append("无法加载 Lyrics 校验脚本")
        return issues
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    res = module.validate_prompt_lyrics(str(path))
    if not (isinstance(res, dict) and res.get("valid") is True):
        raw_issues = res.get("issues", []) if isinstance(res, dict) else [res]
        issues.append(f"Lyrics 格式校验未通过：{raw_issues}")
    return issues


_VALID_PROJECT_TYPES = frozenset({"backend-only", "frontend-only", "full-stack"})
_SE_API_ENDPOINT_RE = re.compile(
    r"\b(?:GET|POST|PUT|DELETE|PATCH)\b|/[A-Za-z0-9_./{}-]+|端点|接口|endpoint",
    re.IGNORECASE,
)
_SE_NO_API_RE = re.compile(r"无\s*API|无\s*HTTP|纯\s*CLI|仅\s*CLI|无对外接口", re.IGNORECASE)


def _lint_se_tech_lead_brief(
    content: str,
    *,
    project: str | None = None,
    path: Path | None = None,
) -> list[str]:
    """架构师产物 `给技术主管.md` 结构校验：frontmatter 必含合法 project_type，正文非空。"""
    from .obsidian_io import split_frontmatter

    issues: list[str] = []
    fm, body = split_frontmatter(content)
    if not isinstance(fm, dict) or not fm:
        issues.append("缺少 YAML frontmatter（必须包含 project_type）")
    else:
        pt = str(fm.get("project_type", "")).strip()
        if pt not in _VALID_PROJECT_TYPES:
            issues.append(
                f"frontmatter.project_type={pt!r} 非法，必须为 {sorted(_VALID_PROJECT_TYPES)} 之一"
            )
    if not (body or "").strip():
        issues.append("正文为空，缺少任务清单")
    return issues


def _lint_se_backend_index(
    content: str,
    *,
    project: str | None = None,
    path: Path | None = None,
) -> list[str]:
    """技术主管产物 `给后端-索引.md` 结构校验：含任务清单表或显式跳过说明。"""
    text = (content or "").strip()
    if not text:
        return ["给后端-索引.md 内容为空"]
    if any(marker in text for marker in ("无后端业务", "跳过", "skip_reason", "总工时：0 h")):
        return []
    issues: list[str] = []
    if "## 任务清单" not in text:
        issues.append("缺少 `## 任务清单` 章节")
    if not re.search(r"^\|\s*id\s*\|", text, re.MULTILINE | re.IGNORECASE):
        issues.append("缺少标准任务表格表头（`| id | ... |`）")
    return issues


def _lint_se_api_contract(
    content: str,
    *,
    project: str | None = None,
    path: Path | None = None,
) -> list[str]:
    """后端工程师产物 `API契约.md` 结构校验：含标题及接口定义（或显式无 API 说明）。"""
    text = (content or "").strip()
    if not text:
        return ["API契约.md 内容为空"]
    issues: list[str] = []
    if not re.search(r"^#\s+\S", text, re.MULTILINE):
        issues.append("缺少 Markdown 标题")
    if not _SE_API_ENDPOINT_RE.search(text) and not _SE_NO_API_RE.search(text):
        issues.append("未发现 HTTP 方法/端点定义，也未显式说明无 API")
    return issues


# lint 名 → (content -> 问题列表) 或 (content, *, project, path -> 问题列表)。
# 条目 frontmatter `lint:` 引用这里的键；`lint_blocking: true` 时问题进 blocking。
_LINTS: dict[str, Callable[..., list[str]]] = {
    "music_final_suno_prompt": _lint_music_final_suno_prompt,
    "se_tech_lead_brief": _lint_se_tech_lead_brief,
    "se_backend_index": _lint_se_backend_index,
    "se_api_contract": _lint_se_api_contract,
}


def check_mode() -> str:
    """运行期读 env（不做模块级缓存——B1 原则）；非法值降级默认模式。"""
    mode = os.environ.get(_MODE_ENV, _DEFAULT_MODE).strip().lower()
    return mode if mode in _VALID_MODES else _DEFAULT_MODE


def _instance_exists(rendered: str) -> bool:
    """渲染路径 → vault 内存在性。含 glob 通配符时至少一个实例即命中。"""
    rel = rendered.replace("\\", "/")
    if "*" in rel:
        try:
            return any(VAULT_ROOT.glob(rel))
        except (ValueError, OSError):
            return False
    return (VAULT_ROOT / Path(rel)).exists()


def _gaps(
    role_name: str,
    artifact_ids: tuple[str, ...],
    project: str,
    *,
    phase: str,
    optional: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """对一组 artifact_id 做存在性 + lint 检查。

    Required missing instances, unknown IDs, and unusable registries are blocking.
    Optional gaps and nonblocking lint failures remain advisory.
    """
    from .artifact_registry import ArtifactRegistryError, load_registry, load_config

    if not artifact_ids:
        return [], []
    try:
        registry = load_registry()
        proj_roots = load_config() if registry else {}
    except ArtifactRegistryError as e:
        issue = f"{role_name}: 注册表加载失败，{phase} 检查无法执行（{e}）"
        if any(aid not in optional for aid in artifact_ids):
            return [issue], []
        return [], [issue]
    if not registry:
        issue = f"{role_name}: 注册表为空/缺失，{phase} 检查无法执行"
        if any(aid not in optional for aid in artifact_ids):
            return [issue], []
        return [], [issue]

    blocking: list[str] = []
    advisory: list[str] = []
    for aid in artifact_ids:
        spec = registry.get(aid)
        if spec is None:
            issue = f"{role_name}.{phase}: [[{aid}]] 未注册"
            (advisory if aid in optional else blocking).append(issue)
            continue
        rendered = spec.resolve(proj_roots, project)
        if phase == "consume":
            rendered = rendered.replace("{role}", role_name)
            rendered = rendered.replace("{n}", "*")
        else:
            rendered = rendered.replace("{role}", "*").replace("{n}", "*")
        if not _instance_exists(rendered):
            msg = f"{role_name}.{phase}: [[{aid}]] 实例缺失（期望 {rendered}）"
            if aid in optional:
                advisory.append(msg + "（optional，不拦）")
            else:
                blocking.append(msg)
            continue
        if phase == "produce" and spec.lint:
            lint_msgs = _run_lint(role_name, aid, spec.lint, rendered, project=project)
            if spec.lint_blocking:
                blocking.extend(lint_msgs)
            else:
                advisory.extend(lint_msgs)
    return blocking, advisory


def _run_lint(
    role_name: str,
    aid: str,
    lint_name: str,
    rendered: str,
    *,
    project: str = "",
) -> list[str]:
    fn = _LINTS.get(lint_name)
    if fn is None:
        return [f"{role_name}.produce: [[{aid}]] lint '{lint_name}' 未在 _LINTS 注册"]
    if "*" in rendered:
        return []  # 通配产出不做内容 lint（逐实例 lint 留给产出端 v0.4 评估）
    try:
        target = VAULT_ROOT / rendered
        content = target.read_text(encoding="utf-8")
        sig = inspect.signature(fn)
        if "project" in sig.parameters or "path" in sig.parameters:
            msgs = fn(content, project=project, path=target)
        else:
            msgs = fn(content)
        return [f"{role_name}.produce: [[{aid}]] lint({lint_name}): {m}" for m in msgs]
    except Exception as e:
        return [f"{role_name}.produce: [[{aid}]] lint '{lint_name}' 执行异常：{e}"]


def _render_contract_path(
    template: str,
    *,
    project: str,
    role_name: str,
    phase: str,
    module_id: str | None = None,
) -> str:
    """将契约展开后的路径模板渲染为可检查的 vault 相对路径/glob。"""
    rendered = template.replace("\\", "/").replace("{project}", project)
    if phase == "consume":
        rendered = rendered.replace("{role}", role_name)
    else:
        rendered = rendered.replace("{role}", "*")
    if module_id:
        if "T{n}" in rendered and module_id.startswith("T"):
            rendered = rendered.replace("T{n}", module_id)
        rendered = rendered.replace("{n}", module_id)
    else:
        rendered = rendered.replace("{n}", "*")
    return _PLACEHOLDER_RE.sub("*", rendered)


def _optional_contract_paths(
    optional_ids: frozenset[str],
    project: str,
    role_name: str,
    phase: str,
) -> set[str]:
    """将静态 optional_consumes/produces 解析为相对路径集合，避免契约检查误杀可选输入。"""
    if not optional_ids:
        return set()
    from .artifact_registry import ArtifactRegistryError, load_config, load_registry

    try:
        registry = load_registry()
        proj_roots = load_config() if registry else {}
    except ArtifactRegistryError:
        return set()
    out: set[str] = set()
    for aid in optional_ids:
        spec = registry.get(aid)
        if spec is None:
            continue
        rendered = spec.resolve(proj_roots, project).replace("\\", "/")
        if phase == "consume":
            rendered = rendered.replace("{role}", role_name).replace("{n}", "*")
        else:
            rendered = rendered.replace("{role}", "*").replace("{n}", "*")
        out.add(rendered)
    return out


def _contract_gaps(
    role_name: str,
    templates: tuple[str, ...],
    project: str,
    *,
    phase: str,
    module_id: str | None = None,
    optional_ids: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """对契约展开后的路径列表做存在性检查（返回 blocking, advisory）。"""
    if not templates:
        return [], []
    optional_paths = _optional_contract_paths(optional_ids, project, role_name, phase)
    blocking: list[str] = []
    advisory: list[str] = []
    for tpl in templates:
        rendered = _render_contract_path(
            tpl, project=project, role_name=role_name, phase=phase, module_id=module_id
        )
        if _instance_exists(rendered):
            continue
        msg = f"{role_name}.{phase}(contract): 契约产物缺失（期望 {rendered}）"
        if rendered.endswith("/") or rendered in optional_paths:
            advisory.append(msg + "（optional，不拦）")
        else:
            blocking.append(msg)
    return blocking, advisory


def run_check(
    phase: str,
    role_name: str,
    project: str,
    *,
    contract_overrides: dict | None = None,
    module_id: str | None = None,
) -> tuple[str, list[str]]:
    """invoke_role 接线入口。返回 (mode, blocking 缺口)；off 或角色无声明 → 空。

    advisory 缺口在这里打 stderr + 遥测后即消化，不返回给调用方
    （fail 模式也不拦）；调用方只按 mode + blocking 决定拦不拦。
    RoleNotFound 留给角色调用主链报错；其他校验异常在 fail 档转为阻断缺口，在 warn 档告警后继续。
    """
    mode = check_mode()
    if mode == "off":
        return mode, []
    try:
        from .role_loader import ContractSchemaError, RoleNotFound, load_role
        overrides = contract_overrides or {}
        use_contract = (
            (phase == "consume" and bool(overrides.get("input_contract")))
            or (phase == "produce" and bool(overrides.get("output_contract")))
        )
        role = (
            load_role(role_name, contract_overrides=overrides)
            if use_contract else load_role(role_name)
        )
        if use_contract:
            resolved = (
                role.resolved_input_contract if phase == "consume"
                else role.resolved_output_contract
            )
            opt = role.optional_consumes if phase == "consume" else role.optional_produces
            blocking, advisory = _contract_gaps(
                role.name,
                resolved.outputs if resolved else (),
                project,
                phase=phase,
                module_id=module_id,
                optional_ids=opt,
            )
        else:
            if phase == "consume":
                ids, optional = role.consumes, role.optional_consumes
            else:
                ids, optional = role.produces, role.optional_produces
            blocking, advisory = _gaps(
                role.name, ids, project, phase=phase, optional=optional
            )
    except ContractSchemaError as e:
        blocking = [f"{role_name}.{phase}(contract): 契约声明或参数非法（{e}）"]
        advisory = []
    except RoleNotFound:
        return mode, []
    except Exception as e:
        issue = f"{role_name}.{phase}: artifact checker exception: {e}"
        blocking = [issue] if mode == "fail" else []
        advisory = [] if mode == "fail" else [issue]
    if blocking or advisory:
        for msg in blocking:
            print(f"⚠️ [产物校验:{phase}:{mode}] {msg}", file=sys.stderr)
        for msg in advisory:
            print(f"ℹ️ [产物校验:{phase}:advisory] {msg}", file=sys.stderr)
        try:
            from .audit import append_audit, utc_now
            append_audit({
                "timestamp": utc_now(),
                "type": "artifact_check",
                "phase": phase,
                "role": role_name,
                "project": project,
                "mode": mode,
                "blocking": blocking,
                "advisory": advisory,
            })
        except Exception:
            pass
    return mode, blocking
