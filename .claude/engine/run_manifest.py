"""
engine/run_manifest.py — 单次运行绑定清单与开跑两级预检（零 LLM 成本）

职责：
1. 生成与单次 run_chain 运行绑定的静态快照清单（RunManifest）：
   - vault / engine 各自精确 HEAD SHA 与工作区 dirty 计数
   - artifact_check_mode（fail / warn / off）
   - 本地接线预检结果（复用 wiring_audit.build_wiring_report + strict_violations，
     允许 AGENT_ARTIFACT_CHECK=warn/off 运行时逃生口，其余 strict 违规拒跑）
   - 默认远端审计核验结果（vault dirty 必拒跑，干净时调
     scripts/verify_agent_audit.py 按精确 SHA 核验）；显式 --local-unverified
     试跑例外仍保留本地接线预检，并禁止本轮引擎 Git 同步。
   - 按 graph.build.slice_steps 切片后的待执行步骤：复用 wiring_audit 派生的 active_gates、
     角色 rule_refs、产物注册表 lint_blocking（静态快照），以及仅基于当前 --task 的技能召回预览
2. 将清单写入 audit.jsonl 并立即 flush（拒跑前亦须落盘，避免滞留内存缓冲）。
"""

from __future__ import annotations

import uuid
import importlib.util
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import artifact_check, artifact_registry, audit, config, role_loader, skill_trigger, wiring_audit
from .graph.build import slice_steps
from .workflow import WorkflowTemplate

_GITHUB_REPO_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", re.IGNORECASE)


def _git_repo_state(repo_dir: Path) -> dict[str, Any]:
    """读取仓库 HEAD SHA、工作区 dirty 状态及 origin GitHub owner/repo（不可用时安全降级）。"""
    state: dict[str, Any] = {
        "sha": None,
        "dirty": None,
        "dirty_count": 0,
        "origin_repo": None,
    }
    if not repo_dir.is_dir():
        return state
    try:
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if head.returncode == 0:
            state["sha"] = head.stdout.strip().lower() or None

        st = subprocess.run(
            ["git", "-C", str(repo_dir), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if st.returncode == 0:
            lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
            state["dirty_count"] = len(lines)
            state["dirty"] = len(lines) > 0

        rem = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if rem.returncode == 0:
            m = _GITHUB_REPO_RE.search(rem.stdout.strip())
            if m:
                state["origin_repo"] = m.group(1)
    except OSError:
        pass
    return state


def _load_remote_verifier() -> Callable[..., tuple[bool, str]]:
    """动态加载仓根 scripts/verify_agent_audit.py 中的 verify_agent_audit。"""
    script = config.PROJECT_ROOT / "scripts" / "verify_agent_audit.py"
    if not script.is_file():
        raise FileNotFoundError(f"远端审计核验脚本缺失：{script}")
    spec = importlib.util.spec_from_file_location("agent_workflow_verify_agent_audit", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载远端审计核验脚本：{script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.verify_agent_audit


def _role_skill_dir(role: role_loader.Role, vault_root: Path) -> Path | None:
    genes_root = vault_root / "00-系统" / "角色基因"
    try:
        seg = role.note_path.resolve().parent.relative_to(genes_root.resolve())
    except ValueError:
        return None
    sdir = vault_root / "20-知识" / "角色技能" / seg / role.name
    return sdir if sdir.is_dir() else None


def _blocking_lints_for_role(
    role: role_loader.Role,
    registry: dict[str, artifact_registry.ArtifactSpec],
) -> list[str]:
    out: list[str] = []
    for aid in role.produces:
        spec = registry.get(aid)
        if spec and spec.lint and spec.lint_blocking:
            out.append(f"{aid}:{spec.lint}")
    return out


def _always_skills_for_role(role: role_loader.Role, vault_root: Path) -> list[str]:
    """列出该角色技能目录下 trigger.always: true 的技能 stem。"""
    sdir = _role_skill_dir(role, vault_root)
    if sdir is None:
        return []
    hits = skill_trigger.discover_role_skills_scored(
        sdir, "", upstream_text="", recall_mode="explicit_only", step_skills=(),
    )
    return [m.path.stem for m in hits if m.always]


def _preview_task_skills(role: role_loader.Role, task: str, vault_root: Path) -> list[dict[str, str]]:
    """仅基于当前 --task 的开跑前技能召回预览（始终按 auto 计算建议，不代表 explicit_only 下会自动注入）。"""
    sdir = _role_skill_dir(role, vault_root)
    if sdir is None:
        return []
    hits = skill_trigger.discover_role_skills_scored(
        sdir, task, upstream_text="", recall_mode="auto", step_skills=(),
    )
    return [{"skill": m.path.stem, "reason": m.reason} for m in hits]


def build_run_manifest(
    template: WorkflowTemplate,
    *,
    project: str,
    task: str,
    start_from: str | None = None,
    end_at: str | None = None,
    skip_wiring_audit: bool = False,
    require_remote_audit: bool = False,
    local_unverified: bool = False,
    vault_repo: str | None = None,
    dry_run: bool = False,
    vault_root: Path | None = None,
    engine_root: Path | None = None,
    remote_verifier: Callable[..., tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """构建单次运行绑定清单，并执行本地/远端两级预检（不调 LLM、不写业务产物）。"""
    vroot = Path(vault_root) if vault_root is not None else config.VAULT_ROOT
    eroot = Path(engine_root) if engine_root is not None else config.PROJECT_ROOT

    vault_git = _git_repo_state(vroot)
    engine_git = _git_repo_state(eroot)
    check_mode = artifact_check.check_mode()

    # 1. 接线快照（既服务本地严格预检，也提供每步静态 active_gates）
    wiring_report = wiring_audit.build_wiring_report(vroot)
    wf_wiring = next(
        (w for w in wiring_report.get("workflows", []) if w["name"] == template.name),
        None,
    )
    wf_steps_by_idx = {
        st["index"]: st for st in (wf_wiring.get("steps", []) if wf_wiring else [])
    }

    # 2. 本地接线预检（--skip-wiring-audit 仅跳过本项，不影响远端要求）
    if skip_wiring_audit:
        local_audit: dict[str, Any] = {
            "skipped": True,
            "passed": None,
            "violations": [],
        }
    else:
        # AGENT_ARTIFACT_CHECK=warn/off 属于显式运行时策略，记入清单但不作为本地拒跑条件
        violations = wiring_audit.strict_violations(
            wiring_report, allow_non_fail_artifact_check=True,
        )
        local_audit = {
            "skipped": False,
            "passed": len(violations) == 0,
            "violations": violations,
        }

    # 3. 远端可信审计核验（run_chain 默认要求，仅 --local-unverified 显式跳过；与 --skip-wiring-audit 独立）
    resolved_repo = vault_repo or vault_git.get("origin_repo")
    if not require_remote_audit:
        remote_audit: dict[str, Any] = {
            "required": False,
            "passed": None,
            "repo": resolved_repo,
            "sha": vault_git.get("sha"),
            "reason": "显式本地未验证试跑" if local_unverified else None,
        }
    else:
        if vault_git.get("dirty") is True:
            remote_audit = {
                "required": True,
                "passed": False,
                "repo": resolved_repo,
                "sha": vault_git.get("sha"),
                "reason": f"vault 工作区存在 {vault_git['dirty_count']} 项未提交改动，远端 SHA 审计无法覆盖脏工作区",
            }
        elif not vault_git.get("sha"):
            remote_audit = {
                "required": True,
                "passed": False,
                "repo": resolved_repo,
                "sha": None,
                "reason": "无法读取 vault HEAD SHA",
            }
        elif not resolved_repo:
            remote_audit = {
                "required": True,
                "passed": False,
                "repo": None,
                "sha": vault_git.get("sha"),
                "reason": "缺少 vault GitHub 仓库名（请传 --vault-repo owner/repo 或配置 origin 远端）",
            }
        else:
            try:
                verifier = remote_verifier or _load_remote_verifier()
                ok, reason = verifier(resolved_repo, sha=vault_git["sha"])
            except Exception as exc:
                ok, reason = False, f"远端审计核验异常：{exc}"
            remote_audit = {
                "required": True,
                "passed": bool(ok),
                "repo": resolved_repo,
                "sha": vault_git.get("sha"),
                "reason": reason,
            }

    # 4. 切片步骤的静态快照 + 仅基于 --task 的开跑前技能召回预览
    sliced = slice_steps(template.steps, start_from, end_at)
    # 定位切片在原 template.steps 中的起止索引（与 slice_steps 完全一致）
    start_idx = 0
    for i in range(len(template.steps) - len(sliced) + 1):
        if list(template.steps[i: i + len(sliced)]) == sliced:
            start_idx = i
            break

    roles_by_alias: dict[str, role_loader.Role] = {}
    for r in role_loader.list_roles():
        for alias in r.all_names:
            roles_by_alias[alias] = r

    try:
        registry = artifact_registry.load_registry()
    except Exception:
        registry = {}

    steps_snapshot: list[dict[str, Any]] = []
    for offset, step in enumerate(sliced):
        orig_index = start_idx + offset + 1
        wired = wf_steps_by_idx.get(orig_index, {})
        item: dict[str, Any] = {
            "index": orig_index,
            "type": step.type,
            "active_gates_static": list(wired.get("active_gates", [])),
        }
        if step.type == "linear" and step.role:
            role_obj = roles_by_alias.get(step.role)
            item["role"] = role_obj.name if role_obj else step.role
            item["model"] = role_obj.model if role_obj else None
            item["reasoning_effort"] = role_obj.reasoning_effort if role_obj else None
            item["rule_refs_static"] = list(role_obj.rule_refs) if role_obj else []
            item["blocking_produce_lints_static"] = (
                _blocking_lints_for_role(role_obj, registry) if role_obj else []
            )
            item["always_skills_static"] = (
                _always_skills_for_role(role_obj, vroot) if role_obj else []
            )
            item["step_skills_static"] = list(step.skills)
            item["task_only_skill_preview"] = (
                _preview_task_skills(role_obj, task, vroot) if role_obj else []
            )
        else:
            item["name"] = step.name or step.gate or step.type
            if step.roles:
                item["roles"] = list(step.roles)
            if step.engineer_skills:
                item["engineer_skills_static"] = {
                    k: list(v) for k, v in step.engineer_skills.items()
                }
        steps_snapshot.append(item)

    block_reasons: list[str] = []
    if local_audit["passed"] is False:
        block_reasons.append(
            "本地接线预检未通过：" + "；".join(local_audit["violations"])
        )
    if remote_audit["required"] and remote_audit["passed"] is not True:
        block_reasons.append(f"远端审计核验未通过：{remote_audit['reason']}")

    return {
        "run_id": uuid.uuid4().hex,
        "timestamp": audit.utc_now(),
        "type": "run_manifest",
        "dry_run": dry_run,
        "workflow": template.name,
        "domain": template.domain,
        "project": project,
        "task": task,
        "start_from": start_from,
        "end_at": end_at,
        "vault_sha": vault_git.get("sha"),
        "vault_dirty": vault_git.get("dirty"),
        "vault_dirty_count": vault_git.get("dirty_count", 0),
        "engine_sha": engine_git.get("sha"),
        "engine_dirty": engine_git.get("dirty"),
        "engine_dirty_count": engine_git.get("dirty_count", 0),
        "artifact_check_mode": check_mode,
        "skill_recall_mode": template.skill_recall,
        "local_wiring_audit": local_audit,
        "remote_audit": remote_audit,
        "local_unverified": local_unverified,
        "allowed_to_run": len(block_reasons) == 0,
        "block_reasons": block_reasons,
        "steps_static_snapshot": steps_snapshot,
    }


def record_manifest(manifest: dict[str, Any]) -> None:
    """写入 audit.jsonl 并立即刷盘（拒跑前亦确保落盘）。"""
    audit.append_audit(manifest)
    audit.flush()


def render_manifest_text(manifest: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("=" * 68)
    tag = "Run Manifest（开跑前静态快照 · DRY-RUN）" if manifest["dry_run"] else "Run Manifest（本轮运行静态快照）"
    lines.append(tag)
    lines.append("=" * 68)
    v_dirty = f"dirty({manifest['vault_dirty_count']})" if manifest["vault_dirty"] else "clean"
    e_dirty = f"dirty({manifest['engine_dirty_count']})" if manifest["engine_dirty"] else "clean"
    lines.append(f"工作流 / 项目     : {manifest['workflow']} / {manifest['project']}")
    lines.append(f"Vault SHA         : {manifest['vault_sha'] or '(unknown)'} [{v_dirty}]")
    lines.append(f"Engine SHA        : {manifest['engine_sha'] or '(unknown)'} [{e_dirty}]")
    lines.append(f"artifact_check    : {manifest['artifact_check_mode']}")
    sr = manifest.get("skill_recall_mode", "auto")
    sr_note = "（关键词仅作预览建议，仅 always:true、step.skills 与显式 [[...]] 进载荷）" if sr == "explicit_only" else "（允许关键词/文件模式自动召回）"
    lines.append(f"skill_recall      : {sr} {sr_note}")

    la = manifest["local_wiring_audit"]
    if la["skipped"]:
        la_desc = "⚠️ SKIPPED（--skip-wiring-audit）"
    elif la["passed"]:
        la_desc = "✅ PASS"
    else:
        la_desc = "❌ FAIL → " + "；".join(la["violations"])
    lines.append(f"本地接线预检      : {la_desc}")

    ra = manifest["remote_audit"]
    if not ra["required"]:
        ra_desc = "未核验（显式本地未验证试跑）" if manifest.get("local_unverified") else "未要求（调用方未启用）"
    elif ra["passed"]:
        ra_desc = f"✅ PASS ({ra['repo']}@{str(ra['sha'] or '')[:12]})"
    else:
        ra_desc = f"❌ FAIL → {ra['reason']}"
    lines.append(f"远端审计核验      : {ra_desc}")

    lines.append("\n[待执行步骤静态快照]")
    lines.append("（注：门禁/rule_refs/blocking lint 为静态快照；技能列表仅基于当前 --task 的开跑前预览，实跑还将叠加上游产物、显式 wikilink 与预算截断）")
    for st in manifest["steps_static_snapshot"]:
        label = st.get("role") or st.get("name") or st["type"]
        gates = ", ".join(st["active_gates_static"]) if st["active_gates_static"] else "无自动门禁"
        model_info = ""
        if st.get("model"):
            effort = f", reasoning_effort={st['reasoning_effort']}" if st.get("reasoning_effort") else ""
            model_info = f" (model={st['model']}{effort})"
        lines.append(f"  #{st['index']} [{st['type']}] {label}{model_info} → 门禁: {gates}")
        if st.get("blocking_produce_lints_static"):
            lines.append(f"      blocking lint : {', '.join(st['blocking_produce_lints_static'])}")
        if "rule_refs_static" in st:
            rules = ", ".join(st["rule_refs_static"]) if st["rule_refs_static"] else "无"
            lines.append(f"      rule_refs     : {rules}")
        if st.get("always_skills_static"):
            lines.append(f"      always 技能   : {', '.join(st['always_skills_static'])}")
        if st.get("step_skills_static"):
            lines.append(f"      step 技能     : {', '.join(st['step_skills_static'])}")
        if st.get("engineer_skills_static"):
            parts = [
                f"{k}=[{', '.join(v)}]"
                for k, v in st["engineer_skills_static"].items() if v
            ]
            if parts:
                lines.append(f"      engineer 技能 : {'; '.join(parts)}")
        if "task_only_skill_preview" in st:
            sks = st["task_only_skill_preview"]
            sk_txt = ", ".join(f"{x['skill']}({x['reason']})" for x in sks) if sks else "无"
            lines.append(f"      --task 技能预览: {sk_txt}")

    if not manifest["allowed_to_run"]:
        lines.append("\n❌ 预检未通过，拒绝开跑：")
        for r in manifest["block_reasons"]:
            lines.append(f"  - {r}")
    else:
        lines.append("\n✅ 预检通过。")
    return "\n".join(lines)
