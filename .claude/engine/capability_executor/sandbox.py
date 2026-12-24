"""
capability_executor/sandbox.py — 路径 sandbox 校验。

规范：`00-系统/规则/capability注册表规范.md §3.2 + §12`

**校验点**：
1. `inputs.file_ref` 类型的输入路径：确认落在 `sandbox.allowed_paths` 内
2. `outputs.path_pattern` 渲染后：确认落在 `sandbox.allowed_paths` 内

**默认允许集**（manifest.sandbox.allowed_paths 缺省时兜底）：
- `10-项目/*/交付物/`（vault 项目产物目录）
- `20-知识/能力注册表/<root>/调用日志/`（audit 落盘位置，由 audit_writer 自动 pass）

**为什么用 fnmatch 而不是 glob.match**：
- fnmatch 是纯字符串模式匹配，跨平台一致（Windows Path.match 有 corner case）
- 现有 obsidian_io.py 未提供 glob 匹配 helper，本模块自持
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from ..config import VAULT_ROOT
from .base import SandboxViolationError


def _to_rel_posix(path: Path | str, root: Path) -> str | None:
    """把 path 转成相对 root 的归一化 POSIX 路径字符串。

    - 绝对与相对路径统一按 `(root_r / p).resolve()` 归一化，拦截 `..` 穿越与符号链接逃逸
    - 无法定位到 root 内 → 返回 None（调用方判定为越权）
    """
    p = Path(path)
    root_r = root.resolve()
    candidate = p.resolve() if p.is_absolute() else (root_r / p).resolve()
    try:
        rel = candidate.relative_to(root_r)
    except ValueError:
        return None
    return rel.as_posix()


@lru_cache(maxsize=256)
def _compile_glob_pattern(pat: str, require_file_under_dir: bool = False) -> re.Pattern[str]:
    """将 vault 相对路径 glob 编译为严格分段正则（`*` 不跨 `/`，`**` 才跨段）。

    - 目录后缀 `/`（如 `10-项目/*/交付物/`）：
      - 默认匹配该目录本身及其任意子孙
      - `require_file_under_dir=True` 时仅匹配目录下的文件/子路径（拦截目录本身）
    - 无 `/` 后缀（如 `10-项目/*/交付物/*`）按段精确匹配
    """
    is_dir = pat.endswith("/")
    clean = pat.rstrip("/")
    out: list[str] = ["^"]
    i = 0
    n = len(clean)
    while i < n:
        ch = clean[i]
        if ch == "*" and i + 1 < n and clean[i + 1] == "*":
            out.append(".*")
            i += 2
        elif ch == "*":
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    if is_dir:
        out.append("/.+$" if require_file_under_dir else "(?:/.*)?$")
    else:
        out.append("$")
    return re.compile("".join(out))


@lru_cache(maxsize=256)
def _match_rel_against_patterns(
    rel: str, patterns_tuple: tuple[str, ...], require_file_under_dir: bool = False,
) -> bool:
    """B5：可缓存的内层 glob 匹配循环（严格分段正则，避免 fnmatch `*` 跨 `/` 穿透）。"""
    for pat in patterns_tuple:
        if _compile_glob_pattern(pat, require_file_under_dir).match(rel):
            return True
    return False


def check_path_within(
    path: Path | str,
    allowed_patterns: list[str],
    *,
    vault_root: Path | None = None,
    require_file: bool = False,
) -> bool:
    """判断 path 是否落在 allowed_patterns 内（严格分段 glob 匹配）。

    - path：待校验的路径（绝对或相对 vault_root，统一 resolve 归一化防 `..` 穿越）
    - allowed_patterns：形如 `"10-项目/*/交付物/"` 的 glob
    - vault_root：默认取 config.VAULT_ROOT；测试可传自定义
    - require_file：为 True 时（用于 `outputs[].type == "file"`），拒绝空串、尾斜杠、目录本身及已存在的目录

    匹配语义：
    - 目录后缀 `/`（如 `10-项目/*/交付物/`）视为"允许该目录及其子孙"
    - 无 `/` 后缀（如 `10-项目/*/API契约.md`）视为"精确文件匹配"
    - `*` 仅匹配单段 `[^/]*`（不跨 `/`），`**` 才跨段
    """
    raw = str(path)
    if not raw.strip():
        return False
    if require_file and raw.endswith(("/", "\\")):
        return False
    vr = (vault_root or VAULT_ROOT).resolve()
    rel = _to_rel_posix(raw, vr)
    if rel is None or rel in ("", "."):
        return False
    if require_file and (vr / rel).is_dir():
        return False
    return _match_rel_against_patterns(rel, tuple(allowed_patterns), require_file)


def invalidate_cache() -> None:
    """B5：清 glob 匹配 cache（测试用）。"""
    _match_rel_against_patterns.cache_clear()
    _compile_glob_pattern.cache_clear()


def assert_path_within(
    path: Path | str,
    allowed_patterns: list[str],
    *,
    label: str = "path",
    vault_root: Path | None = None,
    require_file: bool = False,
) -> None:
    """check_path_within 的 fail-closed 变体。违反 → SandboxViolationError。"""
    if not check_path_within(
        path, allowed_patterns, vault_root=vault_root, require_file=require_file,
    ):
        raise SandboxViolationError(
            f"{label} '{path}' 越出 sandbox.allowed_paths={allowed_patterns}"
        )


def default_allowed_paths(root: str) -> list[str]:
    """capability 的默认沙箱允许集。依据：规范 §3.2。

    root 是 capability_id 的 `<root>` 部分（如 `web-scraper`）。
    """
    return [
        "10-项目/*/交付物/",
        f"20-知识/能力注册表/{root}/调用日志/",
    ]


def get_sandbox_allowed(manifest: dict) -> list[str]:
    """从 manifest 读 sandbox.allowed_paths，缺失回退默认集。"""
    sandbox = manifest.get("sandbox") or {}
    allowed = sandbox.get("allowed_paths")
    if allowed:
        return list(allowed)
    root = manifest["id"].split("/", 1)[0]
    return default_allowed_paths(root)
