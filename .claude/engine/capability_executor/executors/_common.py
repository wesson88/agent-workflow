"""
capability_executor/executors/_common.py — python/shell/node executor 复用的 helper。

- `render_argv_template`：把 `runtime.entry` 里的 `{{input_name}}` 替换为实际值
- `resolve_working_dir`：算 subprocess cwd（manifest 显式 > project_code_root 兜底）
- `resolve_artifact_paths`：按 manifest.outputs.path_pattern 渲染 + 校验文件存在
- `error_result` / `run_capability_subprocess`：三 executor 共用的错误结果构造
  与 subprocess 执行主体（2026-07-18 评审去重：原三份 ~90% 逐行复制）
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from ..base import ExecutorResult
from ..manifest_loader import get_timeout_s
from ...config import PROJECT_ROOT, VAULT_ROOT, project_code_root

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

# vault 前缀清单：一旦渲染后的 token 以这些开头，视为 vault 相对路径，
# executor 会展开为 VAULT_ROOT 绝对路径传给 subprocess。
# 避免 subprocess 相对 cwd（working_dir）写文件导致 artifact 逃逸出 vault 沙箱。
_VAULT_PREFIXES = ("10-项目/", "20-知识/", "00-系统/", "99-临时/")


def render_argv_template(
    tokens: list[str],
    inputs: dict[str, Any],
    project: str,
) -> list[str]:
    """把 tokens 里的 `{{input_name}}` 和 `{project}` 替换成实际值。

    - `{{...}}`：从 inputs 找；找不到 → 保留原样（executor 后续报错 or 脚本处理）
    - `{project}`：直接替换项目名
    - **vault 相对路径 → 绝对路径**：渲染完毕后若 token 以 `10-项目/` / `20-知识/` /
      `00-系统/` / `99-临时/` 开头，前缀 `VAULT_ROOT` 展开为绝对路径。
      避免 subprocess 相对 cwd 写文件（依据：sandbox 强约束 artifact 落 vault 内）。
    - `{ts}` / `{name}` 等其它：只在 outputs.path_pattern 里由 resolve_artifact_paths 处理，
      本函数 argv 层不管
    """
    out: list[str] = []
    for tok in tokens:
        rendered = tok
        # {{input_name}}
        def _repl(m: re.Match) -> str:
            name = m.group(1)
            if name in inputs:
                return str(inputs[name])
            return m.group(0)  # 保留原样
        rendered = _TEMPLATE_RE.sub(_repl, rendered)
        rendered = rendered.replace("{project}", project)
        # vault 相对路径 → 绝对（P9 PoC 实测暴露：subprocess 相对 cwd 写文件会逃出沙箱）
        if any(rendered.startswith(p) for p in _VAULT_PREFIXES):
            rendered = str(VAULT_ROOT / rendered)
        out.append(rendered)
    return out


def resolve_working_dir(manifest: dict) -> Path:
    """算 subprocess cwd。

    优先级：
    1. manifest.runtime.working_dir（展开环境变量；绝对路径直接用，相对路径相对 PROJECT_ROOT）
    2. 环境变量 AGENT_TOOLS_ROOT / <root>（跨设备统一工具根目录，推荐在 .env 配置）
    3. PROJECT_ROOT / tools / <root>（默认回退）
    """
    runtime = manifest.get("runtime", {})
    wd = runtime.get("working_dir")
    if wd:
        expanded = os.path.expandvars(str(wd))
        p = Path(expanded).expanduser()
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        return p
    root = manifest["id"].split("/", 1)[0]
    tools_root = os.environ.get("AGENT_TOOLS_ROOT", "").strip()
    if tools_root:
        return Path(os.path.expandvars(tools_root)).expanduser() / root
    return PROJECT_ROOT / "tools" / root


def resolve_artifact_paths(
    manifest: dict,
    inputs: dict[str, Any],
    project: str,
) -> list[Path]:
    """按 manifest.outputs.path_pattern 渲染，检查文件确实存在，返回绝对路径列表。

    - type=file：渲染 + 检查存在 + sandbox 校验（2026-07-18 评审修复：
      实际落盘的产物必须在 allowed_paths 内，越界 → SandboxViolationError。
      主防线在 invoke._validate_output_paths（执行前拦截）；这里是直接调
      executor 的路径（tests / 未来 API）的第二道防线，只校验已存在的文件，
      避免误伤"pattern 越界但从未落盘"的场景。）
    - type=json/text/url：不落盘，跳过（executor 从 stdout 拿）
    - 相对路径基准：VAULT_ROOT（vault 内产物）
    """
    from ..sandbox import assert_path_within, get_sandbox_allowed

    allowed = get_sandbox_allowed(manifest)
    result: list[Path] = []
    for out_spec in manifest.get("outputs") or []:
        if out_spec.get("type") not in ("file",):
            continue
        pat = out_spec.get("path_pattern", "")
        rendered = _render_output_path(
            pat, inputs, project, capability_id=manifest.get("id")
        )
        p = Path(rendered)
        if not p.is_absolute():
            p = VAULT_ROOT / p
        if p.is_file():
            assert_path_within(
                p, allowed, label=f"outputs.{out_spec.get('name', '?')}"
            )
            result.append(p)
    return result


# A3（P10.5）：sandbox.network 强制拦截 —— env 层拦截思路
#
# **有效范围**：
# - `disabled` → 环境变量 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` 指向本地
#   一个必然不存在的端点，`NO_PROXY=""` 清空豁免。这对 `requests` / `urllib` /
#   `httpx` / `aiohttp` 等 respectful 的 HTTP 库有效 —— 请求会 fail-fast。
# - `read_only` / `enabled` → env 层不主动拦截；`read_only` 语义（只 GET）
#   需 proxy 层介入，本 PoC 阶段仅在 audit 记录（未来 P11 独立立项拦 proxy）。
#
# **绕过路径**（明确不覆盖，需 firewall/network namespace 才能防）：
# - direct socket API 调用（`socket.socket`）
# - 编译型二进制里直接 syscall
# - IP 直连绕过 proxy env（如某些 curl/wget flag）
#
# **依据**：capability 注册表规范 §3.2 明标 3 值枚举 + §4 shell 类型默认
# disabled；本 PoC 覆盖 requests/urllib 家族（约占 Python 生态 HTTP 客户端
# 90%+）；剩余 10% 待未来真出问题（如某 capability 用 pycurl）再补 firewall
# 层策略。
#
# **环境变量拦截目标**（依据：Python `urllib.request.getproxies_environment`
# 识别的 6 个标准变量 + 大小写变体；见 CPython Lib/urllib/request.py）。
_NETWORK_BLOCK_ENV = {
    "HTTP_PROXY": "http://127.0.0.1:1",
    "HTTPS_PROXY": "http://127.0.0.1:1",
    "ALL_PROXY": "http://127.0.0.1:1",
    "http_proxy": "http://127.0.0.1:1",
    "https_proxy": "http://127.0.0.1:1",
    "all_proxy": "http://127.0.0.1:1",
    "NO_PROXY": "",
    "no_proxy": "",
}


def apply_network_sandbox(env: dict[str, str], manifest: dict) -> dict[str, str]:
    """A3：按 `manifest.sandbox.network` 修改 env 拦截网络。

    - `disabled`（默认）→ 注入无效 proxy env，让 requests/urllib 类失败
    - `read_only` / `enabled` → env 层不动（仅 audit 记录，见 audit_writer）

    返回**新** dict（不 mutate 传入的 env），caller 直接传给 subprocess。
    """
    sandbox = manifest.get("sandbox") or {}
    # 默认 disabled（依据：规范 §3.2）
    network_level = sandbox.get("network", "disabled")
    new_env = dict(env)
    if network_level == "disabled":
        new_env.update(_NETWORK_BLOCK_ENV)
    return new_env


def error_result(msg: str) -> ExecutorResult:
    """前置错误（脚本缺失 / working_dir 不存在等）的统一 ExecutorResult。"""
    return ExecutorResult(
        exit_code=-2, duration_s=0.0, stdout="", stderr="", error=msg,
    )


def run_capability_subprocess(
    argv: list[str],
    *,
    working_dir: Path,
    manifest: dict,
    inputs: dict[str, Any],
    project: str,
    extra_env: dict[str, str] | None = None,
) -> ExecutorResult:
    """三 executor 共用的 subprocess 执行主体（2026-07-18 评审去重）。

    职责：env 组装（network sandbox → runtime.env）→ subprocess.run(timeout)
    → TimeoutExpired/OSError 归一为 ExecutorResult → rc==0 时收集 artifact。
    executor 侧只负责 argv 前缀差异（sys.executable / PATH 命令 / node_bin）。

    - extra_env：executor 特有的 env（如 python 的 PYTHONIOENCODING），
      在 network sandbox 之前注入、可被 runtime.env 覆盖——与原三份实现的
      叠加顺序一致。
    - shell=False 恒定（安全默认）；**不做**重试，capability 应幂等，
      重试语义留给上层 workflow。
    """
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env = apply_network_sandbox(env, manifest)
    runtime = manifest.get("runtime", {})
    for k, v in (runtime.get("env") or {}).items():
        env[str(k)] = str(v)
    timeout_s = get_timeout_s(manifest)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(  # noqa: S603 — argv 全由 executor 内部构造
            argv,
            cwd=str(working_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            shell=False,
        )
    except subprocess.TimeoutExpired as e:
        return ExecutorResult(
            exit_code=-1,
            duration_s=time.monotonic() - t0,
            stdout=e.stdout or "",
            stderr=e.stderr or "",
            error=f"timeout after {timeout_s}s",
        )
    except OSError as e:
        return ExecutorResult(
            exit_code=-2,
            duration_s=time.monotonic() - t0,
            stdout="",
            stderr="",
            error=f"subprocess 启动失败：{e}",
        )

    duration = time.monotonic() - t0
    rc = proc.returncode
    artifact_paths: list[Path] = []
    error: str | None = None
    if rc == 0:
        artifact_paths = resolve_artifact_paths(manifest, inputs, project)
    else:
        error = f"exit_code={rc}: {proc.stderr.strip()[:500]}"
    return ExecutorResult(
        exit_code=rc,
        duration_s=duration,
        stdout=proc.stdout,
        stderr=proc.stderr,
        artifact_paths=artifact_paths,
        error=error,
    )


def _render_output_path(
    pattern: str,
    inputs: dict[str, Any],
    project: str,
    capability_id: str | None = None,
) -> str:
    """展开 path_pattern 里的占位符。支持 `{input.X}` / `{project}` / `{name}` / `{ts}`（本文件不做 ts）。

    先展开 `{input.X}` 再展开 `{project}` / `{name}`，使默认值里含 `{project}` 的路径输入
    （如 `output_path` 默认 `10-项目/{project}/交付物/scrape.json`）也能正确渲染。
    ts 由 audit_writer 层处理；outputs.path_pattern 里若含 {ts} 说明配置错误，返回原样让上游报错。
    """
    text = pattern
    for k, v in inputs.items():
        text = text.replace("{input." + k + "}", str(v))
    text = text.replace("{project}", project)
    if capability_id and "/" in capability_id:
        text = text.replace("{name}", capability_id.split("/", 1)[1])
    return text
