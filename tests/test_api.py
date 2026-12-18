from fastapi.testclient import TestClient

from personal_ai_control_plane.api import app


def test_health(tmp_path, monkeypatch):
    monkeypatch.setenv("AICP_ROOT", str(tmp_path))
    c = TestClient(app)
    r = c.get("/health")
    assert r.status_code == 200
    assert r.json()["version"] == "0.4.0"
    assert r.json()["principle"] == "bind_and_route_do_not_duplicate"


def test_workflow_history_unknown_flow_404():
    """蔚 2026-12-12 N1：history 未知工作流 404 对症——原裸调 load_workflow
    的 FileNotFoundError 直穿 500；无行且 YAML 缺才 404（与 show 口径一致）。"""
    from fastapi.testclient import TestClient

    c = TestClient(app)
    resp = c.get("/api/v1/workflows/no-such-flow-xyz/executions")
    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "no-such-flow-xyz" in detail
    assert "未找到工作流" in detail
    assert "已删" not in detail
