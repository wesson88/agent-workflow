"""
test_openai_compat_and_contract_sync.py — 问题 4（API 假活）与问题 3（引擎指令与 vault 契约对齐）回归测试

覆盖：
- gemini-4-neon 配置携带 reasoning_effort: low
- _call_openai_compat 强制 max_retries=0、分段 httpx.Timeout、透传 reasoning_effort
- 流式循环超 hard_timeout_s 触发 TimeoutError 并关闭 stream（防假活）
- 流式无内容等待超过 heartbeat_log_s 时输出 [llm_wait] 心跳日志
- 跨仓契约对齐：music_director 汇编提示词包含三字段结构且不含旧 No-list 冲突指令，
  按其输出结构构造的终稿样例可通过真实 vault lyrics_audit.py 校验
"""

from __future__ import annotations

import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from engine import llm
from engine.config import VAULT_ROOT


def _chunk(content: str | None = None, usage=None):
    choices = [SimpleNamespace(delta=SimpleNamespace(content=content))] if content is not None else []
    return SimpleNamespace(choices=choices, usage=usage)


class TestOpenAICompatGuards:
    def test_hard_deadline_interrupts_blocked_stream_read(self, monkeypatch):
        closed = []

        class BlockedStream:
            def __iter__(self):
                time.sleep(0.2)
                yield _chunk("too late")

            def close(self):
                closed.append(True)

        class FakeOpenAI:
            def __init__(self, **kw):
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=lambda **ckw: BlockedStream())
                )

        import openai
        monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
        start = time.monotonic()
        with pytest.raises(TimeoutError, match="超硬上限"):
            llm._call_openai_compat(
                {"key_env": "TEST_KEY", "model": "blocked", "hard_timeout_s": 0.03},
                "sys", "usr", 256, print_stream=False,
            )
        assert time.monotonic() - start < 0.15
        assert closed

    def test_gemini_4_neon_declares_supports_reasoning_effort_not_global_lock(self):
        prov = llm.get_provider("gemini-4-neon")
        assert prov["api"]["supports_reasoning_effort"] is True
        assert "reasoning_effort" not in prov["api"]

    def test_max_retries_zero_segmented_timeout_and_reasoning_effort(self, monkeypatch):
        captured: dict = {}

        class FakeStream:
            def __init__(self):
                self.closed = False

            def __iter__(self):
                yield _chunk("hello ")
                yield _chunk("world")
                yield _chunk(None, usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))

            def close(self):
                self.closed = True

        fake_stream = FakeStream()

        class FakeOpenAI:
            def __init__(self, **kw):
                captured["client_kw"] = kw
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=self._create)
                )

            def _create(self, **kw):
                captured["create_kw"] = kw
                return fake_stream

        import openai
        monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
        monkeypatch.setattr(llm, "_append_token_audit", lambda *a, **kw: None)

        out = llm._call_openai_compat(
            {
                "key_env": "TEST_KEY",
                "base_url": "https://example.invalid/v1",
                "model": "gemini-4-neon",
                "supports_reasoning_effort": True,
                "connect_timeout_s": 15,
                "read_timeout_s": 45,
            },
            "sys", "usr", 256, print_stream=False, role_name="作词", model_name="gemini-4-neon",
            reasoning_effort="low",
        )
        assert out == "hello world"
        assert fake_stream.closed is True
        assert captured["client_kw"]["max_retries"] == 0
        t = captured["client_kw"]["timeout"]
        assert isinstance(t, httpx.Timeout)
        assert t.connect == 15.0 and t.read == 45.0
        assert captured["create_kw"]["reasoning_effort"] == "low"

    def test_unsupported_reasoning_effort_raises_fail_closed(self, monkeypatch):
        class FakeOpenAI:
            def __init__(self, **kw):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **ckw: None))

        import openai
        monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
        with pytest.raises(ValueError, match="supports_reasoning_effort"):
            llm._call_openai_compat(
                {"key_env": "TEST_KEY", "model": "plain-model"},
                "sys", "usr", 256, print_stream=False,
                role_name="作词", model_name="plain-model", reasoning_effort="low",
            )

    def test_stream_hard_timeout_aborts_and_closes_stream(self, monkeypatch):
        closed_count = 0

        class SlowStream:
            def __iter__(self):
                yield _chunk("")
                yield _chunk("")

            def close(self):
                nonlocal closed_count
                closed_count += 1

        class FakeOpenAI:
            def __init__(self, **kw):
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=lambda **ckw: SlowStream())
                )

        import openai
        monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
        monkeypatch.setattr(llm.time, "sleep", lambda s: None)

        # 每次调用 monotonic 递增 100s，立即触发 hard_timeout_s=50
        clock = iter([0.0, 100.0] * 10)
        monkeypatch.setattr(llm.time, "monotonic", lambda: next(clock))

        with pytest.raises(TimeoutError, match="超硬上限"):
            llm._call_openai_compat(
                {
                    "key_env": "TEST_KEY",
                    "model": "gemini-4-neon",
                    "hard_timeout_s": 50.0,
                },
                "sys", "usr", 256, print_stream=False, role_name="混音师",
            )
        assert closed_count == 1  # 同一调用的硬截止时间已到，不再重复尝试

    def test_stream_wait_emits_heartbeat_log(self, monkeypatch, capsys):
        class HeartbeatStream:
            def __iter__(self):
                time.sleep(0.04)
                yield _chunk("ok")

        class FakeOpenAI:
            def __init__(self, **kw):
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=lambda **ckw: HeartbeatStream())
                )

        import openai
        monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
        monkeypatch.setattr(llm, "_append_token_audit", lambda *a, **kw: None)

        out = llm._call_openai_compat(
            {
                "key_env": "TEST_KEY",
                "model": "gemini-4-neon",
                "heartbeat_log_s": 0.01,
                "hard_timeout_s": 1.0,
            },
            "sys", "usr", 256, print_stream=False, role_name="混音师",
        )
        assert out == "ok"
        assert "[llm_wait]" in capsys.readouterr().err


class TestMusicDirectorContractAlignment:
    def test_aggregation_uses_registered_structure_in_actual_prompt(self, tmp_path, monkeypatch):
        from engine import wiring_audit
        from suno_compiler import main as director

        captured = []
        monkeypatch.setattr(director, "build_system_prompt", lambda *a, **kw: "system")
        monkeypatch.setattr(director, "read_input_files", lambda paths: "upstream")
        monkeypatch.setattr(director, "resolve_project_music_policy", lambda project: {
            "values": {
                "style_hard_chars": {"value": 1000},
                "style_target_chars": {"value": 900},
            },
        })
        monkeypatch.setattr(director, "format_music_policy", lambda policy: "")
        monkeypatch.setattr(director, "load_rule_block", lambda refs: ("", "none"))
        monkeypatch.setattr(director, "load_genre_primitive_block", lambda *a: ("", "none"))
        monkeypatch.setattr(director, "load_genre_skill_block", lambda *a: ("", "none"))

        def capture_call(system_prompt, user_prompt, *args, **kwargs):
            captured.append(user_prompt)
            return 0

        monkeypatch.setattr(director, "_call_and_write", capture_call)
        role = SimpleNamespace(rule_refs=[])
        assert director._run_aggregation("demo", "汇编", [], role) == 0
        structure = wiring_audit.render_prompt_structure("final-Suno-prompt")
        assert structure in captured[-1]
        assert "### Exclude Styles" in captured[-1]
        assert "Vocal + No-list 不可删" not in captured[-1]

        # 修改登记数据后再装配一次，证明运行路径读取登记表，而非只通过源码字面量检查。
        override = tmp_path / "prompt_contracts.yaml"
        override.write_text(
            "contracts:\n  - artifact: final-Suno-prompt\n"
            "    prompt_structure: 'CONTRACT_OVERRIDE_MARKER'\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(wiring_audit, "_PROMPT_CONTRACTS_PATH", override)
        assert director._run_aggregation("demo", "汇编", [], role) == 0
        assert "CONTRACT_OVERRIDE_MARKER" in captured[-1]
        assert structure not in captured[-1]

    def test_aggregation_prompt_matches_three_field_contract(self):
        src = (
            Path(__file__).resolve().parents[2] / "skills" / "suno_compiler" / "main.py"
        ).read_text(encoding="utf-8")
        assert "Vocal + No-list 不可删" not in src
        assert "render_prompt_structure" in src

    def test_registered_sample_mutation_is_rejected_by_real_lint(self, tmp_path: Path, monkeypatch):
        from engine import artifact_check, wiring_audit

        contract = next(c for c in wiring_audit.load_prompt_contracts()
                        if c["artifact"] == "final-Suno-prompt")
        sample = contract["sample_content"]
        assert "### Exclude Styles" in sample
        broken = sample.replace("### Exclude Styles", "### Exclusions")
        monkeypatch.setattr(
            "engine.music_policy_bridge.resolve_project_music_policy",
            lambda proj: {"values": {"style_hard_chars": {"value": 1000}}},
        )
        target = tmp_path / "final-Suno-prompt.md"
        target.write_text(broken, encoding="utf-8")
        issues = artifact_check._LINTS[contract["expected_lint"]](
            broken, project="contract-test", path=target,
        )
        assert issues, "删除契约必需字段必须被真实 lint 拒绝"

    def test_three_field_sample_passes_real_vault_lyrics_audit(self, tmp_path: Path):
        script = VAULT_ROOT / "00-系统" / "可执行技能" / "lyrics-audit" / "scripts" / "lyrics_audit.py"
        if not script.is_file():
            pytest.skip("vault lyrics_audit.py 不存在")
        spec = importlib.util.spec_from_file_location("vault_lyrics_audit_test", script)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        sample = tmp_path / "final-Suno-prompt.md"
        sample.write_text(
            "# final-Suno-prompt\n\n"
            "## 1. 使用指引\n- 模型：v6\n\n"
            "## 2. Style\n```\nWarm indie folk ballad, acoustic guitar, intimate male vocal, 84 BPM\n```\n\n"
            "### Exclude Styles\n```\nhard rock, metal, screeching synth\n```\n\n"
            "## 3. Lyrics\n```\n[Intro - acoustic guitar only, no vocals]\n\n"
            "[Verse 1]\n风吹过山坡的树梢\n\n"
            "[Chorus]\n我们在光里慢慢奔跑\n\n"
            "[Outro - fade out, no vocals]\n```\n",
            encoding="utf-8",
        )
        res = module.validate_prompt_lyrics(str(sample))
        assert res.get("valid") is True, res

    def test_all_registered_prompt_contract_samples_pass_real_lint(self, tmp_path: Path, monkeypatch):
        """数据驱动：遍历 prompt_contracts.yaml 所有登记条目，用真实注册 lint 验通样例。"""
        from engine import artifact_check, wiring_audit

        contracts = wiring_audit.load_prompt_contracts()
        assert contracts, "prompt_contracts.yaml 至少应有 1 条契约登记"
        monkeypatch.setattr(
            "engine.music_policy_bridge.resolve_project_music_policy",
            lambda proj: {"values": {"style_hard_chars": {"value": 1000}}},
        )
        checked = 0
        for entry in contracts:
            sample_text = entry.get("sample_content")
            lint_name = entry.get("expected_lint")
            if not sample_text or not lint_name:
                continue
            fn = artifact_check._LINTS.get(lint_name)
            assert fn is not None, f"契约 lint '{lint_name}' 未在 _LINTS 注册"
            sample_path = tmp_path / f"{entry['artifact']}.md"
            if lint_name == "se_backend_index":
                (tmp_path / "给后端-T01.md").write_text("# 实现用户登录接口", encoding="utf-8")
            sample_path.write_text(sample_text, encoding="utf-8")
            issues = fn(sample_text, project="contract-test", path=sample_path)
            assert issues == [], f"{entry['role']}/{entry['artifact']} 契约样例未通过 {lint_name}：{issues}"
            checked += 1
        assert checked >= 1

    def test_se_registered_lints_reject_broken_outputs(self):
        from engine import artifact_check

        # 1. se_tech_lead_brief：缺合法 project_type 必须拒绝
        bad_brief = "---\ntype: tech-lead-brief\nproject_type: invalid\n---\n# 给技术主管\n- T01\n"
        assert artifact_check._LINTS["se_tech_lead_brief"](bad_brief)

        # 2. se_backend_index：既非跳过又缺任务清单表头必须拒绝
        bad_index = "# 给后端-索引\n\n随便写一段没有表格的正文\n"
        assert artifact_check._LINTS["se_backend_index"](bad_index)

        # 3. se_api_contract：既无 HTTP 端点又未显式声明无 API 必须拒绝
        bad_api = "# 说明文档\n\n这里只写了背景介绍，没有任何路径或方法说明。\n"
        assert artifact_check._LINTS["se_api_contract"](bad_api)


def test_compat_stream_diagnostics_separate_empty_from_missing_files(monkeypatch):
    from types import SimpleNamespace as NS
    import openai
    from engine import llm

    events, audits = [], []
    monkeypatch.setattr(llm, "_append_token_audit", lambda level, reason, data: audits.append(data))
    endpoint = NS(create=lambda **kw: iter(events))
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: NS(chat=NS(completions=endpoint)))

    def call():
        return llm._call_openai_compat(
            {"key_env": "TEST_KEY", "model": "offline", "supports_reasoning_effort": True},
            "sys", "usr", 16384, False, reasoning_effort="low",
        )

    def chunk(text, end, **kw):
        return NS(choices=[NS(delta=NS(content=text, **kw), finish_reason=end)])

    # 上限沿用作曲角色设置，模拟先发结束标记，最后才单发用量。
    events.extend([chunk(None, "length", reasoning_content="PRIVATE"),
                   NS(choices=[], usage=NS(prompt_tokens=10, completion_tokens=8,
                       completion_tokens_details=NS(reasoning_tokens=8)))])
    with pytest.raises(RuntimeError, match="empty_response.*length"):
        call()
    assert len(audits) == 1 and "PRIVATE" not in str(audits)
    assert audits[-1]["finish_reason"] == "length"
    assert audits[-1]["reasoning_tokens"] == 8
    assert audits[-1]["reasoning_effort"] == "low"
    assert audits[-1]["response_kind"] == "reasoning_only"

    for stream, kind in [([], "empty"), ([chunk(" ", "stop")], "whitespace"),
                         ([chunk(None, "content_filter")], "filtered"),
                         ([chunk(None, "stop", refusal="PRIVATE")], "refused")]:
        events[:] = stream
        with pytest.raises(RuntimeError, match="empty_response"):
            call()
        assert audits[-1]["response_kind"] == kind
        assert audits[-1]["reasoning_tokens"] is None
        assert "PRIVATE" not in str(audits)
    events[:] = [chunk("partial", None), NS(choices=[NS(delta=None, finish_reason="length")])]
    assert call() == "partial"
    assert audits[-1]["finish_reason"] == "length"
    assert audits[-1]["response_kind"] == "text"
