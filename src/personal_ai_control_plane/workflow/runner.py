"""Workflow runner: sequential step loop with per-step timeout + immediate
SQLite persistence on every state change.

Phase 1: strictly sequential (no parallel steps), no retry. A FAILED
non-optional step fails the whole instance and SKIPS the rest. External
approve/cancel flip instance.status between steps; the loop notices and
marks remaining steps SKIPPED.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from ..db import connect, init_db
from .loader import load_workflow
from .state import (
    StepResult,
    StepStatus,
    WorkflowInstance,
    WorkflowStatus,
    transition,
)
from .steps import STEP_REGISTRY, StepContext, StepError, render_inputs

#: Fallback timeout for steps that do not declare one (spec: timeouts enforced).
DEFAULT_STEP_TIMEOUT_SECONDS = 120

#: Statuses an external actor (approve/cancel) may have moved us to.
_HALTED_STATUSES = (WorkflowStatus.CANCELLED, WorkflowStatus.REJECTED)


def new_execution_id() -> str:
    """wf-YYYYMMDD-XXXXXX (UTC date + 6 lowercase hex chars, Task 1 style)."""
    stamp = datetime.now(UTC).strftime("%Y%m%d")
    return f"wf-{stamp}-{secrets.token_hex(3)}"


# ---------------------------------------------------------------------------
# Persistence (immediate, per change — never batched)
# ---------------------------------------------------------------------------

def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def persist_instance(instance: WorkflowInstance) -> None:
    init_db()
    with connect() as conn:
        conn.execute(
            "INSERT INTO workflow_runs (execution_id, workflow_name, status,"
            " trigger_source, trigger_context, context, started_at, updated_at, completed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(execution_id) DO UPDATE SET"
            " status = excluded.status, trigger_context = excluded.trigger_context,"
            " context = excluded.context, updated_at = excluded.updated_at,"
            " completed_at = excluded.completed_at",
            (
                instance.execution_id,
                instance.workflow_name,
                instance.status.value,
                str((instance.trigger_context or {}).get("source") or ""),
                _dump(instance.trigger_context),
                _dump(instance.context),
                _iso_or_none(instance.started_at),
                _iso_or_none(instance.updated_at),
                _iso_or_none(instance.completed_at),
            ),
        )


def persist_step_result(execution_id: str, step: StepResult) -> None:
    init_db()
    with connect() as conn:
        conn.execute(
            "INSERT INTO workflow_step_results (execution_id, step_id, step_index,"
            " status, inputs, outputs, error, error_code, http_status, error_detail,"
            " started_at, updated_at, duration_ms)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(execution_id, step_id) DO UPDATE SET"
            " status = excluded.status, inputs = excluded.inputs,"
            " outputs = excluded.outputs, error = excluded.error,"
            " error_code = excluded.error_code, http_status = excluded.http_status,"
            " error_detail = excluded.error_detail,"
            " started_at = excluded.started_at, updated_at = excluded.updated_at,"
            " duration_ms = excluded.duration_ms",
            (
                execution_id,
                step.step_id,
                step.step_index,
                step.status.value,
                _dump(step.inputs) if step.inputs is not None else None,
                _dump(step.outputs) if step.outputs is not None else None,
                step.error,
                step.error_code,
                step.http_status,
                step.error_detail,
                _iso_or_none(step.started_at),
                _iso_or_none(step.updated_at),
                step.duration_ms,
            ),
        )


def _iso_or_none(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=UTC).isoformat()


def _epoch_or_none(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def load_instance(execution_id: str) -> WorkflowInstance | None:
    """Rebuild a WorkflowInstance from SQLite (after restart / other process)."""
    init_db()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM workflow_runs WHERE execution_id = ?", (execution_id,)
        ).fetchone()
        if row is None:
            return None
        steps = conn.execute(
            "SELECT * FROM workflow_step_results WHERE execution_id = ?"
            " ORDER BY step_index",
            (execution_id,),
        ).fetchall()
    instance = WorkflowInstance(
        execution_id=row["execution_id"],
        workflow_name=row["workflow_name"],
        status=WorkflowStatus(row["status"]),
        trigger_context=json.loads(row["trigger_context"] or "{}"),
        context=json.loads(row["context"] or "{}"),
        step_results=[
            StepResult(
                step_id=s["step_id"],
                step_index=s["step_index"],
                status=StepStatus(s["status"]),
                inputs=json.loads(s["inputs"]) if s["inputs"] else None,
                outputs=json.loads(s["outputs"]) if s["outputs"] else None,
                error=s["error"],
                error_code=s["error_code"],
                http_status=s["http_status"],
                error_detail=s["error_detail"],
                started_at=_epoch_or_none(s["started_at"]),
                updated_at=_epoch_or_none(s["updated_at"]),
                duration_ms=s["duration_ms"],
            )
            for s in steps
        ],
        started_at=_epoch_or_none(row["started_at"]),
        updated_at=_epoch_or_none(row["updated_at"]),
        completed_at=_epoch_or_none(row["completed_at"]),
    )
    return instance


def create_instance(
    workflow_name: str, trigger_context: dict[str, Any], execution_id: str | None = None
) -> WorkflowInstance:
    """Build a PENDING instance (all steps PENDING) and persist it."""
    defn = load_workflow(workflow_name)
    execution_id = execution_id or new_execution_id()
    now = time.time()
    instance = WorkflowInstance(
        execution_id=execution_id,
        workflow_name=workflow_name,
        status=WorkflowStatus.PENDING,
        trigger_context=dict(trigger_context or {}),
        context={
            "trigger": dict(trigger_context or {}),
            "workflow": {"name": defn.name, "version": defn.version},
        },
        step_results=[
            StepResult(step_id=step.id, step_index=i) for i, step in enumerate(defn.steps)
        ],
        started_at=now,
        updated_at=now,
    )
    persist_instance(instance)
    for step in instance.step_results:
        persist_step_result(execution_id, step)
    return instance


# ---------------------------------------------------------------------------
# The main loop
# ---------------------------------------------------------------------------

def _mark(instance: WorkflowInstance, step: StepResult, status: StepStatus) -> None:
    step.status = status
    step.updated_at = time.time()
    instance.updated_at = step.updated_at
    persist_step_result(instance.execution_id, step)
    persist_instance(instance)


def _predecessors_ok(instance: WorkflowInstance, defn, index: int) -> bool:
    """May step[index] run? Every predecessor must be DONE (an optional
    predecessor that FAILED is treated as transparently skipped)."""
    for i in range(index):
        sr = instance.step_results[i]
        if sr.status is StepStatus.DONE:
            continue
        if sr.status is StepStatus.FAILED and defn.steps[i].optional:
            continue
        return False
    return True


async def run_workflow(instance: WorkflowInstance) -> WorkflowInstance:
    """Execute every step in order. Requires status == RUNNING.

    审批闸门（2026-10-26 P0-1）：
    - type == "approval" 的步在未获人工批准时把实例转入 WAITING_FOR_APPROVAL 并停住
      （步本身保持 PENDING，等 POST /approve 记录决策后置 DONE 并重新拉起本函数）；
    - requires_approval: true 的步执行前强制校验 context["approval"].decision == "approve"
      （双保险：即使 YAML 里漏了 approval 步，危险动作也不会自动跑）。
    重入安全：已 DONE/SKIPPED 的步直接跳过（approve 后 resume 复用本循环）。
    """
    if instance.status != WorkflowStatus.RUNNING:
        raise ValueError(
            f"run_workflow requires RUNNING instance, got {instance.status.value}"
        )
    defn = load_workflow(instance.workflow_name)

    for index, step_def in enumerate(defn.steps):
        result = instance.step_results[index]

        # resume 跳过：已完结的步不重跑（approve 后二次拉起时走到这里）
        if result.status in (StepStatus.DONE, StepStatus.SKIPPED):
            continue

        # External approve/cancel moved us out of RUNNING: stop, skip the rest.
        if instance.status in _HALTED_STATUSES:
            if result.status == StepStatus.PENDING:
                _mark(instance, result, StepStatus.SKIPPED)
            continue

        # A prior non-optional step not DONE (FAILED/SKIPPED) => SKIPPED.
        if not _predecessors_ok(instance, defn, index):
            if result.status == StepStatus.PENDING:
                _mark(instance, result, StepStatus.SKIPPED)
            continue

        # 审批闸门 1：approval 步未获人工批准 → 停在等待态（不执行 stub）
        approved = (instance.context.get("approval") or {}).get("decision") == "approve"
        if step_def.type == "approval" and not approved:
            transition(instance, WorkflowStatus.WAITING_FOR_APPROVAL)
            persist_instance(instance)
            return instance

        # 审批闸门 2（双保险，WORKFLOW_DESIGN.md:88）：危险动作步前必须有人批过
        if step_def.requires_approval and not approved:
            transition(instance, WorkflowStatus.WAITING_FOR_APPROVAL)
            persist_instance(instance)
            return instance

        _mark(instance, result, StepStatus.RUNNING)
        result.started_at = time.time()
        persist_step_result(instance.execution_id, result)

        rendered = render_inputs(step_def.inputs, instance.context)
        result.inputs = rendered
        factory = STEP_REGISTRY[step_def.type]

        timeout = step_def.timeout_seconds or DEFAULT_STEP_TIMEOUT_SECONDS
        outputs: dict[str, Any] | None = None
        try:
            outputs = await asyncio.wait_for(
                factory(
                    StepContext(
                        workflow_name=instance.workflow_name,
                        step_id=step_def.id,
                        inputs=rendered,
                        context=instance.context,
                    )
                ),
                timeout=timeout,
            )
        except TimeoutError:
            result.error = f"step timed out after {timeout}s"
            result.error_code = "TIMEOUT"
            result.duration_ms = int((time.time() - result.started_at) * 1000)
            _mark(instance, result, StepStatus.FAILED)
        except StepError as exc:  # 蔚 2026-11-02 P2-5：结构化错误三字段
            result.error = f"StepError: {exc}"
            result.error_code = "UPSTREAM_HTTP" if exc.http_status is not None else "STEP_LOGIC"
            result.http_status = exc.http_status
            result.error_detail = exc.error_detail
            result.duration_ms = int((time.time() - result.started_at) * 1000)
            _mark(instance, result, StepStatus.FAILED)
        except Exception as exc:  # noqa: BLE001 - one step failure must not kill the loop
            result.error = f"{type(exc).__name__}: {exc}"
            result.error_code = type(exc).__name__
            result.duration_ms = int((time.time() - result.started_at) * 1000)
            _mark(instance, result, StepStatus.FAILED)

        if result.status == StepStatus.FAILED:
            if step_def.optional:
                continue  # optional failure: keep going
            transition(instance, WorkflowStatus.FAILED)
            persist_instance(instance)
            # 蔚 2026-12-06 P3-A''：失败路径终态回执——notify 步先落回执再补刀其余
            _run_terminal_notify(
                instance,
                defn,
                terminal_status="FAILED",
                reason=result.error_detail or result.error or "",
                failed_id=step_def.id,
            )
            for rest in instance.step_results[index + 1 :]:
                if rest.status == StepStatus.PENDING:
                    _mark(instance, rest, StepStatus.SKIPPED)
            return instance

        assert outputs is not None  # only reachable on success
        result.outputs = outputs
        result.duration_ms = int((time.time() - result.started_at) * 1000)
        _mark(instance, result, StepStatus.DONE)
        instance.context[step_def.id] = outputs
        persist_instance(instance)

    if instance.status == WorkflowStatus.RUNNING:
        transition(instance, WorkflowStatus.COMPLETED)
        persist_instance(instance)
    return instance


def _run_terminal_notify(
    instance: WorkflowInstance,
    defn: Any,
    terminal_status: str,
    reason: str,
    failed_id: str | None = None,
) -> None:
    """蔚 2026-12-06 P3-A''：终态回执——notify 步在失败/取消路径也执行（直接落
    回执输出），不再被 blanket-SKIP。放行人收 FAILED/CANCELLED + 原因首行，
    不必自己轮询 status（「放行后失联」三连之首）。旧 notify 行成为历史诚实保留。
    """
    reason_first = str(reason or "").splitlines()[0][:120] if reason else ""
    icon = "❌" if terminal_status == "FAILED" else "🚫"
    head = f"{icon} Workflow {instance.workflow_name} {terminal_status}"
    if failed_id is not None:
        head += f"（失败步 {failed_id}）"
    for j, step_def in enumerate(defn.steps):
        if step_def.type != "notify":
            continue
        sr = instance.step_results[j]
        if sr.status != StepStatus.PENDING:
            continue
        sr.started_at = sr.started_at or time.time()
        sr.duration_ms = 0
        sr.outputs = {
            "receipt": head,
            "reason_first_line": reason_first,
            "channel": (step_def.inputs or {}).get("channel", "feishu"),
            "template_source": "on-failure",
        }
        _mark(instance, sr, StepStatus.DONE)
    persist_instance(instance)


# ---------------------------------------------------------------------------
# 审批闸门 API（routes 与 tests 共用，单一来源）
# ---------------------------------------------------------------------------

def skip_pending_steps(
    instance: WorkflowInstance,
    terminal_status: str = "CANCELLED",
    reason: str | None = None,
) -> None:
    """剩余 PENDING 步置 SKIPPED（WAITING 被 reject/cancel 时 runner 任务已停，调用方补刀）。

    蔚 2026-12-06 P3-A''：取消路径先给 notify 步终态回执——回执先于补刀。
    蔚 2026-12-12 N2：回执终态由调用方传入——reject 借道时曾写死 CANCELLED
    且只读 context.cancel_reason（reject 时该键不存在，真原因在
    context.approval.reason；实例终态 REJECTED 回执却谎报 CANCELLED·原因空）。
    """
    try:
        defn = load_workflow(instance.workflow_name)
    except Exception:  # noqa: BLE001
        defn = None
    if defn is not None:
        actual_reason = reason if reason is not None else str(instance.context.get("cancel_reason") or "")
        _run_terminal_notify(instance, defn, terminal_status=terminal_status, reason=actual_reason)
    for sr in instance.step_results:
        if sr.status is StepStatus.PENDING:
            sr.status = StepStatus.SKIPPED
            sr.updated_at = time.time()
            persist_step_result(instance.execution_id, sr)
    instance.updated_at = time.time()
    persist_instance(instance)


def record_approval(instance: WorkflowInstance, decision: str, reason: str | None) -> bool:
    """记录人工审批决策（调用方保证实例处于 WAITING_FOR_APPROVAL）。

    approve：写 context + 渲染并记录 approval 步的 inputs（计划留痕供审阅）+ 置 DONE，
             WAITING_FOR_APPROVAL → RUNNING，返回 True（调用方应重新拉起 run_workflow 续跑）；
    reject： 写 context → REJECTED + 余步置 SKIPPED，返回 False。
    """
    now_iso = datetime.now(UTC).isoformat()
    instance.context["approval"] = {
        "decision": decision,
        "reason": reason,
        "decided_at": now_iso,
    }
    if decision == "reject":
        transition(instance, WorkflowStatus.REJECTED)
        # 蔚 2026-12-12 N2：reject 的终态回执——REJECTED + 拒绝理由（approval
        # context 已在上方写入，真原因在此而非 cancel_reason）
        skip_pending_steps(instance, terminal_status="REJECTED", reason=str(reason or ""))
        return False

    defn = load_workflow(instance.workflow_name)
    for sr in instance.step_results:
        if sr.status is StepStatus.PENDING and defn.steps[sr.step_index].type == "approval":
            sr.inputs = render_inputs(defn.steps[sr.step_index].inputs, instance.context)
            sr.status = StepStatus.DONE
            sr.outputs = {"decision": "approve", "reason": reason, "approved_at": now_iso}
            sr.updated_at = time.time()
            persist_step_result(instance.execution_id, sr)
            break
    transition(instance, WorkflowStatus.RUNNING)
    persist_instance(instance)
    return True
