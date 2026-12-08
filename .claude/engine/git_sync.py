"""
git_sync.py — vault 仓库的 git 工作流封装。

约束（来自 vault README + 项目 memory）：
- 所有 push 必须落到 'agent' 分支，禁止直推 main
- 提交后通过 PR + 手动 Merge 进入 main
- gh CLI 可用时自动开 / 复用 PR；不可用时回退为打印链接由用户手动开

注意：这些函数对 vault 仓（VAULT_ROOT）操作，不影响 agent-workflow 工程仓本身。
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Callable

from .config import PROJECT_ROOT, VAULT_ROOT

_GITHUB_REPO_RE = re.compile(
    r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$",
    re.IGNORECASE,
)


class AgentAuditRejectedError(RuntimeError):
    """远端 origin/agent 提交未通过可信 agent/wiring-audit 核验，隔离拒绝消费。"""


AGENT_BRANCH = "agent"
DEFAULT_BASE = "main"


# ── 内部 helper ──────────────────────────────────────────
def _run(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """对 vault 仓执行 git 命令。"""
    cmd = ["git", "-C", str(VAULT_ROOT), *args]
    return subprocess.run(
        cmd,
        check=check,
        capture_output=capture,
        text=True,
        encoding="utf-8",
    )


def _current_branch() -> str:
    return _run("rev-parse", "--abbrev-ref", "HEAD", capture=True).stdout.strip()


def _has_uncommitted() -> bool:
    out = _run("status", "--porcelain", capture=True).stdout
    return bool(out.strip())


def dirty_paths() -> set[str]:
    """vault 当前所有未提交路径（含 untracked、含改名两端），仓库相对 posix 形式。

    用途见 `changed_since` —— 工作流只提交**它自己动过**的文件，不能把用户手上
    的活一起卷走。

    `-z` + `core.quotepath=false`：vault 路径几乎全是中文，porcelain 默认会把
    非 ASCII 整条路径加引号并做 `\\346\\210\\221` 式八进制转义，直接拿去 `git add`
    是加不上的。`-uall` 让新目录展开到文件级而不是只报一个目录名（否则「用户新建
    的目录里工作流写了一个文件」会整目录进来）。
    """
    out = _run(
        "-c", "core.quotepath=false",
        "status", "--porcelain", "-z", "-uall", capture=True,
    ).stdout
    fields = [f for f in out.split("\0") if f]
    paths: set[str] = set()
    i = 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if len(rec) < 4:
            continue
        xy, path = rec[:2], rec[3:]
        paths.add(path)
        if "R" in xy or "C" in xy:
            # 改名 / 复制：紧跟的下一个字段是**源**路径，两端都得算动过
            if i < len(fields):
                paths.add(fields[i])
                i += 1
    return paths


def changed_since(before: set[str]) -> list[str]:
    """本轮新出现的未提交路径 = 现在脏的 − 跑之前就脏的。

    2026-09-03 收窄 `add -A` 的实现基础。原先 `sync_after_run` 不传 paths →
    `commit_and_push` 走 `add -A`，而 vault 的 `.gitignore` 把工作流的正常产出
    **全部**排除在外（`10-项目/` / `99-临时/` / `00-系统/.runtime-state/` /
    `98-待办/`）—— 也就是说 `add -A` 在正常运行时能扫到的，**只剩用户自己没提交
    的活**，然后以 `agent: <project> — 工作流：…` 的名义提交掉。

    刻意用 porcelain 差集而不是 audit 里的 `outputs`：audit 是带 buffer 的
    （`_BUFFER_FLUSH_THRESHOLD`，靠 atexit 落盘），run_chain 在同进程内读不到本轮
    条目；且 subprocess 模式的角色产出根本不回到 graph state。git 自己的脏路径
    集合是唯一不依赖这两条链路的事实来源。

    **跑之前就脏的一律不碰**，即使本轮也改了它：宁可漏提交也不覆盖用户在编辑的
    文件 —— 漏了用户 `git add` 一下就行，卷走了得从 reflog 捞。
    """
    return sorted(dirty_paths() - before)


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def _gh_authed() -> bool:
    if not _gh_available():
        return False
    return subprocess.run(
        ["gh", "auth", "status"], capture_output=True
    ).returncode == 0


def _origin_url() -> str:
    return _run("remote", "get-url", "origin", capture=True).stdout.strip()


def _parse_github_repo(url: str) -> str | None:
    m = _GITHUB_REPO_RE.search(url.strip())
    return m.group(1) if m else None


def _load_remote_verifier() -> Callable[..., tuple[bool, str]]:
    script = PROJECT_ROOT / "scripts" / "verify_agent_audit.py"
    if not script.is_file():
        raise FileNotFoundError(f"远端审计核验脚本缺失：{script}")
    spec = importlib.util.spec_from_file_location("agent_workflow_verify_agent_audit", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载远端审计核验脚本：{script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.verify_agent_audit


def _verify_agent_sha(
    sha: str,
    *,
    repo: str | None = None,
    verifier: Callable[..., tuple[bool, str]] | None = None,
    label: str | None = None,
) -> str:
    """核验指定 agent SHA 是否通过远端可信审计；未通过抛出 AgentAuditRejectedError。"""
    resolved_repo = repo or _parse_github_repo(_origin_url())
    if not resolved_repo:
        raise AgentAuditRejectedError("缺少 vault GitHub 仓库名（请传 --repo owner/repo 或配置 GitHub origin）")
    fn = verifier or _load_remote_verifier()
    ok, reason = fn(resolved_repo, sha=sha)
    if not ok:
        target = label or AGENT_BRANCH
        raise AgentAuditRejectedError(
            f"隔离未通过审计的 {target} 提交 {sha[:12]}：{reason}"
        )
    return sha


def verify_remote_agent_tip(
    repo: str | None = None,
    *,
    fetch: bool = True,
    verifier: Callable[..., tuple[bool, str]] | None = None,
) -> str:
    """核验 origin/agent 当前精确 SHA 是否通过远端可信审计；未通过抛出 AgentAuditRejectedError。"""
    if fetch:
        _run("fetch", "origin", AGENT_BRANCH)
    remote_sha = _run("rev-parse", f"origin/{AGENT_BRANCH}", capture=True).stdout.strip().lower()
    if not remote_sha:
        raise AgentAuditRejectedError(f"无法解析 origin/{AGENT_BRANCH} 的精确 SHA")
    return _verify_agent_sha(
        remote_sha, repo=repo, verifier=verifier, label=f"origin/{AGENT_BRANCH}",
    )


def pull_verified_agent(
    repo: str | None = None,
    *,
    verifier: Callable[..., tuple[bool, str]] | None = None,
) -> str:
    """受控消费入口：先核验 origin/agent 精确 SHA 通过可信远端审计，再快进本地 agent 分支。"""
    if _has_uncommitted():
        raise RuntimeError("vault 工作区存在未提交改动，拒绝拉取覆盖；请先提交或暂存")
    verified_sha = verify_remote_agent_tip(repo=repo, fetch=True, verifier=verifier)
    branches = _run("branch", "--format=%(refname:short)", capture=True).stdout.split()
    if AGENT_BRANCH not in branches:
        _run("switch", "-c", AGENT_BRANCH, verified_sha)
    else:
        if _current_branch() != AGENT_BRANCH:
            _run("switch", AGENT_BRANCH)
        _run("merge", "--ff-only", verified_sha)
    return verified_sha


# ── 公共 API ─────────────────────────────────────────────
def ensure_on_agent_branch(
    *,
    verify_remote: bool = True,
    verifier: Callable[..., tuple[bool, str]] | None = None,
) -> None:
    """切到 agent 分支；无论已在 agent、切换本地已有 agent 还是首次从 origin/agent 检出，verify_remote=True 时均先核验远端可信审计。"""
    if _current_branch() == AGENT_BRANCH:
        if verify_remote:
            head_sha = _run("rev-parse", "HEAD", capture=True).stdout.strip().lower()
            if not head_sha:
                raise AgentAuditRejectedError(f"无法解析当前 {AGENT_BRANCH} HEAD 的精确 SHA")
            _verify_agent_sha(head_sha, verifier=verifier, label=f"当前 {AGENT_BRANCH}")
        return
    # 已存在的本地分支：切过去前同样核验其 HEAD SHA（防切换消费未审计的本地/陈旧 agent 提交）
    branches = _run("branch", "--format=%(refname:short)", capture=True).stdout.split()
    if AGENT_BRANCH in branches:
        if verify_remote:
            local_sha = _run("rev-parse", AGENT_BRANCH, capture=True).stdout.strip().lower()
            if not local_sha:
                raise AgentAuditRejectedError(f"无法解析本地 {AGENT_BRANCH} 的精确 SHA")
            _verify_agent_sha(local_sha, verifier=verifier, label=f"本地 {AGENT_BRANCH}")
        _run("switch", AGENT_BRANCH)
        return
    # 尝试从 origin/agent 创建（先核验远端审计状态，未通过即隔离）
    _run("fetch", "origin", check=False)
    remote_branches = _run("branch", "-r", "--format=%(refname:short)", capture=True).stdout.split()
    if f"origin/{AGENT_BRANCH}" in remote_branches:
        if verify_remote:
            verified_sha = verify_remote_agent_tip(fetch=False, verifier=verifier)
            _run("switch", "-c", AGENT_BRANCH, verified_sha)
        else:
            _run("switch", "-c", AGENT_BRANCH, f"origin/{AGENT_BRANCH}")
    else:
        # 从当前 main 创建并 push -u
        _run("switch", "-c", AGENT_BRANCH)
        _run("push", "-u", "origin", AGENT_BRANCH)


def commit_and_push(
    message: str,
    paths: Sequence[str | Path],
    *,
    rebase_main: bool = True,
) -> bool:
    """提交并推送到 origin/agent。

    - paths：限定 add 的子路径（vault 相对或绝对均可）。**必填**，空列表 =
      本轮无可提交内容，直接返回 False
    - rebase_main：push 前 fetch & rebase origin/main，避免 agent 持续落后
    返回是否真的产生了新 commit（无变更则返回 False）。

    2026-09-03 去掉 `paths=None → add -A` 那条兜底路径，改为 `None` 直接抛。
    理由与 `AGENT_BRANCH` 常量同源：真正的护栏是让危险动作**在结构上无法表达**，
    而不是靠每个调用方记得传参。实测 `sync_after_run` 就没传（run_chain:183），
    于是每轮工作流都在 `add -A`；而 vault 的 `.gitignore` 排掉了工作流的全部正常
    产出，`add -A` 能扫到的只剩用户自己没提交的活。详见 `changed_since`。
    """
    if paths is None:
        raise ValueError(
            "commit_and_push 必须显式传 paths —— 不再支持 `add -A` 兜底。"
            "本轮改动路径用 git_sync.changed_since(before) 取（before 由跑之前的 "
            "dirty_paths() 快照得到）。"
            "若确实要提交整个工作区，显式传那些路径。"
        )
    if not paths:
        return False

    ensure_on_agent_branch()

    if rebase_main:
        try:
            _run("fetch", "origin")
            _run("rebase", f"origin/{DEFAULT_BASE}")
        except subprocess.CalledProcessError:
            print(
                "⚠️ rebase origin/main 出现冲突，自动回退（保持 agent 当前状态）。"
                "请手动检查："
                f"\n   git -C \"{VAULT_ROOT}\" status"
            )
            _run("rebase", "--abort", check=False)

    # add
    for p in paths:
        _run("add", "--", str(p))

    if not _has_uncommitted() and _run(
        "diff", "--cached", "--quiet", check=False
    ).returncode == 0:
        # 无新变更
        return False

    _run("commit", "-m", message)
    _run("push", "origin", AGENT_BRANCH)
    return True


def open_or_update_pr(title: str, body: str, base: str = DEFAULT_BASE) -> str | None:
    """开/复用 PR：agent → base。

    - gh 已登录：尝试 gh pr edit（已存在则更新），否则 gh pr create
    - gh 不可用：解析 origin URL 拼出 compare 链接，打印给用户
    返回 PR URL 或 compare URL，None 表示完全失败。
    """
    if _gh_authed():
        # 已有 PR 则 edit；否则 create
        existing = subprocess.run(
            ["gh", "pr", "list", "--head", AGENT_BRANCH,
             "--base", base, "--json", "number,url"],
            capture_output=True, text=True, encoding="utf-8",
        )
        import json
        try:
            prs = json.loads(existing.stdout) if existing.returncode == 0 else []
        except json.JSONDecodeError:
            prs = []

        if prs:
            number = prs[0]["number"]
            subprocess.run(
                ["gh", "pr", "edit", str(number),
                 "--title", title, "--body", body],
                check=False,
            )
            return prs[0].get("url")
        else:
            create = subprocess.run(
                ["gh", "pr", "create",
                 "--base", base, "--head", AGENT_BRANCH,
                 "--title", title, "--body", body],
                capture_output=True, text=True, encoding="utf-8",
            )
            if create.returncode == 0:
                return create.stdout.strip()
            print(f"⚠️ gh pr create 失败：{create.stderr}")

    # gh 不可用：返回 compare 链接
    url = _origin_url().rstrip("/").removesuffix(".git")
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url[len("git@github.com:"):]
    if "github.com" in url or "gitee.com" in url:
        compare = f"{url}/compare/{base}...{AGENT_BRANCH}"
        print(f"💡 gh 未安装/未登录。请在浏览器手动开 PR：\n   {compare}")
        return compare
    print("⚠️ 无法识别远端类型，且 gh 不可用。请手动发起 PR。")
    return None


def sync_after_run(
    project: str,
    summary: str,
    *,
    paths: Sequence[str | Path],
) -> str | None:
    """每轮 agent 任务结束后调用。

    流程：切 agent → rebase main → commit 改动 → push → 开/更新 PR。
    返回 PR URL（或 compare URL）；如本轮无变更则返回 None。

    `paths` **必填**（2026-09-03）：调用方负责界定"本轮动了什么"。run_chain 用
    `dirty_paths()` 前后快照差集（见 changed_since）。
    """
    pushed = commit_and_push(
        message=f"agent: {project} — {summary}",
        paths=paths,
    )
    if not pushed:
        print(f"ℹ️ {project} 本轮无可提交改动，跳过 PR。")
        return None

    return open_or_update_pr(
        title=f"agent 工作流产出：{project}",
        body=(
            f"## 概要\n{summary}\n\n"
            f"## 项目\n`{project}`\n\n"
            "本 PR 由编排引擎自动维护：每次 agent 跑出新内容会追加到本 PR，"
            "审阅完成后请手动 Merge。"
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vault 仓受控 git 同步工具")
    sub = parser.add_subparsers(dest="command", required=True)
    p_pull = sub.add_parser(
        "pull-agent",
        help="先核验 origin/agent 精确 SHA 通过远端可信审计，再快进本地 agent 分支",
    )
    p_pull.add_argument("--repo", default=None, help="vault GitHub owner/repo（缺省从 origin 推导）")
    args = parser.parse_args(argv)

    if args.command == "pull-agent":
        try:
            sha = pull_verified_agent(repo=args.repo)
            print(f"✅ 已消费通过远端可信审计的 agent 提交：{sha}")
            return 0
        except (AgentAuditRejectedError, RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
