from engine.artifact_check import _LINTS
from technical_lead import main as lead

api = _LINTS["se_api_contract"]
index = _LINTS["se_backend_index"]
fe_index = _LINTS["se_frontend_index"]
brief = _LINTS["se_tech_lead_brief"]


def test_api_checks_each_endpoint():
    complete = "# API契约\nPOST /login\n请求：账号\n响应：token\n错误码：401\n"
    assert not api(complete)
    assert api("# API契约\n接口待补充")
    assert api(complete + "GET /users\n请求：无\n响应：列表")
    assert not api("# API契约\n无 API")
    assert not api("# API契约\n无对外接口。原因：纯 CLI。")
    assert api("# API契约\n无 API\nPOST /login")
    assert not api("# API契约\nrpc Login(User) returns (Token)\n错误：UNAUTHENTICATED")


def test_brief_requires_task_and_acceptance():
    header = "---\nproject_type: backend-only\n---\n"
    assert brief(header + "待补充")
    assert brief(header + "T01 实现登录")
    assert not brief(header + "T01 实现登录，验收：无效输入被拒绝")
    assert brief(header + "T01 实现登录，验收：无效输入被拒绝\nT02 实现查询")


def test_engine_produced_skips(tmp_path):
    stub = lead._write_skip_stub(tmp_path, "后端", "frontend-only")
    assert not index(stub.read_text(encoding="utf-8"), path=stub)
    assert not index(lead._render_index_md("后端", "demo", [], "纯前端项目"))
    assert index("# 请勿跳过单测")
    assert index("# 无后端任务")


def test_task_index_uses_only_declared_rows(tmp_path):
    path = tmp_path / "给后端-索引.md"
    body = lead._render_index_md("后端", "demo", [
        dict(id="T05a", title="跳过空输入，参考 T99", estimate_hours=1, depends_on=[])])
    assert index(body, path=path)
    (tmp_path / "给后端-T05a.md").write_text("# 处理空输入", encoding="utf-8")
    assert not index(body, path=path)
    assert index("## 任务清单\n| id | 标题 | 工时(h) | depends_on |\n")


def test_empty_labels_do_not_count_as_evidence():
    assert api("# API契约\nPOST /x\n请求体：\n响应体：\n错误码：")
    assert api("# API契约\nPOST /x\n请求：待补充\n响应：待定\n错误码：TODO")
    assert not api("# API契约\nPOST /x\n请求体：{}\n响应：列表\n错误码：INVALID_INPUT")


def test_skip_reason_from_producer_prompt():
    assert not index("# 无后端任务\n\n原因：此项目不含服务端业务")
    assert index("# 无后端任务\n\n原因：待补充")


def test_frontend_index_symmetric_lint_and_skips(tmp_path):
    stub = lead._write_skip_stub(tmp_path, "前端", "backend-only")
    assert not fe_index(stub.read_text(encoding="utf-8"), path=stub)
    assert not fe_index(lead._render_index_md("前端", "demo", [], "纯后端项目"))
    assert not fe_index("# 无前端任务\n\n原因：纯 CLI 项目")
    assert fe_index("# 无前端任务")
    assert fe_index("# 无前端任务\n\n原因：待补充")

    path = tmp_path / "给前端-索引.md"
    body = lead._render_index_md("前端", "demo", [
        dict(id="T02a", title="实现登录页，依赖 T99", estimate_hours=2, depends_on=[])])
    assert fe_index(body, path=path)
    (tmp_path / "给前端-T02a.md").write_text("# 实现登录页", encoding="utf-8")
    assert not fe_index(body, path=path)
    assert fe_index("---\nproject_type: backend-only\n---\n" + body, path=path)
