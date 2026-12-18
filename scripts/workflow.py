#!/usr/bin/env python3
"""Workflow CLI — 30 秒上手：list / show / start / status / approve / lint。

默认走 HTTP（AICP_API_BASE，默认 http://127.0.0.1:8765，trust_env=False 不读代理）；
lint 子命令本地加载 YAML 校验（含前向引用静态检查），不依赖服务。

用法示例（用 .venv 的 python，系统 python3 需 3.10+，入口有版本守卫）：
  .venv/bin/python scripts/workflow.py lint java-ut-repair
  .venv/bin/python scripts/workflow.py list
  .venv/bin/python scripts/workflow.py start java-ut-repair --set user_message="UT 挂了" --set project_path=/tmp/demo
  .venv/bin/python scripts/workflow.py status <execution_id>
  .venv/bin/python scripts/workflow.py approve <execution_id> --decision approve --reason "看起来没问题"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

# 蔚 2026-11-08 N1：macOS 自带 python3 是 3.9.x，撞 src 的 PEP 604 语法
# （settings.py 模块级 `str | None`）会裸 traceback TypeError——入口先守卫给人话。
if sys.version_info < (3, 10):
    print(
        "[workflow] ERROR: 需要 Python 3.10+（当前 "
        f"{sys.version_info.major}.{sys.version_info.minor}）——"
        "请用 .venv/bin/python scripts/workflow.py ... 或升级 Python",
        file=sys.stderr,
    )
    raise SystemExit(1)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402

BASE = os.environ.get("AICP_API_BASE", "http://127.0.0.1:8765").rstrip("/")


def _client() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=30.0, trust_env=False)


def _print(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _request(method: str, path: str, json_body: dict | None = None) -> int:
    try:
        with _client() as client:
            resp = client.request(method, path, json=json_body)
    except httpx.HTTPError as exc:
        print(f"[workflow] ERROR: 无法连接 {BASE}（{exc}）；服务起了吗？")
        return 1
    body = resp.json() if resp.content else {}
    _print(body)
    if resp.status_code >= 400:
        print(f"[workflow] HTTP {resp.status_code}", file=sys.stderr)
        return 1
    return 0


def _fetch(method: str, path: str, json_body: dict | None = None) -> tuple[dict | None, int]:
    """摘要模式专用：返回 (body, exit_code)——非 2xx/连接失败自带 stderr 输出。"""
    try:
        with _client() as client:
            resp = client.request(method, path, json=json_body)
    except httpx.HTTPError as exc:
        print(f"[workflow] ERROR: 无法连接 {BASE}（{exc}）；服务起了吗？")
        return None, 1
    if resp.status_code >= 400:
        print(f"[workflow] HTTP {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
        return None, 1
    return (resp.json() if resp.content else {}), 0


#: 蔚 2026-11-02 P2-5：失败步「怎么查」话术（按 error_code 分流）
HOWTO = {
    "UPSTREAM_HTTP": "上游接口报错——看「原因」里的 detail；目标服务起没起、路径对不对",
    "TIMEOUT": "该步超时——查工作流里该步的 timeout_seconds 与上游响应时长",
    "STEP_LOGIC": "业务前置条件不满足——看「原因」里的说明，修触发上下文或数据",
}


def _humanize_detail(raw: str | None) -> str:
    """error_detail 可能是上游裸 JSON——抠出 detail/message 字段给人读
    （蔚 11-02 实测样本：loop executable not found 的提示就藏在 detail 里）。"""
    text = raw or ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            text = str(parsed.get("detail") or parsed.get("message") or text)
    except (ValueError, TypeError):
        pass
    # 蔚 2026-11-24 P3-1 顺手清：异常类名前缀（StepError: 等）漏进人话——剥掉
    text = re.sub(r"^(?:[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)):\s*", "", text)
    return text[:200]


def _howto_for(step: dict) -> str:
    """蔚 2026-11-17 N3：loop-not-found 对症话术——error_code 只是 UPSTREAM_HTTP，
    detail 里却写着 loop executable not found + AICP_LOOP_EXECUTABLE 覆盖提示；
    通用「目标服务起没起」会误导排查方向。与 preflight 同口径。"""
    detail = _humanize_detail(step.get("error_detail") or step.get("error"))
    if "loop" in detail.lower() and ("not found" in detail.lower() or "executable" in detail.lower()):
        return (
            "loop 可执行缺失——设 AICP_LOOP_EXECUTABLE 指向有效 loop 路径"
            "（preflight 同口径：PATH 找 loop，或 brew install maven / loop run --maven 指定）"
        )
    # 蔚 2026-11-30 P3-C：STEP_LOGIC 的通用话术是零信息回环——reason 行（StepError
    # 人话）已含对症指引时省略「怎么查」行。N4 的 discovery 指引句（需要 target/
    # surefire-reports…或先跑一次 mvn test）与 StepError 自带修法皆属此类。
    if (step.get("error_code") or "") == "STEP_LOGIC":
        detail = _humanize_detail(step.get("error_detail") or step.get("error"))
        if any(marker in detail for marker in ("需要", "或先", "先跑", "建议", "设 ")):
            return ""
    return HOWTO.get(step.get("error_code") or "?", "看 error/error_detail 与上游服务日志")


def _render_status_summary(body: dict) -> None:
    """蔚 2026-11-02 P3-2：默认摘要——一行总览 + 非 PENDING 步骤；--json 才全量。"""
    steps = body.get("step_results") or []
    non_pending = [s for s in steps if s.get("status") != "PENDING"]
    marks = {"DONE": "✓", "FAILED": "✗", "SKIPPED": "－", "RUNNING": "▶"}
    # 蔚 2026-12-12 N3：终态拆计——SKIPPED 计入「推进」给全跑完假象（FAILED
    # run 4✓1✗3－却显示「已推进 8/8」）；非终态维持「已推进 N/M」口径
    status_value = str(body.get("status") or "")
    if status_value in ("COMPLETED", "FAILED", "CANCELLED", "REJECTED"):
        done_n = sum(1 for s in non_pending if s.get("status") == "DONE")
        failed_n = sum(1 for s in non_pending if s.get("status") == "FAILED")
        skipped_n = sum(1 for s in non_pending if s.get("status") == "SKIPPED")
        progress = f"已结 {len(non_pending)}/{len(steps)}（✓{done_n} ✗{failed_n} －{skipped_n}）"
    else:
        progress = f"已推进 {len(non_pending)}/{len(steps)} 步"
    print(
        f"{body.get('execution_id')} · {body.get('status')} ·"
        f" 当前步 {body.get('current_step') or '-'} · {progress}"
    )
    for s in non_pending:
        line = f"  {marks.get(s.get('status'), '?')} {str(s.get('step_id')):<14} {s.get('status')}"
        if s.get("duration_ms") is not None:
            line += f" · {s['duration_ms']}ms"
        print(line)
        # 蔚 2026-12-06 P3-A''：notify 终态回执随步骤行可见（回执 + 原因首行）——
        # 放行人在 status 里直接看到「放行后发生了什么」，不必翻 --json
        outputs = s.get("outputs") or {}
        if s.get("status") == "DONE" and outputs.get("receipt"):
            # 蔚 2026-12-18 N3'：空理由省略「 · 」分隔符——行尾悬空中点纯渲染
            # 瑕疵（JSON 本体不动，reason_first_line 空串照落）
            reason = str(outputs.get("reason_first_line") or "")
            print(f"      └ 回执：{outputs['receipt']} · {reason}" if reason else f"      └ 回执：{outputs['receipt']}")
        if s.get("status") == "FAILED":
            code = s.get("error_code") or "?"
            status = s.get("http_status")
            suffix = f" {status}" if status else ""
            print(f"      └ 原因 [{code}{suffix}]: {_humanize_detail(s.get('error_detail') or s.get('error'))}")
            howto = _howto_for(s)
            if howto:
                print(f"      └ 怎么查: {howto}")
    if body.get("status") == "WAITING_FOR_APPROVAL":
        # 蔚 2026-11-30 P3-A：闸门透出置信度/来源——discovery 降级 0.7（txt-only、
        # 可能 mock 喂的）时人不能盲批。context.discovery 已随 to_dict 出仓，此处
        # 默认补一行审批依据（对全部工作流通用，优于 yaml plan_template 占位）。
        disc = ((body.get("context") or {}).get("discovery") or {})
        if disc:
            conf = disc.get("discovery_confidence")
            summary = [ln for ln in str(disc.get("failure_summary") or "").splitlines() if ln.strip()]
            note = f" · {summary[0][:80]}" if summary else ""
            print(f"⏸ 审批依据：置信度 {conf}{note}")
        # 蔚 2026-12-06 P3-B''：闸门口复现 preflight 警告——start 说「放行后必失败」，
        # 闸门处不能失忆（审批人 ≠ start 人 = 盲放必败局）；context 随实例走
        warning = (body.get("context") or {}).get("preflight_warning")
        if warning:
            print(f"⚠ 闸门预警：{warning}")
        print("⏸ 等待审批：workflow.py approve <execution_id> --decision approve --reason '...'")


def _local_short(iso: str | None) -> str:
    """蔚 2026-11-30 P3-B：UTC ISO 原始串（+00:00 带微秒）对人眼不友好——
    北京 10:07 显示成 02:07。本地时区短格式；--json 路径早退保留全量原始值。"""
    if not iso:
        return "?"
    try:
        from datetime import datetime, timezone

        parsed = datetime.fromisoformat(str(iso))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone().strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(iso)


def cmd_history(args: argparse.Namespace) -> int:
    # 蔚 2026-12-06 P3-C''：执行历史可见化——此前只有 latest_run 一笔，旧执行必须
    # 已知 execution_id 才能查。历史行复用 _local_short 本地短时间。
    path = f"/api/v1/workflows/{args.workflow_name}/executions"
    if args.json:
        return _request("GET", path)
    body, code = _fetch("GET", path)
    if code == 0:
        executions = body.get("executions", [])
        if not executions:
            print(f"[workflow] {args.workflow_name} 无执行记录")
            return 0
        for ex in executions:
            print(
                f"{ex.get('execution_id')} · {ex.get('status')} · {_local_short(ex.get('updated_at'))}"
            )
    return code


def cmd_list(args: argparse.Namespace) -> int:
    if args.json:
        return _request("GET", "/api/v1/workflows")
    body, code = _fetch("GET", "/api/v1/workflows")
    if code == 0:
        for wf in body.get("workflows", []):
            latest = wf.get("latest_run")
            if latest:
                print(
                    f"{str(wf.get('name', '?')):<18}"
                    f" 最近: {latest.get('execution_id')} · {latest.get('status')} · {_local_short(latest.get('updated_at'))}"
                )
            else:
                print(f"{str(wf.get('name', '?')):<18} 最近: 无执行记录")
    return code


def cmd_show(args: argparse.Namespace) -> int:
    return _request("GET", f"/api/v1/workflows/{args.name}")


def cmd_start(args: argparse.Namespace) -> int:
    trigger: dict[str, str] = {}
    for item in args.set or []:
        if "=" not in item:
            print(f"[workflow] ERROR: --set 需要 k=v 形式，收到 {item!r}")
            return 2
        key, value = item.split("=", 1)
        trigger[key] = value
    payload = {"workflow_name": args.name, "trigger_context": trigger}
    if args.json:
        return _request("POST", "/api/v1/workflow/start", payload)
    body, code = _fetch("POST", "/api/v1/workflow/start", payload)
    if code == 0:
        print(f"{body.get('execution_id')} · {body.get('status')}")
        if body.get("idempotent_reuse"):
            print("  （幂等复用：同 trigger 已有实例，未重复启动）")
        if body.get("restarted_from"):
            print(f"  ↻ 终态重开：上一实例 {body['restarted_from']} 已 FAILED/CANCELLED，本实例为新执行")
        if body.get("warning"):
            print(f"  ⚠ {body['warning']}")
        print("  下一步：workflow.py status <execution_id>；到审批闸门时 approve <id> --decision approve")
    return code


def cmd_status(args: argparse.Namespace) -> int:
    if args.json:
        return _request("GET", f"/api/v1/workflow/{args.execution_id}")
    body, code = _fetch("GET", f"/api/v1/workflow/{args.execution_id}")
    if code == 0:
        _render_status_summary(body)
        return code
    # 蔚 2026-12-18 N1'：工作流名误喂 status 的回落——history/list/show 都吃
    # 工作流名，status 只吃 execution_id；报错「run not found: <名>」误导为
    # 「工作流不存在」。非 wf- 执行号形态且未命中时，按工作流名取最新执行
    # （DB updated_at DESC）续查；无执行则指路话术。
    if not args.execution_id.startswith("wf-"):
        hist, hist_code = _fetch("GET", f"/api/v1/workflows/{args.execution_id}/executions")
        executions = []
        if hist_code == 0 and isinstance(hist, dict):
            executions = hist.get("executions") or []
        if executions:
            latest = str(executions[0].get("execution_id") or "")
            if latest:
                print(f"[workflow] {args.execution_id} 非执行号——按工作流名取最新执行 {latest}")
                body2, code2 = _fetch("GET", f"/api/v1/workflow/{latest}")
                if code2 == 0:
                    _render_status_summary(body2)
                return code2
        eprint(f"[workflow] execution_id 未找到：{args.execution_id}（不是执行号，也不是有执行的工作流）")
        eprint("        用 workflow.py history <工作流名> 查最近执行，或 status <wf-执行号>")
        return code if code != 0 else 1
    return code


def cmd_approve(args: argparse.Namespace) -> int:
    payload = {"decision": args.decision, "reason": args.reason}
    path = f"/api/v1/workflow/{args.execution_id}/approve"
    if args.json:
        return _request("POST", path, payload)
    body, code = _fetch("POST", path, payload)
    if code == 0:
        # 蔚 2026-11-08 N3：approve 摘要化——P3-2 只覆盖了 start/status，
        # approve 回 4KB 全量 JSON 刷屏是漏网之鱼；与 start/status 同款三行
        print(f"{body.get('execution_id')} · {body.get('status')} · 已记录决策 {args.decision}")
        # 蔚 2026-12-06 P3-B''：approve 输出复现闸门预警（与 status 同口径）
        approve_warning = (body.get("context") or {}).get("preflight_warning")
        if approve_warning:
            print(f"⚠ 闸门预警：{approve_warning}")
        if body.get("warning"):
            print(f"  ⚠ {body['warning']}")
        if args.decision == "approve":
            print("  下一步：workflow.py status <execution_id> 看推进；失败步带 原因/怎么查")
        else:
            print("  下一步：REJECTED 为终态，余步 SKIPPED——修正后可换 trigger 重开")
    return code


def cmd_cancel(args: argparse.Namespace) -> int:
    payload = {"reason": args.reason}
    path = f"/api/v1/workflow/{args.execution_id}/cancel"
    if args.json:
        return _request("POST", path, payload)
    body, code = _fetch("POST", path, payload)
    if code == 0:
        # 蔚 2026-11-17 N2：cancel 摘要化——与 start/status/approve 同款（此前 4KB 刷屏漏网）
        print(f"{body.get('execution_id')} · {body.get('status')} · cancel_reason={args.reason or '-'}")
        print("  下一步：list 看其余实例；同 trigger 重发 start 会因终态重开直起新执行")
    return code


def cmd_lint(args: argparse.Namespace) -> int:
    from personal_ai_control_plane.workflow.loader import (
        WorkflowLoadError,
        load_workflow,
    )

    try:
        defn = load_workflow(args.name)
    except (WorkflowLoadError, FileNotFoundError) as exc:
        print(f"[lint] ERROR: {exc}")
        return 1
    print(f"[lint] OK: {defn.name} v{defn.version} — {len(defn.steps)} steps, {len(defn.triggers)} triggers")
    for step in defn.steps:
        marker = " (requires_approval)" if step.requires_approval else ""
        print(f"  - {step.id} [{step.type}]{marker}")
    # 蔚 2026-11-02 P3-4：preflight（与 start 端同口径）——审批注意力别浪费在必败局上
    # 蔚 2026-11-08 N2：文案分两支——变量已设但路径不存在 ≠ 变量未设，
    # 已设还说「未设」是自相矛盾（真机取证实锤）
    import shutil
    if any(step.type == "forgeloop" for step in defn.steps):
        raw = os.environ.get("AICP_LOOP_EXECUTABLE")
        executable = raw if raw else "loop"
        if shutil.which(executable) is None:
            if raw:
                print(
                    f"[lint] ⚠ preflight: forgeloop 需要 '{raw}' 可执行，"
                    "AICP_LOOP_EXECUTABLE 已设但该路径不存在/不可执行——运行到该步必失败"
                )
            else:
                print(
                    "[lint] ⚠ preflight: forgeloop 需要 'loop' 可执行，"
                    "PATH 未找到且 AICP_LOOP_EXECUTABLE 未设——运行到该步必失败"
                )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="workflow", description="WorkMesh Workflow CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("history", help="列出工作流的全部执行历史（DB 全量按名过滤）")
    p.add_argument("workflow_name")
    p.add_argument("--json", action="store_true", help="全量 JSON 输出")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("list", help="列出全部工作流定义 + 最近执行摘要")
    p.add_argument("--json", action="store_true", help="全量 JSON 输出")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="查看单个工作流定义")
    p.add_argument("name")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("start", help="启动工作流（幂等：同 trigger 重放返回原 execution_id）")
    p.add_argument("name")
    p.add_argument("--set", action="append", metavar="k=v", help="trigger_context 字段，可重复")
    p.add_argument("--json", action="store_true", help="全量 JSON 输出")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("status", help="查询执行实例（默认摘要：一行总览 + 非 PENDING 步骤）")
    p.add_argument("execution_id")
    p.add_argument("--json", action="store_true", help="全量 JSON（含 inputs/outputs/PENDING 骨架）")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("approve", help="审批（approve/reject，仅 WAITING_FOR_APPROVAL 态；默认三行摘要）")
    p.add_argument("execution_id")
    p.add_argument("--decision", choices=["approve", "reject"], default="approve")
    p.add_argument("--reason", default=None)
    p.add_argument("--json", action="store_true", help="全量 JSON（含 context/step_results）")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("cancel", help="取消 live 实例（默认三行摘要，--json 全量）")
    p.add_argument("execution_id")
    p.add_argument("--reason", default="")
    p.add_argument("--json", action="store_true", help="全量 JSON（含 context/step_results）")
    p.set_defaults(func=cmd_cancel)

    p = sub.add_parser("lint", help="本地校验 YAML（含前向引用静态检查），无需服务")
    p.add_argument("name")
    p.set_defaults(func=cmd_lint)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
