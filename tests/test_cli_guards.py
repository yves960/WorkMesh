

def test_status_workflow_name_fallback(monkeypatch, capsys):
    """蔚 2026-12-18 N1'：status 吃工作流名 → 回落最新执行（误导性 404 修复）。"""
    import argparse
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "wf_cli_n1", Path(__file__).parents[1] / "scripts" / "workflow.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    calls = []

    def fake_fetch(method, path, payload=None):
        calls.append(path)
        if path == "/api/v1/workflow/java-ut-repair":
            return None, 404
        if path == "/api/v1/workflows/java-ut-repair/executions":
            return {"executions": [{"execution_id": "wf-20261218-abc", "status": "COMPLETED"}]}, 0
        if path == "/api/v1/workflow/wf-20261218-abc":
            return {"execution_id": "wf-20261218-abc", "status": "COMPLETED", "step_results": []}, 0
        return None, 404

    monkeypatch.setattr(mod, "_fetch", fake_fetch)
    args = argparse.Namespace(json=False, execution_id="java-ut-repair")
    code = mod.cmd_status(args)
    captured = capsys.readouterr()
    assert code == 0
    assert "按工作流名取最新执行 wf-20261218-abc" in captured.out
    assert "/api/v1/workflows/java-ut-repair/executions" in calls


def test_receipt_empty_reason_no_dangling_separator():
    """蔚 2026-12-18 N3'：空理由回执无悬空中点（带理由路径逐字不变）。"""
    import contextlib
    import importlib.util
    import io
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "wf_cli_n3", Path(__file__).parents[1] / "scripts" / "workflow.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    body_empty = {
        "execution_id": "wf-x",
        "status": "REJECTED",
        "step_results": [
            {"status": "DONE", "step_id": "notify", "outputs": {"receipt": "🚫 Workflow t REJECTED", "reason_first_line": ""}},
        ],
    }
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod._render_status_summary(body_empty)
    line = [l for l in buf.getvalue().splitlines() if "回执" in l][0]
    assert line.rstrip().endswith("REJECTED")
    assert "·" not in line

    body_with = {
        "execution_id": "wf-y",
        "status": "REJECTED",
        "step_results": [
            {"status": "DONE", "step_id": "notify", "outputs": {"receipt": "🚫 Workflow t REJECTED", "reason_first_line": "预算不足"}},
        ],
    }
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        mod._render_status_summary(body_with)
    line2 = [l for l in buf2.getvalue().splitlines() if "回执" in l][0]
    assert "REJECTED · 预算不足" in line2
