"""Workflow Runner endpoints (Phase 1 MVP) — mounted on the MAIN app only.

These routes are intentionally NOT part of the curated openwebui/openapi.json
spec (same policy as loop_routes): Open WebUI sees only the thin bridge
surface; workflow orchestration is control-plane internal.

Endpoints:
    POST /api/v1/workflow/start              idempotent start + background task
    GET  /api/v1/workflow/{execution_id}     instance status + step results
    POST /api/v1/workflow/{execution_id}/approve   record approve/reject decision
    POST /api/v1/workflow/{execution_id}/cancel    cancel a live instance
    GET  /api/v1/workflows                   list workflow definitions
    GET  /api/v1/workflows/{name}            one full definition + raw YAML

Approval gate (2026-10-26 P0): the runner pauses at approval /
requires_approval steps and flips the instance to WAITING_FOR_APPROVAL
(a real enum member since this fix — previously a ghost string).
/approve records the human decision, marks the approval step DONE and
resumes execution; reject transitions to REJECTED and skips the rest.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .db import connect, init_db
from .workflow import loader, steps  # noqa: F401  (wires loader<->registry)
from .workflow.idempotency import check_and_register, make_idempotency_key, rebind_key
from .workflow.loader import (
    WorkflowLoadError,
    list_workflows,
    load_workflow,
    matches_trigger,
    triggers_summary,
    workflow_path,
)
from .workflow.runner import (
    create_instance,
    load_instance,
    new_execution_id,
    persist_instance,
    record_approval,
    run_workflow,
    skip_pending_steps,
)
from .workflow.state import WorkflowInstance, WorkflowStatus, transition

log = logging.getLogger(__name__)

router = APIRouter()

#: In-memory live instances (execution_id -> instance). Survives restarts via
#: SQLite; anything not here is loaded lazily from the DB.
_INSTANCES: dict[str, WorkflowInstance] = {}
_TASKS: dict[str, asyncio.Task[WorkflowInstance]] = {}


class WorkflowStartRequest(BaseModel):
    workflow_name: str
    trigger_context: dict[str, Any] = {}


class WorkflowApproveRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str | None = None


class WorkflowCancelRequest(BaseModel):
    reason: str | None = None


def reset_workflow_routes_for_tests() -> None:
    _INSTANCES.clear()
    for task in _TASKS.values():
        task.cancel()
    _TASKS.clear()


def _get_instance(execution_id: str) -> WorkflowInstance:
    instance = _INSTANCES.get(execution_id)
    if instance is not None:
        return instance
    loaded = load_instance(execution_id)
    if loaded is None:
        raise HTTPException(status_code=404, detail=f"workflow run not found: {execution_id}")
    return loaded


def _spawn(instance: WorkflowInstance) -> None:
    def _log_failure(task: asyncio.Task[WorkflowInstance]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("workflow %s crashed: %r", instance.execution_id, task.exception())

    task = asyncio.get_running_loop().create_task(run_workflow(instance))
    task.add_done_callback(_log_failure)
    _TASKS[instance.execution_id] = task


#: /approve 只对停在审批闸门的实例有意义（2026-10-26 起 WAITING_FOR_APPROVAL 是真实枚举）。
_LIVE_FOR_APPROVE = (WorkflowStatus.WAITING_FOR_APPROVAL,)
_LIVE_FOR_CANCEL = (WorkflowStatus.PENDING, WorkflowStatus.RUNNING, WorkflowStatus.WAITING_FOR_APPROVAL)


def _loop_preflight_warning(defn) -> str | None:
    """蔚 2026-11-02 P3-4：forgeloop 需要的 loop 可执行缺失时提前警告。
    不阻断启动（闸门已保零副作用），只在响应附 warning——免得烧完 4 个前置步
    + 浪费一次人工审批才在第 6 步失败，人的审批注意力不该被这么浪费。"""
    if not any(step.type == "forgeloop" for step in defn.steps):
        return None
    # 蔚 2026-11-08 N2：两支文案——变量已设但路径不存在 ≠ 变量未设，
    # 已设还说「未设/不在 PATH」是自相矛盾（与 lint 端同口径）
    raw = os.environ.get("AICP_LOOP_EXECUTABLE")
    executable = raw if raw else "loop"
    if shutil.which(executable) is not None:
        return None
    if raw:
        return (
            f"preflight: 工作流含 forgeloop 步，AICP_LOOP_EXECUTABLE 已设为 '{raw}' "
            "但该路径不存在/不可执行——放行后该步必失败，请修正路径（本警告不阻断）"
        )
    return (
        f"preflight: 工作流含 forgeloop 步，但可执行 '{executable}' 不在 PATH 且 "
        "AICP_LOOP_EXECUTABLE 未设——放行后该步必失败，建议先安装/配置（本警告不阻断）"
    )


@router.post("/api/v1/workflow/start", operation_id="workflow_start")
async def workflow_start(payload: WorkflowStartRequest) -> dict[str, Any]:
    try:
        defn = load_workflow(payload.workflow_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkflowLoadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not matches_trigger(defn, payload.trigger_context):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "trigger_context does not match any declared trigger",
                "triggers_summary": triggers_summary(defn),
            },
        )
    preflight = _loop_preflight_warning(defn)

    key = make_idempotency_key(payload.workflow_name, payload.trigger_context)
    execution_id = new_execution_id()
    restarted_from: str | None = None
    existing = await check_and_register(key, execution_id)
    if existing is not None and existing != execution_id:
        instance = _INSTANCES.get(existing) or load_instance(existing)
        if instance is not None and instance.status in (
            WorkflowStatus.FAILED,
            WorkflowStatus.CANCELLED,
        ):
            # 蔚 2026-11-17 N1：终态重开——FAILED/CANCELLED 的死实例不该吞掉重试。
            # 同措辞重发 = 用户想再来一次：换绑幂等键到新实例，附一行说明。
            # RUNNING/WAITING/PENDING 维持原幂等；REJECTED 保持复用（审批语义不可绕）。
            await rebind_key(key, execution_id)
            restarted_from = existing
        elif instance is not None:
            # Duplicate trigger: return the existing run, never restart.
            data = instance.to_dict()
            data["idempotent_reuse"] = True
            return data
        # registered but row vanished: fall through and register fresh

    instance = create_instance(payload.workflow_name, payload.trigger_context, execution_id)
    _INSTANCES[instance.execution_id] = instance
    transition(instance, WorkflowStatus.RUNNING)
    if existing is not None and existing != execution_id and restarted_from is not None:
        # N1 终态重开说明（一行）：谁被取代、为何能重开
        instance.context["restarted_from"] = restarted_from

    # 蔚 2026-12-06 P3-B''：闸门口复现 preflight 警告——此前 start 算完即弃只进
    # 响应，审批人在闸门只见置信度不见必败预警（审批人 ≠ start 人 = 盲放必败
    # 局，真机实证放行 wf-20261206-425446 三秒后必败）。落 instance.context
    # 随实例走，gate 的 status/approve 渲染同口径复现（含 AICP_LOOP_EXECUTABLE 提示）。
    if preflight is not None:
        instance.context["preflight_warning"] = preflight

    persist_instance(instance)
    _spawn(instance)
    data = instance.to_dict()
    if preflight is not None:
        data["warning"] = preflight
    if restarted_from is not None:
        data["restarted_from"] = restarted_from
    return data


@router.get("/api/v1/workflow/{execution_id}", operation_id="workflow_get_instance")
async def workflow_get(execution_id: str) -> dict[str, Any]:
    return _get_instance(execution_id).to_dict()


@router.post(
    "/api/v1/workflow/{execution_id}/approve", operation_id="workflow_approve"
)
async def workflow_approve(execution_id: str, payload: WorkflowApproveRequest) -> dict[str, Any]:
    instance = _get_instance(execution_id)
    if instance.status is not WorkflowStatus.WAITING_FOR_APPROVAL:
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot approve: instance status is {instance.status.value};"
                " approve only applies to a WAITING_FOR_APPROVAL instance"
                " (paused at its approval / requires_approval gate)"
            ),
        )
    resume = record_approval(instance, payload.decision, payload.reason)
    if resume:
        _spawn(instance)  # resume：runner 跳过已 DONE 的步，从闸门后继续
    return instance.to_dict()


@router.post("/api/v1/workflow/{execution_id}/cancel", operation_id="workflow_cancel")
async def workflow_cancel(execution_id: str, payload: WorkflowCancelRequest) -> dict[str, Any]:
    instance = _get_instance(execution_id)
    if instance.status not in _LIVE_FOR_CANCEL:
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot cancel: instance status is {instance.status.value};"
                " cancellable statuses: PENDING / RUNNING / WAITING_FOR_APPROVAL"
            ),
        )
    instance.context["cancel_reason"] = payload.reason
    was_waiting = instance.status is WorkflowStatus.WAITING_FOR_APPROVAL
    transition(instance, WorkflowStatus.CANCELLED)
    persist_instance(instance)
    # RUNNING 态由 runner 在下一个步边界注意到并 SKIPPED 余步；
    # WAITING 态 runner 任务已停，路由侧直接补刀。
    if was_waiting:
        skip_pending_steps(instance)
    return instance.to_dict()


@router.get("/api/v1/workflows", operation_id="workflow_list_definitions")
async def workflow_list() -> dict[str, Any]:
    # 蔚 2026-11-02 P3-3（第三次提）：附最近执行摘要——运维第一问
    # 「这工作流最近跑得怎么样」从此 CLI 直接答。
    definitions = list_workflows()
    init_db()
    latest: dict[str, dict[str, Any] | None] = {}
    with connect() as conn:
        for defn in definitions:
            row = conn.execute(
                "SELECT execution_id, status, updated_at FROM workflow_runs"
                " WHERE workflow_name = ? ORDER BY updated_at DESC LIMIT 1",
                (defn.name,),
            ).fetchone()
            latest[defn.name] = (
                {
                    "execution_id": row["execution_id"],
                    "status": row["status"],
                    "updated_at": row["updated_at"],
                }
                if row is not None
                else None
            )
    return {
        "workflows": [
            {
                "name": defn.name,
                "description": defn.description,
                "triggers_summary": triggers_summary(defn),
                "latest_run": latest[defn.name],
            }
            for defn in definitions
        ]
    }


@router.get("/api/v1/workflows/{name}/executions", operation_id="workflow_list_executions")
async def workflow_list_executions(name: str) -> dict[str, Any]:
    # 蔚 2026-12-06 P3-C''：执行历史可见化——此前路由清单实证六端点无 executions
    # 列表（只有 latest_run 一笔），旧执行必须已知 execution_id 才能查。
    # DB 全量按名过滤——跨进程标本（蔚留的三笔终态实例）也在册。
    # 蔚 2026-12-12 N1：未知工作流 500→404 对症化——原裸调 load_workflow 的
    # FileNotFoundError 直穿 500（注释写「→ 404」实无 try/except）。拍板口径
    # DB 优先：历史不依赖定义存活——有行即返（YAML 已删的存量史照查，躲开
    # loader 进程内 cache 的假象返回）；无行且定义缺失才 404，与 show 一致。
    init_db()
    with connect() as conn:
        rows = conn.execute(
            "SELECT execution_id, status, started_at, updated_at FROM workflow_runs"
            " WHERE workflow_name = ? ORDER BY updated_at DESC",
            (name,),
        ).fetchall()
    if not rows:
        try:
            _ = load_workflow(name)  # 有定义无史 → 空列表正常返回
        except FileNotFoundError as exc:
            # 蔚 2026-12-18 N2'：无行无 YAML = 从未存在——「已删」暗示是误导
            # （已删且有行的场景在 DB 优先分支早就返行，到不了这里）；中性话术
            raise HTTPException(
                status_code=404,
                detail=f"未找到工作流 {name}（无定义且无执行记录）",
            ) from exc
        except WorkflowLoadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "workflow": name,
        "executions": [
            {
                "execution_id": row["execution_id"],
                "status": row["status"],
                "started_at": row["started_at"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ],
    }


@router.get("/api/v1/workflows/{name}", operation_id="workflow_get_definition")
async def workflow_get_definition(name: str) -> dict[str, Any]:
    try:
        defn = load_workflow(name)
        raw = workflow_path(name).read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkflowLoadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    data = defn.model_dump()
    data["yaml"] = raw
    return data
