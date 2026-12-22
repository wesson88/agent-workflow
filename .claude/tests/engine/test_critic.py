"""Unit tests for graph/critic.py alignment with role_runner / discussion."""
from __future__ import annotations

from types import SimpleNamespace

from engine import role_runner
from engine.graph import critic


def test_critique_applies_adapter_model_vision_and_forwards_budget_and_effort(monkeypatch, tmp_path):
    fake_role = SimpleNamespace(
        name="批判者",
        domain="通用",
        style="犀利",
        body="评审职责",
        model="codex-astra",
        max_tokens=8192,
        budget_input_tokens=80000,
        reasoning_effort="high",
        vision_inputs=("frames/a.png",),
    )
    captured = {}
    vision_called = {}

    monkeypatch.setattr(critic, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(critic, "load_role", lambda _: fake_role)
    monkeypatch.setattr(critic, "load_domain_adapter", lambda *_: ("\n\n## 域视角", "video"))
    monkeypatch.setattr(
        critic,
        "load_domain_adapter_meta",
        lambda *_: {"model": "gemini-3.6-flash", "vision_inputs": ["frames/b.png", "frames/a.png"]},
    )

    def fake_prepare_vision(domain, project, entries):
        vision_called.update({"domain": domain, "project": project, "entries": entries})
        return ([{"kind": "image", "label": "frame1"}], "## 视觉附件\n- [附件 1] frame1\n\n")

    monkeypatch.setattr(role_runner, "prepare_vision_inputs", fake_prepare_vision)

    def fake_call_llm(sys_p, usr_p, **kwargs):
        captured["system"] = sys_p
        captured["user"] = usr_p
        captured.update(kwargs)
        return "评分: 88/100\n## 问题单\n- [P2] 细节 · 可微调 · 调整措辞"

    monkeypatch.setattr(critic, "call_llm", fake_call_llm)

    doc_path = tmp_path / "10-项目" / "video" / "demo" / "脚本.md"
    score, text = critic.critique("批判者", "视频编剧", "demo", "video", {doc_path: "镜头内容"}, 1)

    assert score == 88
    assert "88/100" in text
    assert captured["model"] == "gemini-3.6-flash"
    assert captured["max_tokens"] == 8192
    assert captured["input_budget"] == 80000
    assert captured["role_name"] == "批判者"
    assert captured["reasoning_effort"] == "high"
    assert captured["attachments"] == [{"kind": "image", "label": "frame1"}]
    assert "## 视觉附件" in captured["user"]
    assert vision_called == {
        "domain": "video",
        "project": "demo",
        "entries": ["frames/a.png", "frames/b.png"],
    }


def test_critique_falls_back_to_role_model_without_vision(monkeypatch, tmp_path):
    fake_role = SimpleNamespace(
        name="批判者",
        domain="通用",
        style="犀利",
        body="评审职责",
        model="codex-astra",
        max_tokens=4096,
        budget_input_tokens=80000,
        reasoning_effort=None,
        vision_inputs=(),
    )
    captured = {}

    monkeypatch.setattr(critic, "VAULT_ROOT", tmp_path)
    monkeypatch.setattr(critic, "load_role", lambda _: fake_role)
    monkeypatch.setattr(critic, "load_domain_adapter", lambda *_: ("", None))
    monkeypatch.setattr(critic, "load_domain_adapter_meta", lambda *_: {})

    def fake_call_llm(sys_p, usr_p, **kwargs):
        captured.update(kwargs)
        return "评分: 82/100\n## 问题单\n"

    monkeypatch.setattr(critic, "call_llm", fake_call_llm)

    score, _ = critic.critique("批判者", "架构师", "demo", "se", {}, 0)
    assert score == 82
    assert captured["model"] == "codex-astra"
    assert captured["input_budget"] == 80000
    assert captured["reasoning_effort"] is None
    assert "attachments" not in captured
