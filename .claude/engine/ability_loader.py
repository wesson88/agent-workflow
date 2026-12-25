"""
engine/ability_loader.py — 能力加载统一层（架构演进第 4 步 · 2026-07-19）

设计：[[架构演进方向-角色接口化与跨域组合-2026-07-18]] 缺口 4 + 缺口 5（域 adapter）。
背景：四套能力附着机制的加载器碎在 skills/common.py 各自静默降级（filter=None
潜伏一个月的根因之一）。本模块：

1. **上收三个 user 侧加载器**（rule_refs 章节注入 / music genre skill 双路径
   / 通用 skill 双路径）——实现自 skills/common.py 原样迁入，common 保留
   re-export 兼容全部 main.py（append_audit → engine.audit 同款手法，P10.5 A1）
2. **统一装配入口** `assemble_user_context`：role_runner（及后续收编角色）的
   user context 单点组装——rule + skill + 域 adapter，逐机制 hint 汇报
3. **失败必告警**：加载器异常降级 / 全部 unresolved 时除 stderr 外落
   audit.jsonl `ability_load_warn` 事件（filter=None 教训：静默降级不可接受）
4. **域 adapter 自动注入**（缺口 5 第一块，原待办 _inject_domain_adapter）：
   调用方声明 domain → 自动注入 `00-系统/规则/{domain}/{角色}-视角.md`
   （存在才注入；通用角色跨域工作的视角适配）

system 侧机制**不在**本模块：capability_refs 摘要（build_system_prompt 内）
位置语义不同，保持原地。（另一个曾在此列的 skill_refs 已于 2026-08-25 废弃 ——
实测 0/14 生效，见 role_loader._warn_deprecated_skill_refs 的依据段。）

第三方 skill 兼容硬约束（设计文档）：对外来 skill 禁止 fail-closed schema
校验——宽容降级 + 告警不拒载；`extract_core_section` 无"核心约束"章节时
回退全文 + 3000 char 截断（截断策略升级挂待办）。

拍板记录（2026-07-19）：第三方 skill 目录退出 stem 索引（设计项②）**暂缓**
——现有 genre/SE skill 的 wikilink 显式引用全部走 stem，退出索引需迁移全部
引用为完整路径，收益（撞名防护）已被 ingest_check 预检覆盖大半；等 skill-MCP
（Phase C）注册表化显式 id 时一并迁移，避免两次迁移。
"""

from __future__ import annotations

import re
from pathlib import Path
import hashlib
import os
import sys


def _receipt_item(path, payload: str, *, source: str, tier: str, truncated: bool) -> dict:
    return {
        "stem": path.stem,
        "source": source,
        "tier": tier,
        "chars": len(payload),
        "content_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "truncated": truncated,
    }


def _record_skill_block_receipt(role_name: str, block: str, skills: list[dict]) -> None:
    """子进程角色直接调用 skill loader 时，也留下本轮实际注入的摘要。"""
    run_id = os.environ.get("AGENT_RUN_ID")
    if not run_id:
        return
    from .audit import append_audit, utc_now

    append_audit({
        "timestamp": utc_now(), "type": "skill_block_receipt", "run_id": run_id,
        "role": role_name, "skills": list(skills),
        "block_sha256": hashlib.sha256(block.encode("utf-8")).hexdigest(),
        "block_chars": len(block),
    })


def _warn_audit(mechanism: str, role_name: str, detail: str) -> None:
    """失败必告警：stderr 已由调用处打，这里补遥测事件（side channel 不拦主链）。"""
    try:
        from .audit import append_audit, utc_now
        append_audit({
            "timestamp": utc_now(),
            "type": "ability_load_warn",
            "mechanism": mechanism,
            "role": role_name,
            "detail": detail,
        })
    except Exception:
        pass


# ── rule_refs 章节注入（自 skills/common.py 迁入，行为不变）──────────
def load_rule_block(rule_refs: tuple[str, ...] | list[str]) -> tuple[str, str]:
    """按角色 frontmatter `rule_refs` 展开规则章节，拼成可注入 context 的 markdown 块。

    返回 (rule_block, source_hint)：
    - rule_block 形如 ``=== [[产物schema#7. ...]] ===\\n<内容>\\n\\n=== ... ===\\n<内容>``
    - source_hint 给日志用一句话描述（"按章节注入 N/M 段，共 K char" / "rule_refs 空"）
    rule_refs 为空 / 全展开失败时 rule_block 为空字符串，调用方负责回退（如全文件读）。
    """
    from engine.wikilink import expand_wikilinks
    refs = tuple(rule_refs or ())
    if not refs:
        return "", "rule_refs 空"
    refs_text = "\n".join(refs)
    result = expand_wikilinks(
        refs_text,
        filter=lambda wl: True,
        max_chars_per_link=4000,
        total_char_budget=20000,
        on_unresolved="warn",
    )
    parts: list[str] = []
    hit = 0
    for e in result.expansions:
        if e.reason == "ok" and e.content:
            parts.append(f"=== {e.wikilink.raw} ===\n{e.content}")
            hit += 1
    if not parts:
        hint = f"rule_refs 全部展开失败（unresolved={result.unresolved}）"
        _warn_audit("rule_refs", "-", hint)
        return "", hint
    block = "\n\n".join(parts)
    return block, f"按章节注入 {hit}/{len(refs)} 段，共 {result.total_chars} char"


# ── 流派 skill 双路径加载（music 域，自 skills/common.py 迁入）────────
# music skill 命名格式：`{前缀}{数字}-{流派}-{标题}`，前缀 R/M/Ma/V/Ar/C/L/Pr/D
# 之一。filter 在 wl.target 上匹配。**流派名不硬编码** —— 见 _music_genre_names。
import re as _re  # noqa: E402

_MUSIC_SKILL_PREFIXES = "R|M|Ma|V|Ar|C|L|Pr|D"


def _music_domain_root(domain: str = "music"):
    from engine import VAULT_ROOT
    return VAULT_ROOT / "20-知识" / "角色技能" / domain


def _music_genre_names(domain: str = "music") -> tuple[str, ...]:
    """域根 `F-{流派}.md` 派生的流派名，长者优先（正则 alternation 需要）。

    2026-08-26 改为派生。原为硬编码 `(?:R&B|R%26B|民谣|雷鬼)`，而 `F-国风.md`
    与 13 张国风角色技能 2026-06-14 就位后**正则没跟** —— 实测 100 张 music
    技能里 14 张不匹配，其中 13 张全是国风（覆盖 9 个角色里的 7 个）。后果是
    上游显式点名 `[[Ar1-国风-子流派演化谱系]]` 会被 filter 静默丢掉，只能回落
    keyword 竞争、拿 pointer 而非 full 载荷。派生之后「往域根加一份 primitive」
    即自动带上该流派，不必再改引擎（封闭形式，见 CLAUDE.md 约定）。

    不加缓存：每次一个小目录 glob，相对同一次调用里的多次文件读盘可忽略；
    而缓存会让「刚加的 F-* 本进程内不生效」变成一种新的静默失效。
    """
    names: set[str] = set()
    try:
        for p in _music_domain_root(domain).glob("F-*.md"):
            if p.name.startswith("."):
                continue
            genre = p.stem[2:]
            if not genre:
                continue
            names.add(genre)
            if "&" in genre:
                # Obsidian 在部分场景把 `&` 写成 `%26`（原硬编码里的 R%26B 即此）
                names.add(genre.replace("&", "%26"))
    except OSError:
        pass
    return tuple(sorted(names, key=len, reverse=True))


def _music_skill_re(domain: str = "music"):
    """`{前缀}{数字}-{流派}-` 匹配器。域根无 primitive → None。

    返回 None 时调用方应**跳过 wikilink 路径**而不是放行全部：music 通道的
    命名过滤语义是「只认本域命名规范的技能」，放行全部会把 se 域的 skill
    也拽进来（`load_skill_block` 才是那个"不过滤"的通道）。
    """
    genres = _music_genre_names(domain)
    if not genres:
        return None
    alt = "|".join(_re.escape(g) for g in genres)
    return _re.compile(rf"(?:^|/)({_MUSIC_SKILL_PREFIXES})\d+-(?:{alt})-")


def _normalize_genre(name: str) -> str:
    """`R%26B` → `R&B`。域根派生会同时给出两种写法，比较前先归一。"""
    return name.replace("%26", "&")


def _skill_genre(stem: str, domain: str = "music") -> str | None:
    """从技能文件名取流派段；不合本域命名规范 → None。

    返回 None 的一律**不参与流派闸门**（fail-open）。闸门是为了拦掉"明显不是
    这个流派的"，把"看不懂名字的"一起拦掉会造出新的静默失效。
    """
    genres = _music_genre_names(domain)
    if not genres:
        return None
    alt = "|".join(_re.escape(g) for g in genres)
    m = _re.match(rf"(?:{_MUSIC_SKILL_PREFIXES})\d+-({alt})-", stem)
    return _normalize_genre(m.group(1)) if m else None


def active_genres(
    task_text: str, upstream_text: str = "", domain: str = "music",
) -> tuple[frozenset[str], str]:
    """本轮项目**声明或命中**的流派集合。返回 (集合, 判定说明)。

    空集 = 判不出流派，调用方**不设闸**（fail-open）。

    三条证据取**并集**，与 `load_genre_primitive_block` 的「显式 ∪ keyword」一致：
      ① 上游写的 `[[F-{流派}]]`（简报 §3 primitive_refs）
      ② 上游点名的技能自带的流派段（`[[D1-国风-三条工程铁律与鉴别法]]`）
      ③ primitive 的 `trigger.keywords` 命中

    **②③ 不能省，① 也不能一票定音**。2026-09-03 差点漏掉的反例：`湖向` 是
    R&B + 国风，但 vision 的 primitive_refs 只写了 `[[F-R&B]]`，国风那半边是
    以 `[[D1-国风-…]]` / 技能名的形式点的。若按「有显式就只认显式」，
    这个项目的**全部国风技能会被闸门挡掉** —— 那正是本轮在修的那类静默失效，
    不能在修它的代码里造一个新的。

    与 `load_genre_primitive_block` 的两条路径同源，但刻意**不按 consumed_by
    收窄**：「这个项目是什么流派」是项目级事实，与哪个角色在跑无关。
    混音师 / 母带工程师 / 录音师 都不在任何 primitive 的 consumed_by 名单里
    （PRD §11.4 只让决策层三角色读 primitive），而实测污染最重的恰恰是它们
    ——嘻哈任务下混音师命中 27/29 张、其中 R&B 6 + 民谣 6 + 雷鬼 6。

    ## 为什么把流派判定收到 5 份 primitive 上

    2026-09-03 实测：嘻哈任务在混词场景下命中 110/123 张技能，其中 87 张是错
    流派。根因不是机制坏了（域外「报税软件」对照组 0/123），是 123 张技能各自
    的 `trigger.keywords` 用了裸泛词 —— `Soul` 33 张 / `Folk` 29 / `Roots` 25 /
    `dub` 25 各自声明。要靠收紧 keyword 解决，得改 123 个文件、112 处。

    改成闸门之后职责分开了：
      - **是不是这个流派** —— 只由 5 份 `F-*.md` 的 `trigger.keywords` 决定
      - **这个流派内选哪张** —— 才由技能自己的 keyword 决定
    单点控制从 123 个文件收到 5 个。实测 primitive 侧的词本来就干净得多：
    F-雷鬼 只声明 `Roots Reggae` / `roots reggae`，**没有**裸 `Roots`，
    所以「roots 感的采样」这句在闸门下直接不再召回雷鬼的 25 张。

    仍未解决**否定语境**（「不要 dub」照样命中 `dub`）—— 那是纯子串匹配的固有
    缺陷，与本闸门正交，见 MAX_CHARS_PER_PRIMITIVE 注释里的湖向 / 纸飞机实测。
    """
    from engine import score_skill
    from engine.skill_trigger import _keyword_df
    from engine.wikilink import parse_wikilinks

    prims = _primitive_files(domain)
    if not prims:
        return frozenset(), f"域根无 F-*.md：{_music_domain_root(domain)}"

    by_stem = {p.stem: p for p in prims}
    haystack = (task_text or "") + "\n" + (upstream_text or "")

    # ① 显式 [[F-{流派}]]   ② 点名技能自带的流派段
    from_prim: set[str] = set()
    from_skill: set[str] = set()
    for wl in parse_wikilinks(haystack):
        target = wl.target.rsplit("/", 1)[-1].split("#", 1)[0].strip()
        if target in by_stem:
            from_prim.add(by_stem[target].stem[2:])
            continue
        g = _skill_genre(target, domain)
        if g:
            from_skill.add(g)

    # ③ primitive 的 trigger.keywords 命中。整词匹配：流派名互为前缀很常见
    # （reggae ⊂ reggaeton、ska ⊂ skate），闸门判的是「是不是这个流派」，
    # 子串命中就是判错流派。技能自己的 keyword 不受影响（见 _kw_hit）。
    df = _keyword_df(prims)
    from_kw = {
        p.stem[2:]
        for p in prims
        if score_skill(
            p, task_text, upstream_text, None, keyword_df=df, whole_word=True,
        ).matched
    }

    parts = []
    if from_prim:
        parts.append(f"primitive_refs {sorted(_normalize_genre(g) for g in from_prim)}")
    if from_skill:
        parts.append(f"点名技能 {sorted(from_skill)}")
    if from_kw:
        parts.append(f"keyword {sorted(_normalize_genre(g) for g in from_kw)}")
    if not parts:
        return frozenset(), "无 primitive_refs / 无点名技能 / 无流派 keyword 命中 → 不设闸"

    got = frozenset(
        _normalize_genre(g) for g in (from_prim | from_skill | from_kw)
    )
    return got, " ∪ ".join(parts)


def _wanted_music_skill(wl, skill_re, role_dir) -> bool:
    """wikilink 是否值得展开：命名正则 ∧ 落在本角色目录。

    2026-08-27 把「本角色目录」从**展开后过滤**挪进 filter。原先 filter 只判正则，
    `e.path.parent != role_dir` 在 expand_wikilinks 返回之后才做 —— 而
    `total_char_budget=12_000` 是在 expand_wikilinks **内部**扣的。结果是别的角色
    的技能先被读出来记到账上，再被丢掉。

    实测 `纸飞机` / 编曲（总监在 vision + 指令里点了 7 张编曲技能）：
      11046 char 预算里 6905（63%）花在读完就丢的别角色技能上
        —— D1-民谣 1197 / D2-民谣 1889 / D1-R&B 3051（音乐总监）+ Ma1-民谣 1136（母带）
      点名的 7 张里只有 2 张拿到完整细则，5 张 reason=budget 拿 0 字符
    挪进 filter 后这 6905 char 让给本角色自己的技能。

    只判文件是否存在、不走 resolve_target：stem 唯一性由 DuplicateStemError 兜底，
    这里要的就是「本目录有没有这张」，跨目录同名不该借道进来。
    """
    if not skill_re.search(wl.target):
        return False
    stem = wl.target.rsplit("/", 1)[-1].split("#", 1)[0].strip()
    if not stem:
        return False
    try:
        return (role_dir / f"{stem}.md").is_file()
    except OSError:
        return False


def load_genre_skill_block(
    role_name: str,
    task_text: str,
    upstream_text: str = "",
    domain: str = "music",
    *,
    receipt: list[dict] | None = None,
) -> tuple[str, str]:
    """双路径加载：wikilink 显式 ∪ keyword 触发，按 stem 去重 union。

    vault 路径：`20-知识/角色技能/{domain}/{role_name}/`。
    路径 1（wikilink 显式）按 music 命名正则过滤 + 只保留本角色目录命中；
    路径 2（keyword 兜底）discover_role_skills 按 frontmatter.trigger。
    目录不存在 / 双路径均空 → ("", 原因)，调用方负责跳过。
    """
    from engine import (
        VAULT_ROOT, discover_role_skills_scored, render_triggered_block,
        expand_wikilinks, extract_full_payload,
    )
    from engine.obsidian_io import split_frontmatter

    if receipt is None:
        receipt = []

    role_dir = VAULT_ROOT / "20-知识" / "角色技能" / domain / role_name
    if not role_dir.is_dir():
        _record_skill_block_receipt(role_name, "", receipt)
        return "", f"skill 目录不存在：{role_dir}"

    wikilink_parts: list[str] = []
    wikilink_loaded: list[str] = []
    wikilink_unresolved: list[str] = []
    haystack = (task_text or "") + "\n" + (upstream_text or "")
    skill_re = _music_skill_re(domain)
    if skill_re is None:
        msg = (f"域根 {_music_domain_root(domain)} 无 F-*.md，无法派生流派名 → "
               f"wikilink 路径本轮跳过（仅走 keyword）")
        print(f"[load_genre_skill_block:{role_name}] ⚠️ {msg}。", file=sys.stderr)
        _warn_audit("genre_skill_wikilink", role_name, msg)
    if haystack.strip() and skill_re is not None:
        try:
            result = expand_wikilinks(
                haystack,
                filter=lambda wl: _wanted_music_skill(wl, skill_re, role_dir),
                max_chars_per_link=3000,
                total_char_budget=12_000,
                max_depth=0,
                on_unresolved="warn",
            )
            for e in result.expansions:
                if e.reason != "ok" or not e.content or not e.path:
                    continue
                try:
                    # 冗余护栏：filter 已按 role_dir 收过，这里只防
                    # resolve_target 把同名 stem 解析到别处去。
                    if e.path.parent != role_dir:
                        continue
                except Exception:
                    continue
                raw = e.path.read_text(encoding="utf-8")
                _, body = split_frontmatter(raw)
                # 2026-08-17：wikilink 显式点名 = 最强相关度信号 → 完整载荷。
                # 见 load_skill_block 同位注释。
                core = extract_full_payload(body).strip()
                was_truncated = len(core) > 3000
                if len(core) > 3000:
                    core = core[:3000] + (
                        f"\n\n…（截断：原文 {len(core)} 字符，本次取前 3000）"
                    )
                wikilink_parts.append(
                    f"=== Skill (wikilink:[[{e.wikilink.target}]] · full) ===\n{core}"
                )
                wikilink_loaded.append(e.path.stem)
                if receipt is not None:
                    receipt.append(_receipt_item(e.path, core, source="wikilink", tier="full", truncated=was_truncated))
            wikilink_unresolved = list(result.unresolved)
        except Exception as exc:
            msg = f"wikilink 展开失败（{type(exc).__name__}: {exc}），仅走 keyword 路径"
            print(f"[load_genre_skill_block:{role_name}] ⚠️ {msg}。", file=sys.stderr)
            _warn_audit("genre_skill_wikilink", role_name, msg)

    # scored 版保留相关度明细（改造前的 2-tuple 会在去重这步丢掉排序信息）。
    _scored = discover_role_skills_scored(role_dir, task_text, upstream_text)
    _loaded = set(wikilink_loaded)
    dedup_hits = [m for m in _scored if m.path.stem not in _loaded]

    # ── 流派互斥闸门（2026-09-03）─────────────────────────────────
    # 只闸 keyword 路径，**不闸 wikilink**：上游显式写了 `[[Ar1-民谣-…]]` 就是
    # 直接指令，「显式 > 隐式」是本模块既定原则（见 skill_trigger docstring）。
    # 流派判定见 active_genres —— 收到 5 份 primitive 上，123 张技能的 keyword
    # 只负责「流派内选哪张」。
    genres, gate_reason = active_genres(task_text, upstream_text, domain)
    gate_note = ""
    if genres:
        kept, blocked = [], []
        for m in dedup_hits:
            g = _skill_genre(m.path.stem, domain)
            (kept if (g is None or g in genres) else blocked).append(m)
        if blocked:
            by_genre: dict[str, int] = {}
            for m in blocked:
                g = _skill_genre(m.path.stem, domain) or "?"
                by_genre[g] = by_genre.get(g, 0) + 1
            msg = (f"流派闸门（{gate_reason}）挡下 {len(blocked)} 张非本项目流派的"
                   f"技能：{by_genre}。被挡的不进 prompt、也不占预算。"
                   f"若其中有本项目真需要的，在上游产物里写 `[[技能名]]` 显式点名"
                   f"（wikilink 路径不受闸门约束），或把该流派写进简报 §3 "
                   f"`primitive_refs`")
            print(f"[load_genre_skill_block:{role_name}] ℹ️ {msg}", file=sys.stderr)
            _warn_audit("genre_skill_gate", role_name, msg)
            gate_note = f"gated={len(blocked)}"
        dedup_hits = kept

    keyword_block, keyword_loaded = render_triggered_block(dedup_hits, receipt=receipt)
    if domain == "music" and not wikilink_loaded:
        if not keyword_loaded:
            genre_desc = str(sorted(genres)) if genres else "未识别"
            msg = (
                f"未收到显式技能链接，且 keyword 未命中任何技能"
                f"（流派：{genre_desc}）。请核对简报 §3 primitive_refs 与上游 vision/指令是否点名所需技能"
            )
            print(f"[load_genre_skill_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_skill_missing", role_name, msg)
        elif genres:
            msg = (
                f"未收到显式技能链接；本轮靠 keyword 装载 {len(keyword_loaded)} 张技能"
                f"（流派：{sorted(genres)}）。请核对上游 vision/指令是否点名本角色所需技能"
            )
            print(f"[load_genre_skill_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_skill_fallback", role_name, msg)
    keyword_body = ""
    if keyword_block:
        idx = keyword_block.find("=== Skill")
        keyword_body = keyword_block[idx:].rstrip() if idx >= 0 else keyword_block.strip()

    if not wikilink_parts and not keyword_body:
        hint = "双路径均空"
        if gate_note:
            # 别把「被闸门挡光了」报成「本来就没命中」—— 两种完全不同的处置。
            hint += f"（{gate_note}：keyword 命中的全是非本项目流派，{gate_reason}）"
        if wikilink_unresolved:
            hint += f"（wikilink unresolved={wikilink_unresolved}）"
        _record_skill_block_receipt(role_name, "", receipt)
        return "", hint

    sections: list[str] = []
    if wikilink_parts:
        sections.append("\n\n".join(wikilink_parts))
    if keyword_body:
        sections.append(keyword_body)

    block = (
        "\n\n## 引用 / 自动触发技能（wikilink ∪ keyword）\n\n"
        + "\n\n".join(sections)
        + "\n"
    )
    hint_parts = [
        f"wikilink={len(wikilink_loaded)}",
        f"keyword={len(keyword_loaded)}",
        f"union={len(wikilink_loaded) + len(keyword_loaded)}",
    ]
    if wikilink_unresolved:
        hint_parts.append(f"unresolved={len(wikilink_unresolved)}")
    if gate_note:
        hint_parts.append(gate_note)
    _record_skill_block_receipt(role_name, block, receipt)
    return block, " / ".join(hint_parts)


# ── 流派 primitive 独立通道（music 域 · 2026-08-26）─────────────────────
#
# ## 为什么是独立通道而不是塞进 load_genre_skill_block
#
# primitive（`F-{流派}.md`）与角色技能（`{前缀}{数字}-{流派}-{标题}.md`）是两种
# 东西：前者是**流派 idiom 卡 + 该流派全部角色技能的真实索引**，后者是工程细则。
# 让它们抢同一个 `total_char_budget=12_000`，实测代价是 34 次 full→pointer 降级
# （2026-08-26 量 9 角色全开）／ 7 次（限定 PRD §11.4 的 3 角色范围）。每份
# primitive 4500-6772 char，两份就吃掉那个预算的一半以上 —— 挤掉的正是本项目
# 真正需要的角色技能。故本通道自带配额，与角色技能通道互不侵占。
#
# ## 为什么之前一份都进不了 prompt
#
# 设计意图见 [[音乐制作域-Phase1-PRD]] §11.4：简报 §3 配比 → keyword 命中 →
# 只加载点到的那几个 primitive → 角色读 idiom 按配比组装。但四份 primitive 都在
# `20-知识/角色技能/music/` **域根**，而三条路全堵：
#   ① keyword：`discover_role_skills_scored(role_dir)` 只扫 `{域}/{角色}/`，不扫域根
#   ② wikilink 正则：`F-民谣` 无数字、`F` 不在前缀表（已由 _music_skill_re 分离修）
#   ③ wikilink 目录：`if e.path.parent != role_dir: continue`
# 成因有据：`角色-制作人.md` v0.3.0（2026-07-11）「拆 rule_refs 里 3 条 F-* 硬编码，
# 流派 skill 全部改走 skill_trigger keyword 通道」—— 那次迁移拆掉了能用的通道，
# 换上一条对这个文件位置无效的通道，且无任何告警。典型「沉默失效」。
#
# 连带后果：primitive 的索引节明写「音乐总监 / 制作人派活时**只能从本表中挑
# skill wikilink 写入指令文档，禁止编造文件名**」—— 这句约束一直没到过总监手上。
# 实测 `成为父亲那年` 7 份指令 0 条技能点名，全链退化成 keyword 猜。

# 配额依据（2026-09-03 实测**五份** primitive 的「必需三块」体量，去重后）：
#   F-嘻哈 7009 ／ F-R&B 6771 ／ F-国风 6418 ／ F-雷鬼 5245 ／ F-民谣 3715
#   单份最大 7009 → 上限 8000（+14% 余量）
#   两份最坏 7009+6771=13780 → 总额 14000（余量仅 220 char，见下方 ⚠️）
#
# 上限 2026-09-03 从 7000 抬到 8000。原依据是 2026-08-26 的四份实测
# （最大 6772 → 7000，注释里写「+3.4% 余量，够容纳同量级的新流派」）——
# **第五份就越了**：`F-嘻哈` 补回 fusion 节后必需三块 7009 char，越限 9 char，
# 触发截断且切在表格行中间（丢 `分段交替触发 |`）。8000 是按五份实测最大值
# 重新定的，不是拍脑袋放大；`+14%` 这个余量比原来的 +3.4% 实在。
#
# ⚠️ **TOTAL_PRIMITIVE_BUDGET 刻意不跟着抬**（理由见下段耦合说明）。代价是
# 两份最坏 13780 只剩 220 char 余量 —— 下一份 primitive 若也在 7000 量级，
# 「两份都是大份」的组合就会触发越额丢弃。届时正解仍是简报 §3 写
# `primitive_refs` 显式点名，不是把总额调大。
# 实测 7 个走流程项目**全是 1-2 流派**；≥3 流派简报 schema 另有附加要求，
# 三份最坏 18435 会越额 → 告警并截，不静默。
# （对比：render_triggered_block 那三个预算参数的 docstring 自陈「拍脑袋初值，
#   无有效依据」。这里的两个数有实测来源，不要在后续改动中把它们混为一谈。）
#
# ⚠️ **调大 TOTAL_PRIMITIVE_BUDGET 会降低召回精度** —— 这是个真实耦合，不是巧合：
# 2026-08-26 实测 18 个（项目 × 消费角色）组合，注入结果 18/18 等于简报声明的流派，
# 但拆开看只有 **14 个是 keyword 召回本身就准**，另 **4 个（湖向 作曲/编曲、
# 纸飞机 作曲/编曲）是召回多了一份、恰好被本额度砍掉**。根因是上游产物用
# **否定语境**提到别的流派名，而 keyword 是纯子串匹配、读不出「不要这个」：
#   湖向（R&B+国风）vision 的「反锚点（明确避开）」写「❌ 一类 city folk 抒情（民谣骨架，
#     不是我们要的 R&B groove）」→ 命中 `folk` / `民谣` → 召回 F-民谣
#   纸飞机（民谣+R&B）黑名单表格写「Dub 风格延时 | 儿歌要近距亲密感」→ 命中 `Dub`
#     → 召回 F-雷鬼
# 那 4 例里错流派的 rank_key 恰好低于真流派，所以被砍的是错的那份。**这不保证**：
# 若某轮上游把错流派提得更密，它就会排到前面、把真流派挤掉。
# 想要确定性，正解是在简报 §3 写 `primitive_refs` 显式点名（走 wikilink 路径，
# 不参与 keyword 竞争），**不是**把额度调大。
MAX_CHARS_PER_PRIMITIVE = 8000
TOTAL_PRIMITIVE_BUDGET = 16_000      # = 2 × 单份上限，见下方 MAX_PRIMITIVES_PER_RUN

# 一轮最多注入几份 primitive。**这两条是"几个流派算过多"的显式表达**。
#
# 2026-09-03 拆成显式 / keyword 两档，依据 [[01-流派词汇体系]]：
#   §12.4 rule 1「fusion 最多 3 流派；3+ 必失焦」→ 上限 3
#   §11「流派叠加过多…最多 2 个 fusion」→ 同一份文档里这两条本来对不上，
#        用户 2026-09-03 拍板取 3，§11 已同步改。
# 但**只有显式点名的才配拿到第 3 个名额**，与本模块通篇的「显式 > 隐式」一致：
#   - `primitive_refs: [[F-xxx]]` 是用户写下来的，零猜测 → 放到 3
#   - keyword 兜底是纯子串匹配、读不出否定语境 → 仍收在 2
# 实测差别就在这：`纸飞机`（民谣+R&B）黑名单表格写「Dub 风格延时」→ 命中
# `Dub` → 召回 F-雷鬼；`凌晨四点` 同型。两处都走 keyword，收在 2 就挡住了。
# 若真是三流派项目，在简报 §3 写 `primitive_refs` 三条即可 —— 这也顺带把
# 「三流派」变成一件必须显式声明的事，而不是 keyword 猜出来的。
#
# 2026-09-03 从字符预算里拆出来。此前没有这个常量，"最多两份"是
# `TOTAL_PRIMITIVE_BUDGET = 14000` **顺带实现**的 —— 两份最坏 13191 塞得下、
# 第三份必然越额。这是个巧合机制：它随任何一份 primitive 变胖 / 阈值变动而失效，
# 且日志里报的是"额度用尽"，读起来像资源不够，实际拦的是语义问题。
#
# 拆开的直接诱因：单份上限抬到 8000 后，总额若仍是 14000，两份 8000 的
# primitive 就塞不下（现状 7009+6771=13780 只剩 220 char 余量，任何一份再长
# 一点就触发误丢）。总额跟着抬到 16000 消掉这个坑，而"不要第三个"由本常量接管。
#
# 实测（2026-09-03，6 个真项目 × 3 消费角色）：只抬总额到 16000 而不加本常量，
# `纸飞机` 与 `凌晨四点` 会各自多注入 F-雷鬼 5245 char —— 两处都是**否定语境**
# 召回的（纸飞机黑名单表格写「Dub 风格延时 | 儿歌要近距亲密感」→ 命中 `Dub`），
# 而 14000 那个巧合是当时唯一在拦它的东西。加上本常量后 6/6 项目与抬阈值前一致。
#
# 依据：实测 7 个走流程项目全是 1-2 流派；≥3 流派简报 schema 另有附加要求。
# 真需要三份时正解是简报 §3 写 `primitive_refs` 显式点名（走 wikilink 路径、
# 排在 keyword 之前），而不是调大本常量。
#
# ⚠️ 上限 3 与 TOTAL_PRIMITIVE_BUDGET=16000 是**两道独立的闸**：显式点名三份
# 大卡（实测最坏 7009+6771+5245=19025）仍会被字符预算砍掉第三份并告警。
# 那是有意的 —— 名额放开不等于载荷放开。真撞上了就精简 primitive，不是调总额。
MAX_PRIMITIVES_PER_RUN = 3            # 含显式点名；总名额
MAX_KEYWORD_PRIMITIVES_PER_RUN = 2    # 其中 keyword 兜底最多占几个

# 「必需三块」的章节标题关键词。**按标题子串匹配、不按编号**：五份 primitive
# 编号风格不一（F-R&B/F-国风 用汉字「一、二、」，F-民谣/F-雷鬼/F-嘻哈 用「1. 2.」），
# 且 F-国风 在中间插了「子流派演化与年代」使后续编号整体偏移。
#
# **匹配大小写不敏感**（2026-09-03）。原为大小写敏感 `in`，而 `F-嘻哈.md`
# 2026-09-03 就位时把第 9 节写成「9. **F**usion 友好度与配比红线」—— 另四份都是
# 小写 `fusion 友好度`。实测五份里只有 F-嘻哈 选中 6 节（另四份 7 节），少的正是
# fusion，载荷 6501 char 不含任何配比信息。而嘻哈恰是最常做 fusion 的流派
# （Trap-Soul / Lo-Fi / 国风说唱），`Ar4-嘻哈-Fusion配比` 那张技能的上游依据就在
# 这一节，总监 / 作曲 / 编曲 三个决策角色全拿不到。
# 该节标题里的「配比红线」也不等于 idiom 键「流派红线」，两条都落空 → 全静默。
# 改判据而不是改那一行标题：下一份 primitive 还会踩同一个坑，而「加一份 F-* 就
# 自动生效、不必改引擎」是本通道的既定封闭形式（见 _music_genre_names）。
_PRIMITIVE_IDIOM_KEYS = ("节奏型", "标志性配器", "调性", "主题", "流派红线")
_PRIMITIVE_FUSION_KEY = "fusion 友好度"
_PRIMITIVE_INDEX_KEY = "工程参考 skill"
# schema 要求的全部七块。缺任一块 → 告警（不跳过：残缺也比不注入强，但不能静默）。
# 大小写不敏感只解决了"写错大小写"，解决不了"整节没写 / 标题改了别的词"——
# 后者只能靠告警暴露，否则又是一次「看起来在工作，实际没有」。
_PRIMITIVE_REQUIRED_KEYS = (
    *_PRIMITIVE_IDIOM_KEYS, _PRIMITIVE_FUSION_KEY, _PRIMITIVE_INDEX_KEY,
)


def _title_has(title: str, key: str) -> bool:
    """章节标题是否含 key，**大小写不敏感**。中文键不受影响（`.lower()` 是恒等）。"""
    return key.lower() in title.lower()
# 索引节去重的偏好标记：F-民谣 / F-雷鬼 各有**两个**「工程参考 skill」节
# （旧版只有一句「详见各角色 skill」／新版带「下游消费规则」硬约束）。取新版。
_PRIMITIVE_INDEX_PREFER = "下游消费规则"

# 刻意不取的章节：经典参考 / 子流派演化与年代 / 与 PRD 体系的关系。
# 前两者是意境对齐素材（角色技能里已有更具体的），后者是维护者视角。
# 不取整份也**不按前缀截断**：primitive 把索引节排在最后（F-R&B 在第八节），
# 整份截到 7000 正好把它切掉 —— 而那节是总监挑技能写 wikilink 的唯一依据。


def _primitive_files(domain: str = "music") -> list:
    """域根 `F-*.md`，**非递归**（不进角色子目录）。"""
    root = _music_domain_root(domain)
    if not root.is_dir():
        return []
    return sorted(
        p for p in root.glob("F-*.md")
        if not p.name.startswith(".") and not p.name.startswith("_")
    )


def _h2_sections(text: str) -> list[tuple[str, str]]:
    """按 h2 切段，返回 [(标题, 含标题的整段)]。**围栏内的标题不切**。

    复用 `iter_lines_with_fence_state` —— 2026-08-16 那次「章节抽取无围栏感知」
    实测让音乐域契约注入丢 79%，同一个坑不踩第二次。
    （实查四份 primitive 当前围栏内 0 处 h2，但 primitive 是要长期手写维护的
      文档，加围栏示例是迟早的事，不靠"现在没有"来保证。）
    """
    from engine.wikilink import iter_lines_with_fence_state
    lines = text.splitlines(keepends=True)
    out: list[tuple[str, str]] = []
    title: str | None = None
    buf: list[str] = []
    for line, in_fence in iter_lines_with_fence_state(lines):
        if not in_fence and line.startswith("## "):
            if title is not None:
                out.append((title, "".join(buf)))
            title = line[3:].strip()
            buf = [line]
        elif title is not None:
            buf.append(line)
    if title is not None:
        out.append((title, "".join(buf)))
    return out


def _select_primitive_payload(
    text: str, max_chars: int = MAX_CHARS_PER_PRIMITIVE,
) -> tuple[str, list[str], bool, list[str]]:
    """取 primitive 的「必需三块」：idiom 五节 + fusion 友好度 + 工程参考 skill 索引。

    返回 (payload, 命中的章节标题, 是否截断, **未命中的 schema 键**)。
    一节都没命中 → ("", [], False, 全部键)，调用方告警并跳过 —— 一份连 idiom 都
    抽不出的 primitive 说明章节结构已偏离 [[流派primitive-schema]]，注入残片比不
    注入更误导（角色会以为自己拿到了 idiom）。

    第四个返回值是 2026-09-03 加的：部分命中（如 F-嘻哈 少一个 fusion）原先与
    全部命中**返回值完全相同**，调用方无从区分，于是少一节这件事一路静默到底。

    **索引节受保护，永不被截**：它在文档里排在最后（F-R&B 在第八节），而截断
    是取前 N 字符 —— 若不单独保住，`max_chars` 一收紧就正好把它切掉。而它是
    整条下游链的起点：节内明写「只能从本表中挑 skill wikilink，禁止编造文件名」，
    总监靠它派活、制作人靠它扇出、下游角色靠由此产生的 wikilink 拿 full 载荷。
    索引节本身体量有界（实测 690-1855 char），保它不会挤走多少 idiom。
    """
    secs = _h2_sections(text)
    if not secs:
        return "", [], False, list(_PRIMITIVE_REQUIRED_KEYS)

    body_parts: list[tuple[str, str]] = []
    hit_keys: set[str] = set()
    for title, body in secs:
        keys = [k for k in _PRIMITIVE_IDIOM_KEYS if _title_has(title, k)]
        if _title_has(title, _PRIMITIVE_FUSION_KEY):
            keys.append(_PRIMITIVE_FUSION_KEY)
        if keys:
            hit_keys.update(keys)
            body_parts.append((title, body))

    # 索引节可能有多个（F-民谣 / F-雷鬼 各有旧版 + 带「下游消费规则」的新版）
    idx_cands = [(t, b) for t, b in secs if _title_has(t, _PRIMITIVE_INDEX_KEY)]
    index_sec: tuple[str, str] | None = None
    if idx_cands:
        index_sec = next(
            (x for x in idx_cands if _PRIMITIVE_INDEX_PREFER in x[1]), idx_cands[-1],
        )
        hit_keys.add(_PRIMITIVE_INDEX_KEY)

    missing = [k for k in _PRIMITIVE_REQUIRED_KEYS if k not in hit_keys]

    if not body_parts and index_sec is None:
        return "", [], False, missing

    index_text = index_sec[1].rstrip() if index_sec else ""
    body_text = "\n".join(b.rstrip() for _, b in body_parts)

    truncated = False
    room = max_chars - len(index_text)
    if room < 0:
        # 索引节本身就超上限：保它、丢 body（宁可只给索引也不给半份 idiom）
        body_text, truncated = "", True
    elif len(body_text) > room:
        body_text = body_text[:room] + (
            f"\n\n…（截断：idiom / fusion 段原 {len(body_text)} 字符，"
            f"本次取前 {room}；索引节受保护未截）")
        truncated = True

    payload = "\n".join(x for x in (body_text, index_text) if x)
    titles = [t for t, _ in body_parts] + ([index_sec[0]] if index_sec else [])
    return payload, titles, truncated, missing


def _primitive_consumers(path) -> tuple[tuple[str, ...], str]:
    """读 primitive 的 `consumed_by`。返回 (消费角色, 问题描述)。

    字段缺失 → 返回 ((), 原因)：**fail-closed 但必告警**。范围收窄是本通道的
    要点（PRD §11.4 只让 音乐总监 / 作曲 / 编曲 读 primitive），所以不能"缺失
    即全放"；但静默跳过会让新加的 primitive 永远不生效 —— 那正是本次要修的
    病，不能在修它的代码里复制一份。
    """
    from engine.obsidian_io import split_frontmatter
    try:
        fm, _ = split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError as e:
        return (), f"读取失败：{e}"
    if not isinstance(fm, dict):
        return (), "无 frontmatter"
    raw = fm.get("consumed_by")
    if raw is None:
        return (), "未声明 consumed_by（本通道 fail-closed：不声明即不注入）"
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return (), f"consumed_by 类型非法（{type(raw).__name__}）"
    names = tuple(str(x).strip() for x in raw if str(x).strip())
    if not names:
        return (), "consumed_by 为空列表"
    return names, ""


def load_genre_primitive_block(
    role_name: str,
    task_text: str,
    upstream_text: str = "",
    domain: str = "music",
) -> tuple[str, str]:
    """流派 primitive 双路径加载，**独立预算**。返回 (block, hint)。

    - 路径 1（显式）：上游文本里的 `[[F-{流派}]]`（简报 §3 `primitive_refs` 字段）
      —— 用户点名要哪几个流派，就只加载那几个，零猜测
    - 路径 2（兜底）：`trigger.keywords` 命中简报里的流派名 / 子流派名 / 代表艺人
      —— 实测音乐总监侧 7/7 恰好等于简报声明的流派（作曲/编曲 7/11，多召回来自
      上游产物里提到的其他流派名）

    **两条路径互斥，不叠加**（2026-09-06 修）：路径 1 非空 → 路径 2 完全不跑。
    这是让实现兑现上面那句「零猜测」——此前是叠加的，点名了照样被 keyword 带进
    别的流派。fusion 不受影响：primitive_refs 是列表，要几份写几份。

    只对 `consumed_by` 声明的角色注入。域根无 primitive / 本角色不在消费名单 /
    双路径均空 → ("", 原因)。
    """
    from engine import score_skill
    from engine.skill_trigger import _keyword_df
    from engine.wikilink import parse_wikilinks

    prims = _primitive_files(domain)
    if not prims:
        return "", f"域根无 F-*.md：{_music_domain_root(domain)}"

    # ── 消费角色过滤 ──────────────────────────────────────────
    scoped: list = []
    for p in prims:
        consumers, problem = _primitive_consumers(p)
        if problem:
            msg = f"{p.name} {problem} → 本轮不注入"
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_scope", role_name, msg)
            continue
        if role_name in consumers:
            scoped.append(p)
    if not scoped:
        return "", f"{role_name} 不在任何 primitive 的 consumed_by 名单"

    by_stem = {p.stem: p for p in scoped}

    # ── 路径 1：显式 wikilink（简报 primitive_refs）───────────────
    haystack = (task_text or "") + "\n" + (upstream_text or "")
    explicit: list = []
    for wl in parse_wikilinks(haystack):
        # 只按 stem 匹配本域根的 primitive：不走 resolve_target，避免撞上
        # se 域同名的 `F-前端` / `F-架构`（两域 `F-` 前缀同名不同物 ——
        # se 是 domain_primitive 按角色分、无 trigger；music 是 genre_primitive
        # 按流派分、有 trigger）。
        target = wl.target.rsplit("/", 1)[-1]
        p = by_stem.get(target)
        if p is not None and p not in explicit:
            explicit.append(p)

    # ── 路径 2：keyword 兜底 ──────────────────────────────────
    # **显式点名即互斥**（2026-09-06）：简报 §3 写了 primitive_refs 就完全不跑兜底。
    #
    # 此前是叠加的：`rest = [p for p in scoped if p not in explicit]` 只排掉已点名的
    # 那几份（避免同一文件加载两次），兜底照跑、命中结果照样 `ordered += hits`。
    # 于是本函数 docstring「用户点名要哪几个流派，就只加载那几个，零猜测」与
    # `00-系统/规则/music/创作简报.schema.md` §3「写了会怎样：只加载点到的那几份，
    # 零猜测。上游文本里提到别的流派名也不会被带进来」**两处承诺都是假的**。
    #
    # 实测（2026-09-06「黄金三秒」）：简报 §3 只点 `[[F-短视频BGM]]`，因正文写了
    # "Phonk" 而多注入 F-嘻哈 6771 char。
    #
    # 为什么是关掉兜底、而不是放宽额度：keyword 是纯子串匹配、读不出否定语境。
    # 上面 TOTAL_PRIMITIVE_BUDGET 的耦合说明里那两条实测，召回的都是**用户明确
    # 拒绝的流派**（湖向反锚点「❌ 一类 city folk 抒情」→ F-民谣；纸飞机黑名单
    # 「Dub 风格延时」→ F-雷鬼），且靠 rank_key 侥幸被砍，注释自陈「这不保证」。
    # primitive_refs 是用户唯一能表达确定性的手段，不该被猜测稀释。
    #
    # fusion 不受影响：primitive_refs 是列表，要几份写几份；且只有显式点名才拿得到
    # 第 3 个名额（MAX_KEYWORD_PRIMITIVES_PER_RUN=2 < MAX_PRIMITIVES_PER_RUN=3），
    # 所以三流派融合本来就只有显式点名这一条路。
    hits: list = []
    if not explicit:
        df = _keyword_df(scoped)
        # whole_word：与流派闸门同口径（reggae 不得命中 reggaeton）
        hits = [m for m in (score_skill(p, task_text, upstream_text, None,
                                        keyword_df=df, whole_word=True)
                            for p in scoped) if m.matched]
        hits.sort(key=lambda m: (tuple(-v for v in m.rank_key), m.path.name))

    ordered: list[tuple] = [(p, "wikilink") for p in explicit]
    ordered += [(m.path, f"auto-trigger:{m.reason}") for m in hits]
    if not ordered:
        if domain == "music" and role_name == "音乐总监":
            msg = (
                "未命中有效 primitive_refs，也无流派关键词命中；"
                "请核对简报 §3，融合或缩写流派显式引用已登记的 F-* 原语"
            )
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_missing", role_name, msg)
        return "", "双路径均空（简报未点名 primitive_refs，且无流派 keyword 命中）"

    # ── 渲染 + 独立预算 ──────────────────────────────────────
    parts: list[str] = []
    loaded: list[str] = []
    dropped: list[str] = []
    over_count: list[str] = []
    used = 0
    n_keyword = 0
    for path, via in ordered:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            msg = f"读 {path.name} 失败：{e}"
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_read", role_name, msg)
            continue
        payload, sections, truncated, missing = _select_primitive_payload(text)
        if not payload:
            msg = (f"{path.name} 抽不出「必需三块」任一节（章节结构偏离 "
                   f"流派primitive-schema）→ 跳过，不回退全文")
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_sections", role_name, msg)
            continue
        if missing:
            # 部分命中：注入但必须暴露。见 _PRIMITIVE_REQUIRED_KEYS 注释里
            # F-嘻哈 少一个 fusion 却一路静默的实测。
            msg = (f"{path.name} 缺 schema 要求的 {len(missing)} 节："
                   f"{missing} —— 已注入命中的 {len(sections)} 节，但该流派的这几块"
                   f"信息不会进 prompt。核对 [[流派primitive-schema]] 的标题写法"
                   f"（标题匹配按子串、大小写不敏感，但词本身要对得上）")
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_missing_sections", role_name, msg)
        tier = "truncated" if truncated else "sections"
        if truncated:
            msg = (f"{path.name} 必需三块超单份上限 {MAX_CHARS_PER_PRIMITIVE}，"
                   f"idiom / fusion 段已截（索引节受保护未截）")
            print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
            _warn_audit("genre_primitive_truncated", role_name, msg)
        is_explicit = via == "wikilink"
        if len(loaded) >= MAX_PRIMITIVES_PER_RUN or (
            not is_explicit and n_keyword >= MAX_KEYWORD_PRIMITIVES_PER_RUN
        ):
            # 份数上限：拦的是「几个流派算过多」这件语义事，与字符够不够无关。
            # 与下面那条越额丢弃分开报，别再让语义问题伪装成资源不够。
            over_count.append(path.stem)
            continue
        if used + len(payload) > TOTAL_PRIMITIVE_BUDGET:
            dropped.append(path.stem)
            continue
        used += len(payload)
        loaded.append(path.stem)
        if not is_explicit:
            n_keyword += 1
        parts.append(
            f"=== Primitive ({via} · {tier}): [[{path.stem}]] ===\n"
            f"（本节为流派 idiom + fusion 友好度 + 该流派角色技能索引；"
            f"命中章节：{' / '.join(sections)}）\n{payload}"
        )

    if over_count:
        why = (f"keyword 兜底最多占 {MAX_KEYWORD_PRIMITIVES_PER_RUN} 个名额"
               if n_keyword >= MAX_KEYWORD_PRIMITIVES_PER_RUN
               and len(loaded) < MAX_PRIMITIVES_PER_RUN
               else f"一轮最多 {MAX_PRIMITIVES_PER_RUN} 份")
        msg = (f"份数上限（{why}）—— 未注入：{over_count}（已注入 {loaded}，"
               f"其中 keyword 兜底 {n_keyword} 份）。**这不是额度不够**"
               f"（还剩 {TOTAL_PRIMITIVE_BUDGET - used} char）。"
               f"依据 [[01-流派词汇体系]] §12.4 rule 1「fusion 最多 3 流派；"
               f"3+ 必失焦」；keyword 那档更严是因为它是纯子串匹配、读不出否定"
               f"语境 —— 实测排在后面的多半来自反锚点 / 黑名单里提到的流派名。"
               f"若本项目确实要三个流派，在简报 §3 写 "
               f"`primitive_refs: [[F-xxx]]` 显式点名 —— 显式路径排在 keyword "
               f"之前，且不受那条更严的 keyword 名额限制")
        print(f"[load_genre_primitive_block:{role_name}] ℹ️ {msg}", file=sys.stderr)
        _warn_audit("genre_primitive_count", role_name, msg)

    if dropped:
        msg = (f"primitive 总额 {TOTAL_PRIMITIVE_BUDGET} 用尽，丢弃 "
               f"{len(dropped)} 份：{dropped}（已注入 {loaded}，共 {used} char）。"
               f"若被丢的是本项目真需要的流派，**不要调大额度**（会同时放宽错流派，"
               f"见常量注释的耦合说明）—— 在简报 §3 写 `primitive_refs: [[F-xxx]]` "
               f"显式点名，走 wikilink 路径不参与 keyword 竞争。"
               f"若被丢的本就是错流派（上游用反锚点 / 黑名单提到它），忽略本条")
        print(f"[load_genre_primitive_block:{role_name}] ⚠️ {msg}", file=sys.stderr)
        _warn_audit("genre_primitive_budget", role_name, msg)

    if not parts:
        return "", "全部 primitive 被跳过或越额丢弃（详见 stderr / audit）"

    block = (
        "\n\n## 流派 primitive（按简报配比加载）\n\n"
        "> 下面每份 primitive 的「工程参考 skill」索引节是**该流派全部角色技能的\n"
        "> 真实清单**。派活写 skill wikilink 时只能从索引里挑，不要编造文件名。\n\n"
        + "\n\n".join(parts)
        + "\n"
    )
    hint = f"注入 {len(loaded)} 份（{'/'.join(loaded)}），共 {used} char"
    if over_count:
        hint += f"；超份数上限未注入 {len(over_count)} 份（{'/'.join(over_count)}）"
    if dropped:
        hint += f"；越额丢弃 {len(dropped)} 份（{'/'.join(dropped)}）"
    return block, hint


# SE 角色技能文件命名：A<N>- / TL<N>- / B<N>- / F<N>- / PM<N>-（产品经理，
# 2026-12-22 由 M<N>- 改名；旧 M<N>- 仍兼容识别）。
# 2026-12-22：跨角色显式点名（如后端任务卡里的 [[TL01-…]] / [[A02-…]]）不应被
# 角色前缀过滤静默丢弃；但 load_skill_block 的 wikilink 通道原本「不过滤」，会把
# [[PRD]] / [[系统设计]] 等非技能笔记也当技能展开。统一判定：target 的 stem 符合
# SE 技能命名，且解析结果落在 20-知识/角色技能/ 下。
_SE_SKILL_STEM_RE = re.compile(r"^(?:TL|PM|A|B|F|M)\d+-")


def is_video_skill_wikilink(wl, vault_root=None) -> bool:
    """wikilink 是否指向一篇 video 域角色技能（位于 20-知识/角色技能/video/<角色>/ 下）。"""
    from engine.wikilink import resolve_target
    from engine.config import VAULT_ROOT as _CFG_VAULT_ROOT

    target = (getattr(wl, "target", "") or "").strip()
    if not target:
        return False
    stem = target.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.endswith(".md"):
        stem = stem[:-3]
    root = Path(vault_root) if vault_root is not None else _CFG_VAULT_ROOT
    try:
        path = resolve_target(target, root)
    except Exception:
        return False
    if path is not None and "/" not in target.replace("\\", "/"):
        try:
            Path(path).resolve().relative_to(root.resolve())
        except ValueError:
            vdir = root / "20-知识" / "角色技能" / "video"
            hits = [q for q in vdir.rglob(f"{stem}.md")] if vdir.is_dir() else []
            path = hits[0] if len(hits) == 1 else None
    if path is None:
        return False
    try:
        rel = Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return (
        len(rel.parts) >= 4
        and rel.parts[0] == "20-知识"
        and rel.parts[1] == "角色技能"
        and rel.parts[2] == "video"
    )


def is_se_skill_wikilink(wl, vault_root=None) -> bool:
    """wikilink 是否指向一篇 SE 角色技能（按 stem 命名 + 所在目录判定）。"""
    from engine.wikilink import resolve_target
    from engine.config import VAULT_ROOT as _CFG_VAULT_ROOT

    target = (getattr(wl, "target", "") or "").strip()
    stem = target.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.endswith(".md"):
        stem = stem[:-3]
    if not _SE_SKILL_STEM_RE.match(stem):
        return False
    root = Path(vault_root) if vault_root is not None else _CFG_VAULT_ROOT
    try:
        path = resolve_target(target, root)
    except Exception:
        return False
    # stem 索引按 wikilink 模块级 VAULT_ROOT 建立；调用方传入另一个 vault（测试
    # tmp vault）时，索引可能解析到模块 vault 的同名文件。此时改在传入 vault 内按
    # stem 查找，保证判定与调用方的 vault 一致。
    if path is not None and "/" not in target.replace("\\", "/"):
        try:
            Path(path).resolve().relative_to(root.resolve())
        except ValueError:
            hits = [
                q for q in (root / "20-知识" / "角色技能").rglob(f"{stem}.md")
            ] if (root / "20-知识" / "角色技能").is_dir() else []
            path = hits[0] if len(hits) == 1 else None
    if path is None:
        return False
    try:
        rel = Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return rel.parts[:2] == ("20-知识", "角色技能")


# ── SE 技能注入预算：先算总量 → 动态注水 → 标题/段落边界截断（2026-12-22）──
#
# 旧策略：单篇固定 3000 字符硬掐尾 + 每条通道 12000 总预算。结果是单篇长技能
# （如 A19 ~8K）在预算大量闲置时也被砍掉后半段的决策门 / 自查表。
# 新策略（用户 2026-12-22 拍板）：
#   1. 总预算 12,000 → 16,000（实战测试后再决定是否调整）。
#   2. 先统计本次选中的全部技能及其实际长度：总量 ≤ 预算 → 一篇不截。
#   3. 总量 > 预算 → 注水分配：短篇拿满实际长度，余量在长篇之间均分。
#   4. 技能过多（篇数 × 单篇保底 1500 > 预算）→ 按优先级顺序只保留前
#      max(1, 预算 // 1500) 篇，其余不注入并告警，避免每篇被压成碎片。
#   5. 需要截断时在 Markdown 标题（## / ###）或段落边界（空行）处截断，
#      边界太靠前（保留不足上限 60%）时退回最近换行，最后才硬切；
#      不在代码围栏内部切；末尾追加截断提示。提示语计入该篇分配额度。
# music 域（load_genre_skill_block / primitive 通道）与 rule_refs 展开不走本策略。
TOTAL_SKILL_BUDGET = 16_000
SKILL_MIN_PER_SKILL = 1_500
SKILL_TRUNCATION_NOTICE = "\n\n> [已截断：受本次技能总预算限制，后续内容省略]"
# 发现阶段交给 expand_wikilinks 的上限：只用来找出被点名的技能，不做预算裁剪；
# 预算统一在拿到全部技能正文后由 fit_skill_payloads 分配。
SKILL_DISCOVERY_CHARS = 10**9


def allocate_skill_budgets(
    lengths: list[int],
    total_budget: int = TOTAL_SKILL_BUDGET,
    min_per_skill: int = SKILL_MIN_PER_SKILL,
) -> list[int]:
    """按优先级顺序给出每篇技能的字符额度；返回 0 表示被保底闸门丢弃。

    lengths 按优先级排列（显式点名顺序 / always 顺序）。
    """
    n = len(lengths)
    if n == 0:
        return []
    total_budget = max(0, int(total_budget))
    keep = n
    if min_per_skill > 0 and n * min_per_skill > total_budget:
        keep = max(1, total_budget // min_per_skill)
        keep = min(keep, n)
    alloc = [0] * n
    idx = list(range(keep))
    if sum(lengths[i] for i in idx) <= total_budget:
        for i in idx:
            alloc[i] = lengths[i]
        return alloc
    remaining = total_budget
    unassigned = list(idx)
    while unassigned:
        fair = remaining // len(unassigned)
        locked = [i for i in unassigned if lengths[i] <= fair]
        if not locked:
            for i in unassigned:
                alloc[i] = fair
            rem = remaining - fair * len(unassigned)
            for i in unassigned:  # 余数补给靠前的长篇
                if rem <= 0:
                    break
                if alloc[i] < lengths[i]:
                    alloc[i] += 1
                    rem -= 1
            break
        for i in locked:
            alloc[i] = lengths[i]
            remaining -= lengths[i]
            unassigned.remove(i)
    return alloc


def _fence_flags(lines: list[str]) -> list[bool]:
    """每行是否位于代码围栏内（围栏标记行本身也视为围栏内，不作为切点后的开头亦可）。"""
    flags: list[bool] = []
    in_fence = False
    marker = ""
    for ln in lines:
        s = ln.lstrip()
        if s.startswith("```") or s.startswith("~~~"):
            m = s[:3]
            if not in_fence:
                in_fence, marker = True, m
                flags.append(True)
                continue
            if m == marker:
                flags.append(True)
                in_fence, marker = False, ""
                continue
        flags.append(in_fence)
    return flags


def truncate_markdown_boundary(
    text: str, limit: int, notice: str = SKILL_TRUNCATION_NOTICE,
) -> str:
    """把 text 截到 ≤ limit 字符（含提示语），优先切在标题 / 段落边界。"""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    room = limit - len(notice)
    if room <= 0:
        return text[:limit]
    window = text[:room]
    # 行首偏移表，标记非围栏内的行
    lines = text.splitlines(keepends=True)
    flags = _fence_flags(lines)
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)
    heading_or_para: list[int] = []
    newline_cuts: list[int] = []
    for k, ln in enumerate(lines):
        start = offsets[k]
        if start == 0 or start > room:
            continue
        if flags[k]:
            continue
        # 切点取该行行首前的换行处（start-1 是上一行末尾的 \n）
        cut = start - 1 if text[start - 1] == "\n" else start
        if cut <= 0 or cut > room:
            continue
        newline_cuts.append(cut)
        stripped = ln.lstrip()
        prev_blank = k > 0 and not lines[k - 1].strip()
        if stripped.startswith("## ") or stripped.startswith("### ") or prev_blank:
            heading_or_para.append(cut)
    cut = None
    if heading_or_para:
        best = max(heading_or_para)
        if best >= 0.6 * limit:
            cut = best
    if cut is None and newline_cuts:
        cut = max(newline_cuts)
    if cut is None:
        cut = room
    body = text[:cut].rstrip()
    # 切点若正好落在某节标题之后，会留下没有正文的空标题；连同空标题一起去掉。
    lines = body.split("\n")
    while lines and (not lines[-1].strip() or lines[-1].lstrip().startswith("#")):
        if lines[-1].lstrip().startswith("#") or not lines[-1].strip():
            lines.pop()
        else:
            break
    body = "\n".join(lines).rstrip()
    return body + notice


def fit_skill_payloads(
    texts: list[str],
    *,
    total_budget: int = TOTAL_SKILL_BUDGET,
    min_per_skill: int = SKILL_MIN_PER_SKILL,
    label: str = "skill_budget",
) -> list[str | None]:
    """对一组按优先级排列的技能正文做预算分配与边界截断。

    返回与 texts 等长的列表；None 表示该篇因保底闸门未注入。
    """
    alloc = allocate_skill_budgets([len(t) for t in texts], total_budget, min_per_skill)
    out: list[str | None] = []
    dropped: list[int] = []
    for i, (t, a) in enumerate(zip(texts, alloc)):
        if a <= 0 and len(t) > 0:
            out.append(None)
            dropped.append(i)
        elif len(t) <= a:
            out.append(t)
        else:
            out.append(truncate_markdown_boundary(t, a))
    if dropped:
        print(
            f"[{label}] ⚠️ 技能数 {len(texts)} × 单篇保底 {min_per_skill} 超过总预算 "
            f"{total_budget}，按优先级只保留前 {len(texts) - len(dropped)} 篇，"
            f"未注入第 {[i + 1 for i in dropped]} 篇（按顺序）。",
            file=sys.stderr,
        )
    return out


def render_triggered_block_waterfill(
    hits,
    *,
    total_budget: int = TOTAL_SKILL_BUDGET,
    receipt: list[dict] | None = None,
    label: str = "skill_budget",
) -> tuple[str, list[str]]:
    """SE 侧 always / step / keyword 通道的渲染：完整载荷 + 16,000 动态注水。

    2026-12-22：原先走 render_triggered_block 的「指针 + 升级」两遍填充，总量超预算时
    同优先级的 step 技能会被降成指针（仅 ## 核心约束），与「先算总量、短篇保满、
    长篇均摊、按标题/段落边界截断」的注水策略不一致。这里每篇先取完整载荷，再由
    fit_skill_payloads 统一分配。信封格式与 render_triggered_block 保持一致。
    music 域仍用 render_triggered_block，不受影响。
    """
    from engine.obsidian_io import split_frontmatter
    from engine.skill_trigger import extract_full_payload

    items = []
    for m in hits:
        path = m.path if hasattr(m, "path") else m[0]
        reason = getattr(m, "reason", None) or (m[1] if isinstance(m, tuple) and len(m) > 1 else "")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        items.append((path, str(reason or ""), extract_full_payload(body).strip()))
    if not items:
        return "", []
    fitted = fit_skill_payloads(
        [c for _, _, c in items], total_budget=total_budget, label=label,
    )
    parts: list[str] = []
    loaded: list[str] = []
    used = 0
    for (path, reason, core), new in zip(items, fitted):
        if new is None:
            continue
        head = f"=== Skill (auto-trigger:{reason} · full): [[{path.stem}]] ==="
        parts.append(head + chr(10) + new if new else head)
        loaded.append(path.stem)
        used += len(new)
        if receipt is not None:
            receipt.append(_receipt_item(
                path, new, source=(reason.split(":", 1)[0] or "keyword"),
                tier="full", truncated=new != core,
            ))
    if not parts:
        return "", []
    block = (
        "\n\n## 自动触发技能（按 frontmatter.trigger 命中，按相关度排序）\n\n"
        f"<!-- {len(loaded)} 张命中：{len(loaded)} 张完整载荷 / "
        f"0 张仅核心约束；用 {used}/{total_budget} chars -->\n\n"
        + "\n\n".join(parts)
        + "\n"
    )
    return block, loaded


def load_skill_block(
    role_name: str,
    task_text: str,
    upstream_text: str = "",
    domain: str = "se",
    *,
    code_root=None,
    receipt: list[dict] | None = None,
) -> tuple[str, str]:
    """通用双路径 skill 加载（覆盖 SE / video 等非 music 域角色）。

    与 `load_genre_skill_block`（music 专用）的区别：
    - `se` / `video` 域按角色技能目录与命名过滤 wikilink（`is_se_skill_wikilink` / `is_video_skill_wikilink`），
      避免把普通项目文档（如 `[[PRD]]`、`[[系统设计]]`）误展开进 skill 块；其余未单独设限域放行
    - wikilink **不强制 role_dir 范围** —— 允许同域跨角色点名加载（如架构师写 `[[B7-...]]` 给后端用）
    - wikilink 通道与 trigger（`always` / `step` / `keyword`）通道合并进入同一个 `TOTAL_SKILL_BUDGET`（16,000）
      动态注水池，按 `always/step > wikilink > keyword` 优先级统一分配，防止长 wikilink 挤掉常驻或步骤技能
    - 可选 `code_root` 参数：dev_backend / dev_frontend 等需扫项目代码做 file_patterns 时传入
    """
    from engine import (
        VAULT_ROOT, discover_role_skills_scored, render_triggered_block,
        expand_wikilinks, extract_full_payload,
    )
    from engine.obsidian_io import split_frontmatter

    if receipt is None:
        receipt = []

    role_dir = VAULT_ROOT / "20-知识" / "角色技能" / domain / role_name
    if not role_dir.is_dir():
        _record_skill_block_receipt(role_name, "", receipt)
        return "", f"skill 目录不存在：{role_dir}"

    wikilink_items: list[tuple[str, Path, str]] = []
    wikilink_parts: list[str] = []
    wikilink_loaded: list[str] = []
    wikilink_unresolved: list[str] = []
    haystack = (task_text or "") + "\n" + (upstream_text or "")
    if haystack.strip():
        try:
            # 2026-07-18 huashu-demo 回归跑暴露：filter 是必填回调，传 None 会
            # TypeError → 整条 wikilink 显式路径自上线起从未生效。
            result = expand_wikilinks(
                haystack,
                # 2026-12-22：SE / video 域只展开指向 20-知识/角色技能/ 的技能 wikilink；
                # 任务卡 / PRD 里的 [[PRD]]、[[系统设计]] 等项目文档链接不再被
                # 当作技能注入。
                filter=(
                    (lambda wl: is_se_skill_wikilink(wl, VAULT_ROOT))
                    if domain == "se"
                    else (lambda wl: is_video_skill_wikilink(wl, VAULT_ROOT))
                    if domain == "video"
                    else (lambda wl: True)
                ),
                # 2026-12-22：发现阶段不按 3000/12000 裁剪，预算在收齐全部技能正文后
                # 统一按 16,000 动态注水分配（见 fit_skill_payloads）。
                max_chars_per_link=SKILL_DISCOVERY_CHARS,
                total_char_budget=SKILL_DISCOVERY_CHARS,
                max_depth=0,
                on_unresolved="warn",
            )
            seen_paths: set[str] = set()
            for e in result.expansions:
                if e.reason != "ok" or not e.content or not e.path:
                    continue
                key = str(e.path.resolve())
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                raw = e.path.read_text(encoding="utf-8")
                _, body = split_frontmatter(raw)
                core = extract_full_payload(body).strip()
                wikilink_items.append((e.wikilink.target, e.path, core))
            wikilink_unresolved = list(result.unresolved)
        except Exception as exc:
            msg = f"wikilink 展开失败（{type(exc).__name__}: {exc}），仅走 keyword 路径"
            print(f"[load_skill_block:{role_name}] ⚠️ {msg}。", file=sys.stderr)
            _warn_audit("skill_wikilink", role_name, msg)

    # scored 版保留相关度明细，render 侧才能按相关度分级。
    _scored = discover_role_skills_scored(
        role_dir, task_text, upstream_text, code_root if code_root is not None else None,
    )
    _wl_stems = {p.stem for _, p, _ in wikilink_items}
    dedup_hits = [m for m in _scored if m.path.stem not in _wl_stems]

    trigger_items: list[tuple[Path, str, str]] = []
    for m in dedup_hits:
        path = m.path if hasattr(m, "path") else m[0]
        reason = getattr(m, "reason", None) or (m[1] if isinstance(m, tuple) and len(m) > 1 else "")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        _, body = split_frontmatter(raw)
        trigger_items.append((path, str(reason or ""), extract_full_payload(body).strip()))

    # 2026-12-23：两条通道合并进同一个 16,000 动态注水池，按优先级排座：
    #   1. always / step 必选技能（不可被长 wikilink 挤掉）
    #   2. 显式 wikilink 点名技能
    #   3. 其余 keyword / file_patterns 触发技能
    def _is_pinned_trigger(reason_str: str) -> bool:
        r = reason_str.strip().lower()
        return r.startswith("always") or r.startswith("step")

    pinned_triggers = [(i, item) for i, item in enumerate(trigger_items) if _is_pinned_trigger(item[1])]
    other_triggers = [(i, item) for i, item in enumerate(trigger_items) if not _is_pinned_trigger(item[1])]

    # 统一池条目：(kind, orig_idx, text)
    pool: list[tuple[str, int, str]] = []
    for i, (_, _, core) in pinned_triggers:
        pool.append(("trigger", i, core))
    for i, (_, _, core) in enumerate(wikilink_items):
        pool.append(("wikilink", i, core))
    for i, (_, _, core) in other_triggers:
        pool.append(("trigger", i, core))

    fitted_pool = fit_skill_payloads(
        [text for _, _, text in pool],
        total_budget=TOTAL_SKILL_BUDGET,
        label=f"load_skill_block:{role_name}",
    )
    wl_fitted: dict[int, str | None] = {}
    tr_fitted: dict[int, str | None] = {}
    for (kind, idx, _), new_core in zip(pool, fitted_pool):
        if kind == "wikilink":
            wl_fitted[idx] = new_core
        else:
            tr_fitted[idx] = new_core

    for i, (target, path, core) in enumerate(wikilink_items):
        new_core = wl_fitted.get(i)
        if new_core is None:
            continue
        was_truncated = len(new_core) != len(core) or new_core != core
        wikilink_parts.append(
            f"=== Skill (wikilink:[[{target}]] · full) ===\n{new_core}"
        )
        wikilink_loaded.append(path.stem)
        if receipt is not None:
            receipt.append(_receipt_item(path, new_core, source="wikilink", tier="full", truncated=was_truncated))

    keyword_parts: list[str] = []
    keyword_loaded: list[str] = []
    for i, (path, reason, core) in enumerate(trigger_items):
        new_core = tr_fitted.get(i)
        if new_core is None:
            continue
        was_truncated = len(new_core) != len(core) or new_core != core
        reason_tag = f" ({reason})" if reason else ""
        keyword_parts.append(
            f"=== Skill {path.stem}{reason_tag} · full ===\n{new_core}"
        )
        keyword_loaded.append(path.stem)
        if receipt is not None:
            receipt.append(_receipt_item(
                path, new_core, source=reason or "trigger", tier="full", truncated=was_truncated,
            ))
    keyword_body = "\n\n".join(keyword_parts)

    if not wikilink_parts and not keyword_body:
        hint = "双路径均空"
        if wikilink_unresolved:
            hint += f"（wikilink unresolved={wikilink_unresolved}）"
        _record_skill_block_receipt(role_name, "", receipt)
        return "", hint

    sections: list[str] = []
    if wikilink_parts:
        sections.append("\n\n".join(wikilink_parts))
    if keyword_body:
        sections.append(keyword_body)

    block = (
        "\n\n## 引用 / 自动触发技能（wikilink ∪ keyword）\n\n"
        + "\n\n".join(sections)
        + "\n"
    )
    hint_parts = [
        f"wikilink={len(wikilink_loaded)}",
        f"keyword={len(keyword_loaded)}",
        f"union={len(wikilink_loaded) + len(keyword_loaded)}",
    ]
    if wikilink_unresolved:
        hint_parts.append(f"unresolved={len(wikilink_unresolved)}")
    _record_skill_block_receipt(role_name, block, receipt)
    return block, " / ".join(hint_parts)


# ── 独立技能目录召回通道（SE 域硬规则与目录解耦，2026-12-25）────────
# 拍脑袋初值：单次目录召回预算 4,000 char、最多 12 条（独立于 rule_refs 20,000 与
# skill 正文 16,000，避免目录增长挤掉硬规则，也避免长清单诱导上游盲目全选）。
SKILL_CATALOG_BUDGET = 4000
SKILL_CATALOG_TOP_K = 12
# 拍脑袋初值：多个可见域同时命中时，每个有命中的域至少保留 2 条，避免技能多的域
# （如后端 50+ 篇）把技能少的域（如前端 12 篇）整体挤出 Top-12。取 2 是因为
# Top-12 下最多 4 个可见域时 2×4=8，仍给全局高相关条目留下补位空间；
# 无实测数据支持，等目录召回实战若干轮后再校准。
SKILL_CATALOG_PER_ROLE_FLOOR = 2
_SKILL_CATALOG_INTENT_MAX_CHARS = 90  # 拍脑袋初值：单条摘要控制在 90 字符内保持紧凑

# SE 角色可见技能目录映射（封闭常量；调用方可传 visible_roles 覆盖）
_SE_CATALOG_VISIBLE_ROLES: dict[str, tuple[str, ...]] = {
    "产品经理": ("产品经理",),
    "架构师": ("架构师", "技术主管"),
    "技术主管": ("技术主管", "后端工程师", "前端工程师"),
    "后端工程师": ("后端工程师",),
    "前端工程师": ("前端工程师",),
}


def _skill_catalog_rank(item: tuple[str, object]) -> tuple:
    """目录条目排序键：按 SkillMatch.rank_key 降序，全等时按文件名升序。

    SkillMatch 没有 `score` 字段，相关度由 `rank_key`（序数元组）表达；
    与 discover_role_skills_scored 的排序口径一致。
    """
    m = item[1]
    rank = getattr(m, "rank_key", ())
    return (tuple(-v for v in rank), m.path.stem)


def _select_skill_catalog_top_k(
    scored_all: list[tuple[str, object]],
    top_k: int,
) -> list[tuple[str, object]]:
    """按相关度取 Top-K，并在多个可见域同时命中时给每个域保留保底名额。

    - 只有 1 个域有命中，或 top_k 小于有命中的域数：退回全局相关度排序后截断。
    - 否则每个有命中的域先保留至多
      `min(SKILL_CATALOG_PER_ROLE_FLOOR, max(1, top_k // 有命中域数))` 条，
      其余名额再从所有域的剩余条目里按全局相关度补齐。
    - 最终结果统一按相关度降序排列。
    """
    by_role: dict[str, list[tuple[str, object]]] = {}
    for item in scored_all:
        by_role.setdefault(item[0], []).append(item)
    for items in by_role.values():
        items.sort(key=_skill_catalog_rank)

    globally = sorted(scored_all, key=_skill_catalog_rank)
    active = [r for r, items in by_role.items() if items]
    if len(active) <= 1 or top_k < len(active):
        return globally[:top_k]

    floor = min(SKILL_CATALOG_PER_ROLE_FLOOR, max(1, top_k // len(active)))
    reserved: list[tuple[str, object]] = []
    reserved_ids: set[int] = set()
    for rname in active:
        for item in by_role[rname][:floor]:
            reserved.append(item)
            reserved_ids.add(id(item))
    leftovers = [item for item in globally if id(item) not in reserved_ids]
    selected = reserved + leftovers[: max(0, top_k - len(reserved))]
    selected.sort(key=_skill_catalog_rank)
    return selected[:top_k]


def load_skill_catalog_block(
    role_name: str,
    task_text: str,
    upstream_text: str = "",
    *,
    domain: str = "se",
    visible_roles: tuple[str, ...] | list[str] | None = None,
    top_k: int = SKILL_CATALOG_TOP_K,
    char_budget: int = SKILL_CATALOG_BUDGET,
) -> tuple[str, str]:
    """独立「技能目录召回」通道（独立预算，不占 rule_refs 20,000 额度）。

    根据 `task_text` + `upstream_text` 在该角色可见的技能目录中，用现有
    `discover_role_skills_scored` 按相关性初筛 Top-K，以紧凑格式渲染 `[[skill]]`
    与一句话摘要供上游/本角色挑选；绝不加载技能正文，也不自动注入下游。
    """
    from engine import VAULT_ROOT, discover_role_skills_scored
    from engine.obsidian_io import split_frontmatter

    if top_k <= 0 or char_budget <= 0:
        return "", "目录召回禁用"

    roles = (
        tuple(visible_roles)
        if visible_roles is not None
        else _SE_CATALOG_VISIBLE_ROLES.get(role_name, (role_name,))
    )
    if not roles:
        return "", "无可见技能目录"

    scored_all: list[tuple[str, object]] = []
    seen_stems: set[str] = set()
    for rname in roles:
        rdir = VAULT_ROOT / "20-知识" / "角色技能" / domain / rname
        if not rdir.is_dir():
            continue
        hits = discover_role_skills_scored(
            rdir,
            task_text,
            upstream_text=upstream_text,
            recall_mode="auto",
            step_skills=(),
        )
        for m in hits:
            if m.always or m.path.stem in seen_stems:
                continue
            seen_stems.add(m.path.stem)
            scored_all.append((rname, m))

    selected = _select_skill_catalog_top_k(scored_all, top_k)

    header = (
        "\n\n## 按需召回技能目录（仅供参考，按需显式引用 `[[skill]]`）\n\n"
        "> 以下条目按当前任务与上游文本动态初筛（Top-K），**不会自动加载正文**；"
        "确有需要再显式写入 `[[skill]]`，冷门技能可用 `obsidian_search` 检索 `20-知识/角色技能/se/`，禁止编造文件名。\n\n"
    )
    if not selected:
        fallback = (
            header
            + "- （当前任务未命中关键词候选；如需查找特定技能，请用 `obsidian_search` 检索 `20-知识/角色技能/se/`。）\n"
        )
        return fallback, f"目录召回 0/{len(roles)} 域（兜底检索提示）"

    lines: list[str] = []
    used = len(header)
    for rname, m in selected:
        summary = ""
        try:
            fm, _ = split_frontmatter(m.path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(fm, dict) and fm.get("intent"):
                summary = str(fm["intent"]).strip().replace("\n", " ")
                if len(summary) > _SKILL_CATALOG_INTENT_MAX_CHARS:
                    summary = summary[: _SKILL_CATALOG_INTENT_MAX_CHARS - 1] + "…"
        except Exception:
            summary = ""
        tail = f" — {summary}" if summary else f"（命中：`{m.reason}`）"
        line = f"- 【{rname}】`[[{m.path.stem}]]`{tail}\n"
        if used + len(line) > char_budget:
            break
        lines.append(line)
        used += len(line)

    if not lines:
        return "", "目录召回超出预算"
    block = header + "".join(lines)
    return block, f"目录召回 {len(lines)} 条（{len(block)} char，可见域={len(roles)}）"


# ── 域 adapter 自动注入（缺口 5 第一块）─────────────────────────────
def load_domain_adapter(role_name: str, domain: str | None) -> tuple[str, str]:
    """跨域视角适配：`00-系统/规则/{domain}/{role_name}-视角.md` 存在则整文注入。

    返回 (adapter_block, hint)。domain 为空 / 文件不存在 → ("", 原因)。
    通用角色（复盘者/用户体验者/批判者…）在域工作流里靠此获得域视角，
    替代手工缝 prompt。
    """
    if not domain:
        return "", "未声明 domain"
    from engine import VAULT_ROOT
    path = VAULT_ROOT / "00-系统" / "规则" / domain / f"{role_name}-视角.md"
    if not path.is_file():
        return "", f"无域视角文件：{domain}/{role_name}-视角.md"
    try:
        from engine.obsidian_io import split_frontmatter
        _, body = split_frontmatter(path.read_text(encoding="utf-8"))
    except Exception as e:
        msg = f"域视角读取失败（{e}）"
        print(f"[load_domain_adapter:{role_name}] ⚠️ {msg}", file=sys.stderr)
        _warn_audit("domain_adapter", role_name, msg)
        return "", msg
    block = f"\n\n## 域视角适配（{domain}）\n\n{body.strip()}\n"
    return block, f"注入 {domain}/{role_name}-视角.md（{len(body)} char）"


def load_domain_adapter_meta(role_name: str, domain: str | None) -> dict:
    """域视角 adapter 的 frontmatter（缺失/读失败 → {}）。

    通用角色的域扩展只能落在 adapter（[[通用角色扩展原则]] §2 开闭），所以通用角色在某域
    需要额外输入或切换模型时由 adapter 声明，引擎读这里——认三个可选字段：
    - `context_docs`：讨论场注入的项目文档（vault 路径，`{project}` 占位）；缺省走 SE 三件套
    - `vision_inputs`：相对 ASSET_ROOT 的图/视频（与角色基因同名字段语义一致，取并集）
    - `model`：域级模型覆写（2026-12-18 新增；如视频域观众代表需看帧走多模态 API，不影响 SE/music 域）
    """
    if not domain:
        return {}
    from engine import VAULT_ROOT
    path = VAULT_ROOT / "00-系统" / "规则" / domain / f"{role_name}-视角.md"
    if not path.is_file():
        return {}
    try:
        from engine.obsidian_io import split_frontmatter
        fm, _ = split_frontmatter(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return fm or {}


# ── 统一装配入口（role_runner 及后续收编角色的单点）─────────────────
def assemble_user_context(
    role,
    task: str,
    base_context: str,
    *,
    domain: str | None = None,
    code_root=None,
) -> tuple[str, dict[str, str]]:
    """user 侧能力块单点组装：base + rule_refs + skill 双路径 + 域 adapter。

    skill 路由（封闭规则）：role.domain == "music" → genre loader（命名过滤
    + 本角色目录限定）；role.domain == "video" → 通用 loader（domain="video"）；
    其余 → 通用 loader（domain="se"）。
    music 域额外走一遍 primitive 通道（独立预算，按 `consumed_by` 收范围 ——
    2026-08-26 只有 音乐总监 / 作曲 / 编曲 声明消费，其余角色自然跳过）。
    返回 (context, hints)；hints 按机制给一句话（调用方统一打日志）。
    """
    hints: dict[str, str] = {}
    skill_receipt: list[dict] = []
    context = base_context

    rule_block, hints["rule_refs"] = load_rule_block(role.rule_refs)
    if rule_block:
        context = context + "\n\n" + rule_block

    if getattr(role, "domain", "") == "music":
        # ⚠️ music 两个通道都传 `base_context`，不传 `context`（= 已拼上
        # rule_block、随后又拼上 primitive block 的那个）。封闭规则：
        #
        #   **召回只看项目侧文本。规则文本与已注入的参考资料不参与召回。**
        #
        # 两次实测都是同一类错 —— 把「碰巧也在 context 里」当成「用户要这个」：
        # ① primitive 通道（2026-08-27 修）：`产物schema` §9 编曲方案 §5 的硬约束
        #    写着「本节列表项必须以 `[[F-{流派名}]]` 开头（如 `[[F-民谣]]` /
        #    `[[F-雷鬼]]`）」，于是 `纸飞机`（民谣 60% + R&B 40%）的编曲被判定
        #    "点名了民谣和雷鬼"，F-雷鬼 抢到位置、真需要的 F-R&B 被额度挤掉。
        # ② skill 通道（2026-08-27 修）：primitive 的「工程参考 skill」索引节是
        #    **该流派全部角色技能的清单**（民谣 29 / R&B 33 条），被读成"已点名"
        #    正好倒转 B1（总监从索引里挑，下游只拿被挑的那几张）。实测 9 组合
        #    6/9 没变（项目点名排在前面把预算吃完），3/9 变了、全是 0 点名的
        #    `成为父亲那年`（注入块 11951→14935 / 3889→10288 / 8406→11507 char）。
        #
        # primitive 仍**排在 skill 之前拼进 context**：它携带索引节，是角色挑
        # skill 的阅读依据。进 prompt 的顺序和参与召回的范围是两件事。
        prim_block, hints["genre_primitive"] = load_genre_primitive_block(
            role.name, task, base_context,
        )
        if prim_block:
            context = context + "\n\n" + prim_block
        skill_block, hints["skill"] = load_genre_skill_block(
            role.name, task, base_context, receipt=skill_receipt,
        )
    else:
        # 2026-12-21 对齐 music 域与 chief_architect / dev_frontend 的封闭规则：
        # **召回只看项目侧文本（task + base_context）；rule_block 与 F-<角色> 索引
        # 只供角色阅读挑选，不参与 wikilink 展开或 keyword 召回。**
        # 原先传 `context`（含 rule_block）会导致 SE 各角色无条件把 F-<角色> §6 排头
        # 5–8 篇技能与通用执行原则的延伸阅读链接全部展开至吃满 12000 预算；改为传
        # `base_context` 后，按业务需求点名 / 关键词 / 常驻级精准加载，也不再需要
        # `dedup_rule_paths` 补丁。
        skill_domain = "video" if getattr(role, "domain", "") == "video" else "se"
        if skill_domain == "se" and role.name in _SE_CATALOG_VISIBLE_ROLES:
            catalog_block, catalog_hint = load_skill_catalog_block(
                role.name, task, base_context, domain="se",
            )
            if catalog_block:
                context = context + catalog_block
                hints["skill_catalog"] = catalog_hint
        skill_block, hints["skill"] = load_skill_block(
            role.name, task, base_context, domain=skill_domain,
            code_root=code_root, receipt=skill_receipt,
        )
    if skill_block:
        context = context + "\n\n" + skill_block

    adapter_block, hints["domain_adapter"] = load_domain_adapter(role.name, domain)
    if adapter_block:
        context = context + adapter_block

    run_id = os.environ.get("AGENT_RUN_ID")
    if run_id:
        from .audit import append_audit, utc_now
        append_audit({
            "timestamp": utc_now(),
            "type": "ability_load_receipt",
            "run_id": run_id,
            "role": role.name,
            "skill_recall_mode": os.environ.get("AGENT_SKILL_RECALL", "auto"),
            "rule_refs": list(role.rule_refs),
            "skills": skill_receipt,
            "context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest(),
            "context_chars": len(context),
        })

    return context, hints
