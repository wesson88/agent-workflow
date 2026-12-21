"""
engine/wiring_audit.py — 零 LLM 成本的引擎真实接线审计（派生真相快照）

目的：把「引擎实际会执行的机制」和「只是写在 vault 库里的规范」彻底分开，
直接复用引擎真实加载器（workflow / role_loader / artifact_registry / artifact_check），
输出当前系统的接线全景：
  1. workflows ：每个工作流模板里真正会被引擎执行的门禁，及被 contract_overrides 跳过的检查
  2. rules     ：每条规则的 applies_to 声明 vs 实际被哪些角色的 rule_refs 挂载（标出缺口与孤岛）
  3. skills    ：角色技能的自动召回面（always / keyword_or_pattern / manual_only）及禁用策略冲突
  4. artifacts ：产物注册表覆盖概况、声明了 lint 但引擎 _LINTS 未注册的条目

运行方式（在 agent-workflow 根目录）：
  python .claude/engine/wiring_audit.py
  python .claude/engine/wiring_audit.py --format json
  python .claude/engine/wiring_audit.py --write-snapshot
  python .claude/engine/wiring_audit.py --strict
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 允许直接 `python .claude/engine/wiring_audit.py` 运行
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from engine import artifact_check, artifact_registry, config, llm, role_loader, skill_trigger, wikilink, workflow
    from engine.obsidian_io import atomic_write_text, split_frontmatter
else:
    from . import artifact_check, artifact_registry, config, llm, role_loader, skill_trigger, wikilink, workflow
    from .obsidian_io import atomic_write_text, split_frontmatter


_SKILL_SUBDIR = ("20-知识", "角色技能")
_SNAPSHOT_REL = Path("00-系统") / ".runtime-state" / "wiring-snapshot.json"
_PROMPT_CONTRACTS_PATH = Path(__file__).resolve().parent / "prompt_contracts.yaml"
_DOC_GATE_RE = re.compile(r"硬闸门|判本步失败|必须跑|必跑|硬拦截")
_GATE_TAG_MANUAL = "[人工/会话门禁]"
_GATE_TAG_BUILTIN = "[角色内置门禁]"
_GATE_TAGS_REGISTERED = ("[YAML门禁]", "[产物注册表门禁]")


def _strip_wikilink_stem(ref: str) -> str:
    """从 `"[[独立库边界判定规则#3. 五条判定尺子|别名]]"` 提取纯 stem。"""
    inner = ref.strip().strip("\"'").strip()
    if inner.startswith("[[") and inner.endswith("]]"):
        inner = inner[2:-2]
    inner = inner.split("|", 1)[0].split("#", 1)[0].strip()
    if "/" in inner:
        inner = inner.rsplit("/", 1)[-1]
    return inner


def _normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if item is None:
                continue
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    s = str(value).strip()
    return [s] if s else []


def _audit_workflows(roles_by_alias: dict[str, role_loader.Role], loaded_workflows: list[workflow.WorkflowTemplate]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for wf in loaded_workflows:
        steps_out: list[dict[str, Any]] = []
        skipped_artifact_steps: list[str] = []
        for idx, step in enumerate(wf.steps, 1):
            entry: dict[str, Any] = {"index": idx, "type": step.type}
            gates: list[str] = []

            if step.type == "linear":
                role_key = step.role or ""
                role_obj = roles_by_alias.get(role_key)
                entry["role"] = role_obj.name if role_obj else role_key
                entry["executor"] = role_obj.executor if role_obj else "unknown"

                if step.contract_overrides:
                    has_in = bool(step.contract_overrides.get("input_contract"))
                    has_out = bool(step.contract_overrides.get("output_contract"))
                    c_desc = "contract" if has_in else (
                        str(len(role_obj.consumes) - len(role_obj.optional_consumes)) if role_obj else "0"
                    )
                    p_desc = "contract" if has_out else (
                        str(len(role_obj.produces) - len(role_obj.optional_produces)) if role_obj else "0"
                    )
                    entry["artifact_check"] = f"contract_active(c={c_desc},p={p_desc})"
                    gates.append(f"artifact_check(c={c_desc},p={p_desc})")
                elif role_obj and (role_obj.consumes or role_obj.produces):
                    req_c = len(role_obj.consumes) - len(role_obj.optional_consumes)
                    req_p = len(role_obj.produces) - len(role_obj.optional_produces)
                    entry["artifact_check"] = f"active(consume_req={req_c},produce_req={req_p})"
                    gates.append(f"artifact_check(c={req_c},p={req_p})")
                else:
                    entry["artifact_check"] = "none_declared"

                if step.skip_if:
                    gates.append("skip_if")
                if step.pre_flight:
                    gates.append("pre_flight")
                if step.review:
                    on_unmet = str(step.review.get("on_unmet", "halt")).strip().lower()
                    threshold = step.review.get("threshold", 80)
                    max_rounds = step.review.get("max_rounds", 2)
                    gates.append(
                        f"review(by={step.review.get('by', '批判者')},"
                        f"threshold={threshold},max_rounds={max_rounds},on_unmet={on_unmet})"
                    )
                if step.post_compress:
                    gates.append("post_compress")

            elif step.type == "human_gate":
                entry["name"] = step.name or step.gate or "human_gate"
                gates.append(f"human_gate({step.gate or 'approve'})")

            elif step.type == "module_development_loop":
                entry["name"] = step.name or "module_development_loop"
                gates.append("human_gate(select_module+confirm_module_done)")
                if step.engineer_contract_overrides:
                    has_in = bool(step.engineer_contract_overrides.get("input_contract"))
                    has_out = bool(step.engineer_contract_overrides.get("output_contract"))
                    c_desc = "contract" if has_in else "static"
                    p_desc = "contract" if has_out else "static"
                    entry["artifact_check"] = f"contract_active(c={c_desc},p={p_desc})"
                    gates.append(f"artifact_check(c={c_desc},p={p_desc})")

            elif step.type == "generation_loop":
                entry["name"] = step.name or "generation_loop"
                gates.append("generation_loop_review")

            elif step.type == "generation":
                entry["name"] = step.name or "generation"
                gates.append("generation_adapter")

            elif step.type == "discussion":
                entry["name"] = step.name or "discussion"
                entry["roles"] = list(step.roles)
                gates.append(f"discussion(max_rounds={step.max_rounds})")

            elif step.type == "brainstorm-loop":
                entry["name"] = step.name or "brainstorm-loop"
                entry["roles"] = list(step.roles)
                gates.append(
                    f"brainstorm-loop(max_rounds={step.max_rounds},"
                    f"readiness>={step.readiness_threshold})"
                )

            mode = artifact_check.check_mode()
            if mode != "fail" and entry.get("artifact_check") not in (None, "none_declared"):
                state = "disabled" if mode == "off" else "advisory"
                entry["artifact_check"] = f"{state}({entry['artifact_check']})"
                gates = [gate for gate in gates if not gate.startswith("artifact_check(")]
                if mode == "warn":
                    gates.append("artifact_check(advisory)")
            entry["active_gates"] = gates
            steps_out.append(entry)

        results.append({
            "name": wf.name,
            "domain": wf.domain,
            "halt_on_failure": wf.halt_on_failure,
            "step_count": len(wf.steps),
            "skipped_artifact_check_steps": skipped_artifact_steps,
            "steps": steps_out,
        })
    return results


def _audit_rules(
    roles: list[role_loader.Role],
    roles_by_alias: dict[str, role_loader.Role],
    vault_root: Path,
) -> dict[str, Any]:
    # role_loader 消费的 rule_refs 与 inputs 反向索引：rule_stem -> [role_name, ...]
    wired_by_stem: dict[str, list[str]] = {}
    wired_via_inputs_by_stem: dict[str, list[str]] = {}
    for role in roles:
        seen_for_role: set[str] = set()
        for ref in role.rule_refs:
            stem = _strip_wikilink_stem(ref)
            if stem and stem not in seen_for_role:
                seen_for_role.add(stem)
                wired_by_stem.setdefault(stem, []).append(role.name)
        seen_inputs: set[str] = set()
        for inp in role.inputs:
            norm = inp.replace("\\", "/").strip()
            if norm.startswith("00-系统/规则/") and norm.endswith(".md"):
                stem = Path(norm).stem
                if stem not in seen_inputs:
                    seen_inputs.add(stem)
                    wired_via_inputs_by_stem.setdefault(stem, []).append(role.name)

    rdir = vault_root / "00-系统" / "规则"
    items: list[dict[str, Any]] = []
    if rdir.is_dir():
        for note in sorted(rdir.rglob("*.md")):
            if note.name.startswith(".") or note.name.startswith("_"):
                continue
            try:
                fm, _ = split_frontmatter(note.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rel = note.relative_to(vault_root).as_posix()
            stem = note.stem
            wired_roles = sorted(wired_by_stem.get(stem, []))
            wired_via_inputs = sorted(wired_via_inputs_by_stem.get(stem, []))
            effective_wired = sorted(set(wired_roles) | set(wired_via_inputs))
            declared = _normalize_list(fm.get("applies_to") if isinstance(fm, dict) else None)

            declared_roles: list[str] = []
            non_role_targets: list[str] = []
            for target in declared:
                matched_role = roles_by_alias.get(target)
                if matched_role is not None:
                    if matched_role.name not in declared_roles:
                        declared_roles.append(matched_role.name)
                else:
                    non_role_targets.append(target)

            unwired_declared = sorted(set(declared_roles) - set(effective_wired))
            if effective_wired and not unwired_declared:
                status = "wired"
            elif effective_wired and unwired_declared:
                status = "partially_wired"
            else:
                status = "unwired"

            items.append({
                "path": rel,
                "stem": stem,
                "status": status,
                "wired_roles": wired_roles,
                "wired_via_inputs": wired_via_inputs,
                "declared_applies_to": declared,
                "unwired_declared_roles": unwired_declared,
                "non_role_targets": non_role_targets,
            })

    unresolved_refs: list[dict[str, str]] = []
    for role in roles:
        for ref in role.rule_refs:
            links = wikilink.parse_wikilinks(ref)
            if len(links) != 1:
                unresolved_refs.append({"role": role.name, "ref": ref, "reason": "非法 wikilink 格式"})
                continue
            link = links[0]
            try:
                path = wikilink.resolve_target(link.target, vault_root)
                if path is None:
                    reason = "目标文件不存在"
                elif link.section and not wikilink.extract_section(
                    path.read_text(encoding="utf-8"), link.section
                )[1]:
                    reason = "章节锚点未命中；运行时会回退全文"
                else:
                    continue
            except (OSError, wikilink.DuplicateStemError) as exc:
                reason = str(exc)
            unresolved_refs.append({"role": role.name, "ref": ref, "reason": reason})

    summary = {
        "total": len(items),
        "unresolved_refs": unresolved_refs,
        "wired": sum(1 for x in items if x["status"] == "wired"),
        "partially_wired": sum(1 for x in items if x["status"] == "partially_wired"),
        "unwired": sum(1 for x in items if x["status"] == "unwired"),
        "applies_to_gaps": [
            {
                "path": x["path"],
                "wired_roles": sorted(set(x["wired_roles"]) | set(x["wired_via_inputs"])),
                "unwired_declared_roles": x["unwired_declared_roles"],
            }
            for x in items
            if x["unwired_declared_roles"]
        ],
    }
    return {"summary": summary, "items": items}


def _audit_skills(vault_root: Path) -> dict[str, Any]:
    sdir = vault_root.joinpath(*_SKILL_SUBDIR)
    always_list: list[str] = []
    auto_list: list[str] = []
    manual_list: list[str] = []
    policy_conflicts: list[dict[str, Any]] = []

    if sdir.is_dir():
        for note in sorted(sdir.rglob("*.md")):
            # 跳过隐藏文件、下划线文件、域根索引 F-*.md
            if note.name.startswith(".") or note.name.startswith("_") or note.name.startswith("F-"):
                continue
            try:
                raw = note.read_text(encoding="utf-8")
                fm, body = split_frontmatter(raw)
            except (OSError, ValueError):
                continue
            fm = fm if isinstance(fm, dict) else {}
            rel = note.relative_to(vault_root).as_posix()

            trigger = fm.get("trigger") if isinstance(fm.get("trigger"), dict) else {}
            always = trigger.get("always") is True
            keywords = _normalize_list(trigger.get("keywords"))
            file_patterns = _normalize_list(trigger.get("file_patterns"))
            auto_enabled = always or bool(keywords) or bool(file_patterns)

            if always:
                always_list.append(rel)
            elif keywords or file_patterns:
                auto_list.append(rel)
            else:
                manual_list.append(rel)

            if skill_trigger.is_auto_invocation_disabled(fm, body) and auto_enabled:
                policy_conflicts.append({
                    "path": rel,
                    "always": always,
                    "keywords_count": len(keywords),
                    "file_patterns_count": len(file_patterns),
                    "reason": "声明禁止自动调用但仍配置了可自动召回的 trigger",
                })

    return {
        "summary": {
            "total": len(always_list) + len(auto_list) + len(manual_list),
            "always": len(always_list),
            "keyword_or_pattern": len(auto_list),
            "manual_only": len(manual_list),
            "policy_conflicts": len(policy_conflicts),
        },
        "policy_conflicts": policy_conflicts,
        "loaded_paths": sorted(always_list + auto_list + manual_list),
    }


def _audit_artifacts(roles: list[role_loader.Role]) -> dict[str, Any]:
    registered_lints = sorted(artifact_check._LINTS.keys())
    try:
        registry = artifact_registry.load_registry()
    except (artifact_registry.ArtifactRegistryError, ValueError, OSError) as e:
        return {
            "summary": {
                "total": 0,
                "with_lint": 0,
                "unregistered_lints": 0,
                "registered_engine_lints": registered_lints,
                "error": str(e),
                "unregistered_role_refs": 0,
            },
            "unregistered_lint_entries": [],
            "loaded_paths": [],
            "unregistered_role_refs": [],
        }

    unregistered_role_refs = [
        {"role": role.name, "phase": phase, "artifact": aid}
        for role in roles
        for phase, ids in (("produce", role.produces), ("consume", role.consumes))
        for aid in ids
        if aid not in registry
    ]
    with_lint = [spec for spec in registry.values() if spec.lint]
    blocking_lints = [
        {"artifact": spec.artifact, "domain": spec.domain, "lint": spec.lint}
        for spec in with_lint
        if spec.lint_blocking
    ]
    unregistered = [
        {"artifact": spec.artifact, "domain": spec.domain, "lint": spec.lint}
        for spec in with_lint
        if spec.lint not in artifact_check._LINTS
    ]
    return {
        "summary": {
            "total": len(registry),
            "with_lint": len(with_lint),
            "blocking_lints": len(blocking_lints),
            "unregistered_lints": len(unregistered),
            "registered_engine_lints": registered_lints,
            "unregistered_role_refs": len(unregistered_role_refs),
        },
        "blocking_lint_entries": blocking_lints,
        "unregistered_lint_entries": unregistered,
        "unregistered_role_refs": unregistered_role_refs,
        "loaded_paths": sorted(spec.note_path.relative_to(artifact_registry.VAULT_ROOT).as_posix() for spec in registry.values()),
    }


def _audit_doc_gates(vault_root: Path) -> dict[str, Any]:
    """工作流正文门禁措辞分类核对（档位 1 规则）：
    - unlabeled            : 裸写门禁措辞且无归属标签（进入 --strict 拦截）
    - role_builtin_pending : 标 [角色内置门禁]，暂未上浮的真门禁，单列待收口
    - manual_session       : 标 [人工/会话门禁]，引擎不管
    - registered_ref       : 标 [YAML门禁] / [产物注册表门禁]，指向已登记机器门禁
    """
    wf_dir = vault_root / "00-系统" / "工作流模板"
    unlabeled: list[dict[str, Any]] = []
    role_builtin_pending: list[dict[str, Any]] = []
    manual_session: list[dict[str, Any]] = []
    registered_ref: list[dict[str, Any]] = []
    invalid_registered_ref: list[dict[str, Any]] = []
    try:
        registry = artifact_registry.load_registry()
    except (artifact_registry.ArtifactRegistryError, ValueError, OSError):
        registry = {}

    if wf_dir.is_dir():
        for note in sorted(wf_dir.glob("工作流-*.md")):
            try:
                raw = note.read_text(encoding="utf-8")
                _, body = split_frontmatter(raw)
            except (OSError, ValueError):
                continue
            rel = note.relative_to(vault_root).as_posix()
            in_fence = False
            section_tag: str | None = None
            for lineno, line in enumerate(body.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence or not stripped:
                    continue
                if stripped.startswith("#"):
                    if _GATE_TAG_MANUAL in stripped:
                        section_tag = _GATE_TAG_MANUAL
                    elif _GATE_TAG_BUILTIN in stripped:
                        section_tag = _GATE_TAG_BUILTIN
                    elif any(t in stripped for t in _GATE_TAGS_REGISTERED):
                        section_tag = None  # 机器门禁标签只认证所在行，不继承到正文段落
                    else:
                        section_tag = None

                has_manual = _GATE_TAG_MANUAL in stripped
                has_builtin = _GATE_TAG_BUILTIN in stripped
                has_reg = any(t in stripped for t in _GATE_TAGS_REGISTERED)
                if not (_DOC_GATE_RE.search(stripped) or has_manual or has_builtin or has_reg):
                    continue

                snippet = stripped if len(stripped) <= 90 else stripped[:87] + "..."
                item = {"path": rel, "body_line": lineno, "snippet": snippet}
                if has_reg:
                    valid = False
                    if (not has_manual and not has_builtin
                            and "[YAML门禁]" not in stripped
                            and "[产物注册表门禁]" in stripped):
                        match = re.search(r"\blint:\s*([A-Za-z_][A-Za-z0-9_]*)", stripped)
                        valid = bool(match) and any(
                            spec.lint == match.group(1) and spec.lint_blocking
                            for spec in registry.values()
                        )
                    if valid:
                        registered_ref.append(item)
                    else:
                        invalid_registered_ref.append(item)
                elif has_builtin or (not has_manual and section_tag == _GATE_TAG_BUILTIN):
                    role_builtin_pending.append(item)
                elif has_manual or section_tag == _GATE_TAG_MANUAL:
                    manual_session.append(item)
                else:
                    unlabeled.append(item)

    return {
        "summary": {
            "unlabeled": len(unlabeled),
            "role_builtin_pending": len(role_builtin_pending),
            "manual_session": len(manual_session),
            "registered_ref": len(registered_ref),
            "invalid_registered_ref": len(invalid_registered_ref),
        },
        "invalid_registered_ref": invalid_registered_ref,
        "unlabeled": unlabeled,
        "role_builtin_pending": role_builtin_pending,
        "manual_session": manual_session,
        "registered_ref": registered_ref,
    }


def _audit_source_coverage(
    root: Path,
    roles: list[role_loader.Role],
    loaded_workflows: list[workflow.WorkflowTemplate],
    rules: dict[str, Any],
    skills: dict[str, Any],
    artifacts: dict[str, Any],
) -> dict[str, Any]:
    role_dir = root / "00-系统" / "角色基因"
    workflow_dir = root / "00-系统" / "工作流模板"
    rule_dir = root / "00-系统" / "规则"
    skill_dir = root.joinpath(*_SKILL_SUBDIR)
    artifact_dir = root / "00-系统" / "产物注册表"

    def rel(paths: Any) -> set[str]:
        return {path.relative_to(root).as_posix() for path in paths}

    candidates = {
        "roles": rel(role_dir.rglob("角色-*.md")),
        "workflows": rel(workflow_dir.glob("工作流-*.md")),
        "rules": rel(path for path in rule_dir.rglob("*.md")
                     if not path.name.startswith((".", "_"))),
        "skills": rel(path for path in skill_dir.rglob("*.md")
                      if not path.name.startswith((".", "_", "F-"))),
        "artifacts": rel(path for path in artifact_dir.rglob("*.md")
                         if not path.stem.startswith("_")),
    }
    loaded = {
        "roles": rel(role.note_path for role in roles),
        "workflows": rel(item.note_path for item in loaded_workflows),
        "rules": {item["path"] for item in rules["items"]},
        "skills": set(skills["loaded_paths"]),
        "artifacts": set(artifacts["loaded_paths"]),
    }
    skipped = sorted(set().union(*(candidates[kind] - loaded[kind] for kind in candidates)))
    return {
        "candidates": {kind: len(paths) for kind, paths in candidates.items()},
        "loaded": {kind: len(paths) for kind, paths in loaded.items()},
        "skipped": skipped,
    }


def _audit_provider_alignment(
    roles: list[role_loader.Role], vault_root: Path | None = None,
) -> dict[str, Any]:
    """核对角色基因及域 adapter 声明（model / reasoning_effort / vision_inputs）与 llm_providers.yaml 能力是否对齐。"""
    issues: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    root = vault_root or config.VAULT_ROOT
    for role in roles:
        try:
            prov = llm.get_provider(role.model)
        except KeyError:
            issues.append({
                "role": role.name,
                "model": role.model,
                "kind": "unknown_model",
                "reason": f"model '{role.model}' 未在 llm_providers.yaml 登记",
            })
            continue
        if prov.get("deprecated"):
            repl = str(prov.get("deprecated_replacement") or "").strip()
            hint = f"（建议迁移至 '{repl}'）" if repl else ""
            warnings.append({
                "role": role.name,
                "model": role.model,
                "kind": "deprecated_model",
                "reason": f"引用了已弃用 provider '{role.model}'{hint}",
            })
        api_cfg = prov.get("api") or {}
        if role.reasoning_effort and not (
            api_cfg.get("supports_reasoning_effort") or api_cfg.get("reasoning_effort")
        ):
            issues.append({
                "role": role.name,
                "model": role.model,
                "kind": "unsupported_reasoning_effort",
                "reason": (
                    f"基因声明 reasoning_effort='{role.reasoning_effort}'，"
                    f"但 provider '{role.model}' 未声明 supports_reasoning_effort: true"
                ),
            })
        if role.vision_inputs and (prov.get("mode") == "cli_only" or not api_cfg.get("vision")):
            issues.append({
                "role": role.name,
                "model": role.model,
                "kind": "unsupported_vision",
                "reason": (
                    f"基因声明 vision_inputs（{len(role.vision_inputs)} 项），"
                    f"但 provider '{role.model}' 不支持多模态 API（mode={prov.get('mode')}, vision={api_cfg.get('vision')}）"
                ),
            })

        # 同步检查通用角色在各域 adapter 中的 model 覆写与 vision_inputs 声明（2026-12-18）
        rules_root = root / "00-系统" / "规则"
        if rules_root.is_dir():
            for adapter_path in sorted(rules_root.glob(f"*/{role.name}-视角.md")):
                domain_name = adapter_path.parent.name
                try:
                    fm, _ = split_frontmatter(adapter_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(fm, dict):
                    continue
                adapter_vision = fm.get("vision_inputs") or []
                adapter_model = str(fm.get("model") or "").strip()
                effective_model = adapter_model or role.model
                if not adapter_vision and not adapter_model:
                    continue
                try:
                    eff_prov = llm.get_provider(effective_model)
                except KeyError:
                    issues.append({
                        "role": f"{role.name}({domain_name})",
                        "model": effective_model,
                        "kind": "unknown_model",
                        "reason": f"域 adapter '{domain_name}/{adapter_path.name}' 声明 model '{effective_model}' 未在 llm_providers.yaml 登记",
                    })
                    continue
                eff_api = eff_prov.get("api") or {}
                if adapter_model and eff_prov.get("deprecated"):
                    repl = str(eff_prov.get("deprecated_replacement") or "").strip()
                    hint = f"（建议迁移至 '{repl}'）" if repl else ""
                    warnings.append({
                        "role": f"{role.name}({domain_name})",
                        "model": effective_model,
                        "kind": "deprecated_model",
                        "reason": f"域 adapter '{domain_name}/{adapter_path.name}' 引用已弃用 provider '{effective_model}'{hint}",
                    })
                if adapter_model and role.reasoning_effort and not (
                    eff_api.get("supports_reasoning_effort") or eff_api.get("reasoning_effort")
                ):
                    issues.append({
                        "role": f"{role.name}({domain_name})",
                        "model": effective_model,
                        "kind": "unsupported_reasoning_effort",
                        "reason": (
                            f"域 adapter '{domain_name}/{adapter_path.name}' 覆写 model='{effective_model}'，"
                            f"但角色基因声明 reasoning_effort='{role.reasoning_effort}'，"
                            f"该 provider 未声明 supports_reasoning_effort: true"
                        ),
                    })
                if adapter_vision and (eff_prov.get("mode") == "cli_only" or not eff_api.get("vision")):
                    issues.append({
                        "role": f"{role.name}({domain_name})",
                        "model": effective_model,
                        "kind": "unsupported_vision",
                        "reason": (
                            f"域 adapter '{domain_name}/{adapter_path.name}' 声明 vision_inputs（{len(adapter_vision)} 项），"
                            f"但生效 provider '{effective_model}' 不支持多模态 API（mode={eff_prov.get('mode')}, vision={eff_api.get('vision')}）"
                        ),
                    })
    return {
        "summary": {"checked_roles": len(roles), "issues": len(issues), "warnings": len(warnings)},
        "issues": issues,
        "warnings": warnings,
    }


def load_prompt_contracts(path: Path | None = None) -> list[dict[str, Any]]:
    """读取引擎硬编码输出结构契约登记表（.claude/engine/prompt_contracts.yaml）。"""
    import yaml

    target = path or _PROMPT_CONTRACTS_PATH
    if not target.is_file():
        return []
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if raw is None:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("contracts", []), list):
        raise ValueError(f"prompt_contracts.yaml 格式非法（需含 contracts 列表）：{target}")
    return [c for c in raw.get("contracts", []) if isinstance(c, dict)]


def render_prompt_structure(artifact: str) -> str:
    """把登记表中的结构要求注入生产者；缺登记时拒绝继续生成。"""
    for entry in load_prompt_contracts():
        if entry.get("artifact") == artifact:
            structure = str(entry.get("prompt_structure", "")).strip()
            if structure:
                return structure
            break
    raise ValueError(f"产物 {artifact} 缺少 prompt_structure 契约")


def _audit_prompt_contracts(
    roles: list[role_loader.Role],
    vault_root: Path,
    contracts_path: Path | None = None,
) -> dict[str, Any]:
    """核对引擎硬编码输出结构登记表：「有契约必须挂校验器」存在性检查。"""
    issues: list[dict[str, str]] = []
    registered_roles: set[str] = set()
    try:
        contracts = load_prompt_contracts(contracts_path)
    except Exception as exc:
        return {
            "summary": {"total": 0, "issues": 1, "unregistered_subprocess_roles": 0},
            "issues": [{"role": "*", "artifact": "*", "reason": f"登记表加载失败：{exc}"}],
            "unregistered_subprocess_roles": [],
        }

    roles_by_name = {r.name: r for r in roles}
    try:
        registry = artifact_registry.load_registry()
    except artifact_registry.ArtifactRegistryError:
        registry = {}

    for entry in contracts:
        role_name = str(entry.get("role", "")).strip()
        skill_dir = str(entry.get("skill_dir", "")).strip()
        artifact = str(entry.get("artifact", "")).strip()
        expected_lint = str(entry.get("expected_lint", "")).strip()
        require_blocking = bool(entry.get("require_blocking", True))
        validator_script = str(entry.get("validator_script", "")).strip()

        if not str(entry.get("prompt_structure", "")).strip():
            issues.append({
                "role": role_name or "(empty)", "artifact": artifact or "(empty)",
                "reason": "登记契约缺少运行时 prompt_structure",
            })

        if role_name:
            registered_roles.add(role_name)
        if not role_name or role_name not in roles_by_name:
            issues.append({
                "role": role_name or "(empty)",
                "artifact": artifact or "(empty)",
                "reason": f"登记角色 '{role_name}' 不在 vault 角色基因中",
            })
            continue

        if skill_dir:
            main_py = config.PROJECT_ROOT / ".claude" / "skills" / skill_dir / "main.py"
            if not main_py.is_file():
                issues.append({
                    "role": role_name, "artifact": artifact,
                    "reason": f"登记的引擎技能入口不存在：{skill_dir}/main.py",
                })

        spec = registry.get(artifact)
        if spec is None:
            issues.append({
                "role": role_name, "artifact": artifact,
                "reason": f"契约产物 [[{artifact}]] 未在 vault 产物注册表登记",
            })
            continue

        # 核心不变量：有契约必须挂校验器
        if not spec.lint:
            issues.append({
                "role": role_name, "artifact": artifact,
                "reason": f"契约产物 [[{artifact}]] 未在注册表挂接 lint 校验器",
            })
        else:
            if expected_lint and spec.lint != expected_lint:
                issues.append({
                    "role": role_name, "artifact": artifact,
                    "reason": f"注册表 lint='{spec.lint}' 与登记期望 '{expected_lint}' 不一致",
                })
            if spec.lint not in artifact_check._LINTS:
                issues.append({
                    "role": role_name, "artifact": artifact,
                    "reason": f"契约 lint '{spec.lint}' 未在引擎 artifact_check._LINTS 注册",
                })
            if require_blocking and not spec.lint_blocking:
                issues.append({
                    "role": role_name, "artifact": artifact,
                    "reason": f"契约产物 [[{artifact}]] 要求 lint_blocking: true，实际未启用阻断",
                })

        if validator_script and not (vault_root / validator_script).is_file():
            issues.append({
                "role": role_name, "artifact": artifact,
                "reason": f"登记的 vault 校验脚本不存在：{validator_script}",
            })

    # 封闭历史例外：仅存量三个角色继续 advisory；新有产物 subprocess 角色必须登记。
    import yaml

    contract_file = contracts_path or _PROMPT_CONTRACTS_PATH
    raw_contracts = (
        yaml.safe_load(contract_file.read_text(encoding="utf-8")) or {}
        if contract_file.is_file() else {}
    )
    legacy_advisory = set(raw_contracts.get("legacy_advisory_roles") or [])
    unregistered_subproc: list[str] = []
    for r in roles:
        if r.executor != "subprocess" or r.name in registered_roles or not r.produces:
            continue
        try:
            sd = workflow.role_to_skill_dir(r.name)
            if (config.PROJECT_ROOT / ".claude" / "skills" / sd / "main.py").is_file():
                unregistered_subproc.append(f"{r.name} ({sd})")
                if r.name not in legacy_advisory:
                    issues.append({
                        "role": r.name, "artifact": "(unregistered)",
                        "reason": "新增有产物 subprocess 角色未登记 prompt_contracts",
                    })
        except Exception:
            continue

    return {
        "summary": {
            "total": len(contracts),
            "issues": len(issues),
            "unregistered_subprocess_roles": len(unregistered_subproc),
        },
        "issues": issues,
        "unregistered_subprocess_roles": sorted(unregistered_subproc),
    }


# 拍脑袋初值：单角色常驻技能软提醒阈值（防常驻膨胀挤占预算），待实战数据校准
_ALWAYS_BLOAT_SOFT_LIMIT = 4


def _role_skill_dir_for_audit(role: role_loader.Role, vault_root: Path) -> Path | None:
    genes_root = vault_root / "00-系统" / "角色基因"
    try:
        seg = role.note_path.resolve().parent.relative_to(genes_root.resolve())
    except ValueError:
        return None
    sdir = vault_root / "20-知识" / "角色技能" / seg / role.name
    return sdir if sdir.is_dir() else None


def _audit_step_skills(
    roles: list[role_loader.Role],
    roles_by_alias: dict[str, role_loader.Role],
    loaded_workflows: list[workflow.WorkflowTemplate],
    vault_root: Path,
) -> dict[str, Any]:
    """审计工作流步骤级 skills 声明，并输出常驻/步骤双向升降级信号（advisory）。"""
    issues: list[dict[str, str]] = []
    redundant_with_always: list[dict[str, str]] = []
    # (role_name, skill_stem) -> set of workflow names declaring it in step.skills
    step_decl_wfs: dict[tuple[str, str], set[str]] = {}
    # role_name -> set of workflow names where this role executes (linear or module_dev_loop)
    role_exec_wfs: dict[str, set[str]] = {}

    # 预扫每个角色的技能目录，缓存 always 集与禁用集
    role_skill_meta: dict[str, dict[str, dict[str, bool]]] = {}
    always_bloat_warnings: list[dict[str, Any]] = []
    for role in roles:
        sdir = _role_skill_dir_for_audit(role, vault_root)
        meta: dict[str, dict[str, bool]] = {}
        always_stems: list[str] = []
        if sdir is not None:
            for note in sorted(sdir.glob("*.md")):
                if note.name.startswith((".", "_")):
                    continue
                try:
                    raw = note.read_text(encoding="utf-8")
                    fm, body = split_frontmatter(raw)
                except (OSError, ValueError):
                    continue
                trigger = fm.get("trigger") if isinstance(fm, dict) else None
                is_always = isinstance(trigger, dict) and trigger.get("always") is True
                disabled = skill_trigger.is_auto_invocation_disabled(fm, body)
                meta[note.stem] = {"always": is_always, "disabled": disabled}
                if is_always:
                    always_stems.append(note.stem)
        role_skill_meta[role.name] = meta
        if len(always_stems) > _ALWAYS_BLOAT_SOFT_LIMIT:
            always_bloat_warnings.append({
                "role": role.name,
                "count": len(always_stems),
                "soft_limit": _ALWAYS_BLOAT_SOFT_LIMIT,
                "skills": always_stems,
            })

    def _check_binding(wf_name: str, step_idx: int, role_alias: str, skills_tuple: tuple[str, ...]) -> None:
        role_obj = roles_by_alias.get(role_alias)
        if role_obj is None:
            if skills_tuple:
                issues.append({
                    "workflow": wf_name,
                    "step": str(step_idx),
                    "role": role_alias,
                    "skill": ", ".join(skills_tuple),
                    "reason": f"未知角色 '{role_alias}'，无法校验步骤级 skills",
                })
            return
        role_exec_wfs.setdefault(role_obj.name, set()).add(wf_name)
        meta = role_skill_meta.get(role_obj.name, {})
        for stem in skills_tuple:
            info = meta.get(stem)
            if info is None:
                issues.append({
                    "workflow": wf_name,
                    "step": str(step_idx),
                    "role": role_obj.name,
                    "skill": stem,
                    "reason": f"角色 '{role_obj.name}' 技能目录下不存在 '{stem}.md'",
                })
                continue
            if info["disabled"]:
                issues.append({
                    "workflow": wf_name,
                    "step": str(step_idx),
                    "role": role_obj.name,
                    "skill": stem,
                    "reason": f"技能 '{stem}' 声明禁止自动调用，不得绑定为步骤默认技能",
                })
                continue
            if info["always"]:
                redundant_with_always.append({
                    "workflow": wf_name,
                    "step": str(step_idx),
                    "role": role_obj.name,
                    "skill": stem,
                })
            step_decl_wfs.setdefault((role_obj.name, stem), set()).add(wf_name)

    total_declared = 0
    for wf in loaded_workflows:
        for idx, step in enumerate(wf.steps, start=1):
            if step.type == "linear" and step.role:
                total_declared += len(step.skills)
                _check_binding(wf.name, idx, step.role, step.skills)
            elif step.type == "module_development_loop":
                eng_skills = step.engineer_skills or {}
                for eng_key, role_alias in (("backend", "dev_backend"), ("frontend", "dev_frontend")):
                    sks = eng_skills.get(eng_key, ())
                    total_declared += len(sks)
                    _check_binding(wf.name, idx, role_alias, sks)

    promotion_candidates: list[dict[str, Any]] = []
    for (rname, stem), wfs in sorted(step_decl_wfs.items()):
        if role_skill_meta.get(rname, {}).get(stem, {}).get("always"):
            continue
        all_wfs = role_exec_wfs.get(rname, set())
        if len(wfs) >= 2 and all_wfs and wfs >= all_wfs:
            promotion_candidates.append({
                "role": rname,
                "skill": stem,
                "workflows": sorted(wfs),
            })

    return {
        "summary": {
            "total_declared": total_declared,
            "issues": len(issues),
            "redundant_with_always": len(redundant_with_always),
            "promotion_candidates": len(promotion_candidates),
            "always_bloat_warnings": len(always_bloat_warnings),
        },
        "issues": issues,
        "redundant_with_always": redundant_with_always,
        "promotion_candidates": promotion_candidates,
        "always_bloat_warnings": always_bloat_warnings,
    }


def build_wiring_report(vault_root: Path | None = None) -> dict[str, Any]:
    """Build a read-only wiring report from the vault and engine loaders."""
    root = Path(vault_root) if vault_root is not None else config.VAULT_ROOT
    roles = role_loader.list_roles()
    loaded_workflows = workflow.list_workflows()
    roles_by_alias: dict[str, role_loader.Role] = {}
    for role in roles:
        for alias in role.all_names:
            roles_by_alias[alias] = role

    rules = _audit_rules(roles, roles_by_alias, root)
    skills = _audit_skills(root)
    artifacts = _audit_artifacts(roles)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "vault_root": str(root),
        "artifact_check_mode": artifact_check.check_mode(),
        "roles_count": len(roles),
        "workflows": _audit_workflows(roles_by_alias, loaded_workflows),
        "rules": rules,
        "skills": skills,
        "artifacts": artifacts,
        "doc_gates": _audit_doc_gates(root),
        "provider_alignment": _audit_provider_alignment(roles, root),
        "prompt_contracts": _audit_prompt_contracts(roles, root),
        "step_skills": _audit_step_skills(roles, roles_by_alias, loaded_workflows, root),
        "source_coverage": _audit_source_coverage(
            root, roles, loaded_workflows, rules, skills, artifacts,
        ),
    }


def _empty_core_sources(report: dict[str, Any]) -> list[str]:
    # 此脚本只审计配套 adam vault：五类接线来源均有现存内容。
    # 任一类为零意味着快照缺失或被清空，不能把“无冲突”解释为接线合格。
    counts = {
        "角色基因": report["roles_count"],
        "工作流模板": len(report["workflows"]),
        "规则": report["rules"]["summary"]["total"],
        "角色技能": report["skills"]["summary"]["total"],
        "产物注册表": report["artifacts"]["summary"]["total"],
    }
    return [name for name, count in counts.items() if count == 0]


def render_text_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("=" * 68)
    lines.append("Engine Wiring Audit（引擎真实接线快照 · 零 LLM 成本）")
    lines.append("=" * 68)
    lines.append(f"生成时间          : {report['generated_at']}")
    lines.append(f"VAULT_ROOT        : {report['vault_root']}")
    lines.append(f"artifact_check    : {report['artifact_check_mode']}")
    if report["artifact_check_mode"] != "fail":
        lines.append("  ❌ 产物检查当前无法阻断失败；--strict 不放行")
    lines.append(f"已加载角色数      : {report['roles_count']}")
    if report["source_coverage"]["skipped"]:
        lines.append("  ? Skipped wiring source files:")
        for path in report["source_coverage"]["skipped"]:
            lines.append(f"      - {path}")
    if missing := _empty_core_sources(report):
        lines.append(f"  ❌ 核心接线来源为空：{', '.join(missing)}")

    lines.append("\n[1] 工作流模板与实际生效门禁")
    for wf in report["workflows"]:
        lines.append(
            f"  - {wf['name']} (domain={wf['domain']}, halt_on_failure={wf['halt_on_failure']}, steps={wf['step_count']})"
        )
        for st in wf["steps"]:
            label = st.get("role") or st.get("name") or st["type"]
            gates_txt = ", ".join(st["active_gates"]) if st["active_gates"] else "无自动门禁"
            extra = f" [⚠️ {st['artifact_check']}]" if st.get("artifact_check") == "skipped_by_contract_overrides" else ""
            lines.append(f"      #{st['index']} [{st['type']}] {label} → {gates_txt}{extra}")

    rs = report["rules"]["summary"]
    lines.append(
        f"\n[2] 规则接线面（总计 {rs['total']}：已完整挂载 {rs['wired']} / 部分挂载 {rs['partially_wired']} / 未挂载 {rs['unwired']}）"
    )
    if rs["unresolved_refs"]:
        lines.append("  ❌ rule_refs 文件或章节无法按运行时口径展开：")
        for issue in rs["unresolved_refs"]:
            lines.append(f"      - {issue['role']} {issue['ref']}：{issue['reason']}")
    if rs["applies_to_gaps"]:
        lines.append("  ⚠️ applies_to 声明了角色但对应角色基因未挂 rule_refs：")
        for gap in rs["applies_to_gaps"]:
            lines.append(
                f"      - {gap['path']}：已挂 {gap['wired_roles'] or '无'} | 缺挂 {gap['unwired_declared_roles']}"
            )
    else:
        lines.append("  ✅ 无 applies_to 角色缺挂。")

    ss = report["skills"]["summary"]
    lines.append(
        f"\n[3] 角色技能召回面（总计 {ss['total']}：always={ss['always']} / 自动召回={ss['keyword_or_pattern']} / 仅手动={ss['manual_only']}）"
    )
    if report["skills"]["policy_conflicts"]:
        lines.append(f"  ❌ 发现 {ss['policy_conflicts']} 条禁用策略冲突：")
        for c in report["skills"]["policy_conflicts"]:
            lines.append(f"      - {c['path']}（always={c['always']}, kw={c['keywords_count']}, fp={c['file_patterns_count']}）")
    else:
        lines.append("  ✅ 无禁用自动调用策略冲突。")

    art = report["artifacts"]["summary"]
    lines.append(
        f"\n[4] 产物注册表与 Lint（注册 {art['total']} 条，声明 lint {art['with_lint']} 条"
        f"（blocking {art.get('blocking_lints', 0)} 条），引擎已注册 _LINTS={art['registered_engine_lints']}）"
    )
    if art.get("error"):
        lines.append(f"  ❌ 产物注册表加载失败：{art['error']}")
    if report["artifacts"]["unregistered_role_refs"]:
        lines.append("  ? Role artifact IDs missing from registry:")
        for item in report["artifacts"]["unregistered_role_refs"]:
            lines.append(f"      - {item['role']}.{item['phase']}: {item['artifact']}")
    if report["artifacts"].get("blocking_lint_entries"):
        for item in report["artifacts"]["blocking_lint_entries"]:
            lines.append(f"      - [blocking] {item['domain']}/{item['artifact']} → lint={item['lint']}")
    if report["artifacts"]["unregistered_lint_entries"]:
        lines.append("  ⚠️ 声明了 lint 但引擎未注册：")
        for item in report["artifacts"]["unregistered_lint_entries"]:
            lines.append(f"      - {item['domain']}/{item['artifact']} → lint={item['lint']}")

    dg = report["doc_gates"]
    dgs = dg["summary"]
    lines.append(
        f"\n[5] 工作流正文门禁标签分类（裸写违规={dgs['unlabeled']} / 角色内置待收口={dgs['role_builtin_pending']} "
        f"/ 人工会话={dgs['manual_session']} / 已登记引用={dgs['registered_ref']}）"
    )
    if dg["invalid_registered_ref"]:
        lines.append("  ❌ 正文声称已登记，但没有可核对的机器门禁引用：")
        for item in dg["invalid_registered_ref"]:
            lines.append(f"      - {item['path']} (正文 L{item['body_line']}): {item['snippet']}")
    if dg["unlabeled"]:
        lines.append("  ❌ 正文裸写门禁措辞（缺归属标签，--strict 拦截）：")
        for item in dg["unlabeled"]:
            lines.append(f"      - {item['path']} (正文 L{item['body_line']}): {item['snippet']}")
    if dg["role_builtin_pending"]:
        lines.append("  ⚠️ 角色内置门禁（待收口至引擎统一登记点）：")
        for item in dg["role_builtin_pending"]:
            lines.append(f"      - {item['path']} (正文 L{item['body_line']}): {item['snippet']}")
    if dg["manual_session"]:
        lines.append("  ℹ️ 人工/会话门禁（不进引擎）：")
        for item in dg["manual_session"]:
            lines.append(f"      - {item['path']} (正文 L{item['body_line']}): {item['snippet']}")

    pa = report.get("provider_alignment") or {"summary": {"checked_roles": 0, "issues": 0, "warnings": 0}, "issues": [], "warnings": []}
    pa_warns = pa.get("warnings") or []
    lines.append(
        f"\n[6] 角色基因与 Provider 能力对齐（检查 {pa['summary']['checked_roles']} 角色，冲突 {pa['summary']['issues']} 项，弃用提示 {len(pa_warns)} 项）"
    )
    if pa["issues"]:
        lines.append("  ❌ 角色声明与 provider 能力不匹配（--strict 拦截）：")
        for item in pa["issues"]:
            lines.append(f"      - {item['role']} ({item['model']}): {item['reason']}")
    else:
        lines.append("  ✅ 全部角色 model / reasoning_effort / vision_inputs 与 provider 能力对齐。")
    if pa_warns:
        lines.append("  ⚠️ 仍在引用已弃用 provider（提示级，建议迁移）：")
        for item in pa_warns:
            lines.append(f"      - {item['role']} ({item['model']}): {item['reason']}")

    pc = report.get("prompt_contracts") or {
        "summary": {"total": 0, "issues": 0, "unregistered_subprocess_roles": 0},
        "issues": [], "unregistered_subprocess_roles": [],
    }
    lines.append(
        f"\n[7] 引擎硬编码输出契约登记（已登记 {pc['summary']['total']} 条，缺口 {pc['summary']['issues']} 项"
        f"，未登记有产物 subprocess 角色 {pc['summary']['unregistered_subprocess_roles']} 个）"
    )
    if pc["issues"]:
        lines.append("  ❌ 契约登记与校验器不匹配（--strict 拦截）：")
        for item in pc["issues"]:
            lines.append(f"      - {item['role']} / {item['artifact']}: {item['reason']}")
    else:
        lines.append("  ✅ 已登记硬编码输出契约均已挂接有效校验器。")
    if pc["unregistered_subprocess_roles"]:
        lines.append(f"  ℹ️ 未登记契约的有产物 subprocess 角色（advisory）：{', '.join(pc['unregistered_subprocess_roles'])}")

    sts = report.get("step_skills") or {
        "summary": {
            "total_declared": 0, "issues": 0, "redundant_with_always": 0,
            "promotion_candidates": 0, "always_bloat_warnings": 0,
        },
        "issues": [], "redundant_with_always": [],
        "promotion_candidates": [], "always_bloat_warnings": [],
    }
    stss = sts["summary"]
    lines.append(
        f"\n[8] 步骤级技能声明与升降级提示（已声明 {stss['total_declared']} 项，错误 {stss['issues']} 项"
        f"，冗余 {stss['redundant_with_always']} / 候选升级 {stss['promotion_candidates']} / 常驻膨胀提醒 {stss['always_bloat_warnings']}）"
    )
    if sts["issues"]:
        lines.append("  ❌ 步骤级 skills 声明非法（--strict 拦截）：")
        for item in sts["issues"]:
            lines.append(f"      - {item['workflow']} #{item['step']} {item['role']} [{item['skill']}]: {item['reason']}")
    else:
        lines.append("  ✅ 全部步骤级 skills 声明均可解析且无策略冲突。")
    for item in sts["redundant_with_always"]:
        lines.append(
            f"  ℹ️ 冗余声明（advisory）：{item['workflow']} #{item['step']} {item['role']} [{item['skill']}] 已标 always: true，可清理步骤重复声明"
        )
    for item in sts["promotion_candidates"]:
        lines.append(
            f"  ℹ️ 候选升级常驻（advisory）：{item['role']} [{item['skill']}] 已覆盖全部 {len(item['workflows'])} 条工作流（{', '.join(item['workflows'])}），可评估是否通过跨工作流反例测试后升为 always: true"
        )
    for item in sts["always_bloat_warnings"]:
        lines.append(
            f"  ⚠️ 常驻膨胀提醒（advisory）：{item['role']} 当前 always={item['count']} > 软上限 {item['soft_limit']}（拍脑袋初值），建议评估将部分技能降级至 step.skills"
        )

    return "\n".join(lines)


def write_snapshot(report: dict[str, Any], vault_root: Path | None = None) -> Path:
    root = Path(vault_root) if vault_root is not None else config.VAULT_ROOT
    target = root / _SNAPSHOT_REL
    atomic_write_text(target, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return target


def strict_violations(
    report: dict[str, Any],
    *,
    allow_non_fail_artifact_check: bool = False,
) -> list[str]:
    """返回 --strict 口径下的违规项列表（空列表表示通过）。

    `allow_non_fail_artifact_check=True` 供 run_chain 本地开跑预检复用：
    允许用户显式设 AGENT_ARTIFACT_CHECK=warn/off 放宽产物闸（写入运行清单留痕），
    其余接线违规一律拦截。
    """
    violations: list[str] = []
    if report["skills"]["summary"]["policy_conflicts"] > 0:
        violations.append(f"技能禁用策略冲突({report['skills']['summary']['policy_conflicts']})")
    if report["rules"]["summary"]["applies_to_gaps"]:
        violations.append(f"规则 applies_to 缺挂({len(report['rules']['summary']['applies_to_gaps'])})")
    if report["artifacts"]["summary"]["unregistered_lints"] > 0:
        violations.append(f"未注册产物 lint({report['artifacts']['summary']['unregistered_lints']})")
    if report["artifacts"]["summary"]["unregistered_role_refs"] > 0:
        violations.append(f"角色引用未注册产物({report['artifacts']['summary']['unregistered_role_refs']})")
    if report["doc_gates"]["summary"]["unlabeled"] > 0:
        violations.append(f"工作流正文裸写门禁({report['doc_gates']['summary']['unlabeled']})")
    if report["rules"]["summary"]["unresolved_refs"]:
        violations.append(f"无效 rule_refs 锚点({len(report['rules']['summary']['unresolved_refs'])})")
    if report["doc_gates"]["summary"]["invalid_registered_ref"] > 0:
        violations.append(f"无效正文已登记门禁引用({report['doc_gates']['summary']['invalid_registered_ref']})")
    if report["artifacts"]["summary"].get("error"):
        violations.append(f"产物注册表加载失败({report['artifacts']['summary']['error']})")
    if not allow_non_fail_artifact_check and report["artifact_check_mode"] != "fail":
        violations.append(f"artifact_check 非 fail({report['artifact_check_mode']})")
    missing_core = _empty_core_sources(report)
    if missing_core:
        violations.append(f"核心接线来源为空({', '.join(missing_core)})")
    if report["source_coverage"]["skipped"]:
        violations.append(f"存在跳过/解析失败的接线源文件({len(report['source_coverage']['skipped'])})")
    pa_issues = (report.get("provider_alignment") or {}).get("summary", {}).get("issues", 0)
    if pa_issues > 0:
        violations.append(f"角色与 provider 能力不对齐({pa_issues})")
    pc_issues = (report.get("prompt_contracts") or {}).get("summary", {}).get("issues", 0)
    if pc_issues > 0:
        violations.append(f"硬编码输出契约缺校验器({pc_issues})")
    st_issues = (report.get("step_skills") or {}).get("summary", {}).get("issues", 0)
    if st_issues > 0:
        violations.append(f"步骤级 skills 声明非法({st_issues})")
    return violations


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(description="零 LLM 成本的引擎真实接线审计")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument(
        "--write-snapshot", action="store_true",
        help="将 JSON 快照写入 00-系统/.runtime-state/wiring-snapshot.json",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="接线声明与实际加载不符、门禁未登记或产物检查无法阻断时返回非零退出码",
    )
    args = parser.parse_args(argv)

    report = build_wiring_report()
    if args.write_snapshot:
        path = write_snapshot(report)
        print(f"已写入快照：{path}", file=sys.stderr)

    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text_report(report))

    if args.strict and strict_violations(report):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
