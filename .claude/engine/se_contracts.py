"""SE 产物的阻断校验与任务索引解析。"""
from __future__ import annotations

import re
from pathlib import Path

from .obsidian_io import split_frontmatter

PROJECT_TYPES = ("backend-only", "frontend-only", "full-stack")
# 与技术主管的任务编号格式一致，依赖、标题和正文里的编号不算任务行。
TASK_ROW = re.compile(r"^[ \t]*\|[ \t]*(T\d+[a-z]?)[ \t]*\|", re.M)
_TASK = re.compile(r"^[ \t#>*|+\-]*(?:\d+[.)、]\s*)?(?:任务\s*)?[`\[]*(T\d+[a-z]?)(?![a-zA-Z0-9])", re.M)
_ENDPOINT = re.compile(
    r"(?i)\b(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b[ \t`|]+/[^\s`|]*"
    r"|\brpc\s+\w+\s*\([^)]*\)\s*returns\s*\([^)]*\)"
)
_NO_API = re.compile(r"(?mi)^[\s#>*\-`]*(?:本项目\s*)?无(?:对外)?\s*(?:API|HTTP\s*接口|接口)(?:[。.!，,；;：:\s`]|$)")


def _sections(pattern, body):
    matches = list(pattern.finditer(body))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        yield match, body[match.end():end]


def lint_brief(content: str, *, project=None, path=None) -> list[str]:
    meta, body = split_frontmatter(content)
    issues = []
    if (meta or {}).get("project_type") not in PROJECT_TYPES:
        issues.append(f"frontmatter.project_type 必须为 {PROJECT_TYPES} 之一")
    tasks = list(_sections(_TASK, body))
    if not tasks:
        issues.append("缺少 T 编号任务")
    for m, detail in tasks:
        fields = re.split(r"验收(?:标准|条件)?|acceptance(?: criteria)?", detail, maxsplit=1, flags=re.I)
        if len(fields) != 2 or not all(_has_value(f) for f in fields):
            issues.append(f"{m[1]} 缺少任务描述或验收标准")
    return issues


def _has_value(field: str) -> bool:
    value = field.strip(" \t\r\n|#*-：:，,。.;；`")
    return (value in {"{}", "[]"} or bool(re.search(r"\w", value))) and value.lower() not in {"待补充", "待定", "todo", "tbd"}


_INDEX_SIDES = {"后端": "frontend-only", "前端": "backend-only"}


def lint_index(
    content: str,
    *,
    project=None,
    path: Path | None = None,
    side: str = "后端",
) -> list[str]:
    if side not in _INDEX_SIDES:
        raise ValueError(f"unsupported SE index side: {side!r}")
    skip_project_type = _INDEX_SIDES[side]
    meta, body = split_frontmatter(content)
    meta = meta or {}
    declared = TASK_ROW.findall(body)
    if re.search(rf"^#\s+无{side}任务\s*$", body, re.M):
        if declared or meta.get("status") not in (None, "skipped"):
            return ["跳过声明与任务行或状态冲突"]
        if meta.get("project_type") == skip_project_type and meta.get("decided_by") == "project_type-frontmatter":
            return []
        reason = re.search(r"(?m)^[* \t]*(?:判定理由|理由|原因)[* \t]*[:：](.*)$", body)
        if reason and _has_value(reason[1]) and "未给出具体理由" not in reason[1]:
            return []
        return [f"无{side}任务须写明理由"]
    issues = []
    if meta.get("status") == "skipped" or meta.get("project_type") == skip_project_type:
        issues.append(f"{side}任务与跳过状态冲突")
    if not re.search(r"^## 任务清单\s*$", body, re.M):
        issues.append("缺少任务清单章节")
    if not re.search(r"^\|\s*id\s*\|\s*标题\s*\|\s*工时\(h\)\s*\|\s*depends_on\s*\|", body, re.M | re.I):
        issues.append("缺少标准任务表头")
    if not declared:
        issues.append("缺少 T 编号任务行")
    if len(set(declared)) != len(declared):
        issues.append("任务编号重复")
    if path is not None:
        for tid in declared:
            if not path.with_name(f"给{side}-{tid}.md").is_file():
                issues.append(f"缺少任务卡 给{side}-{tid}.md")
    return issues


def lint_frontend_index(content: str, *, project=None, path: Path | None = None) -> list[str]:
    return lint_index(content, project=project, path=path, side="前端")


_FIELD = re.compile(
    r"(?P<request>请求(?:字段|体|参数)?|入参|\brequest\b)"
    r"|(?P<response>响应(?:字段|体|参数)?|出参|\bresponse\b)"
    r"|(?P<error>错误(?:码|处理)?|失败|\berrors?\b)", re.I
)


def lint_api(content: str, *, project=None, path=None) -> list[str]:
    _, body = split_frontmatter(content)
    issues = []
    if not re.search(r"^#\s+\S", body, re.M):
        issues.append("缺少 Markdown 标题")
    endpoints = list(_sections(_ENDPOINT, body))
    if _NO_API.search(body):
        return issues + (["无 API 声明与接口定义冲突"] if endpoints else [])
    if not endpoints:
        return issues + ["缺少 HTTP 方法与路径、RPC 声明或明确的无 API 声明"]
    for m, detail in endpoints:
        name = m.group()
        present = {label.lastgroup for label, field in _sections(_FIELD, detail)
                   if _has_value(field)}
        if not name.lower().startswith("rpc"):
            for key, label in (("request", "请求"), ("response", "响应")):
                if key not in present:
                    issues.append(f"{name} 缺少{label}说明")
        # HTTP 标准的 4xx / 5xx 表示客户端和服务端错误。
        if "error" not in present and not re.search(r"\b[45]\d\d\b", detail):
            issues.append(f"{name} 缺少错误码或错误处理说明")
    return issues
