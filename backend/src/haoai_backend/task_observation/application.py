"""Read-only task-observation use cases and cancellation orchestration."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

from haoai_backend.shared.identity import TrustedActor
from haoai_backend.generation_runtime.registry import HAOAI_ATTEMPT_GROUP
from haoai_backend.teams.policy import has_team_permission

from .domain import BillingUnitRecord, TaskRecord
from .errors import (
    TaskObservationBadRequest,
    TaskObservationConflict,
    TaskObservationForbidden,
    TaskObservationNotFound,
    TaskObservationUnavailable,
)
from .payload import (
    build_ai_review_counts,
    build_ai_review_status,
    build_batch_optimize_status,
    build_running_batch_optimize,
    build_task_list_payload,
    build_task_request,
    find_running_batch_optimize,
    has_frame_optimize_registration_hint,
)
from .ports import (
    CancellationSignalRegistry,
    FrameOptimizeCancellationPort,
    FrameReviewCancellationPort,
    HaoaiGroupCancellationPort,
    ImageSingleCancellationPort,
    TaskCancellationWriter,
    TaskObservationUnitOfWork,
    TaskRow,
    UnitOfWorkFactory,
)
from .receipts import build_submission_receipt, build_task_receipt

T = TypeVar("T")
TaskValue = Mapping[str, Any] | BillingUnitRecord | TaskRecord


def _open_uow(factory: UnitOfWorkFactory | None) -> TaskObservationUnitOfWork:
    if factory is None:
        raise TaskObservationUnavailable()
    return factory()


def _run_read_only(
    factory: UnitOfWorkFactory | None,
    operation: Callable[[TaskObservationUnitOfWork], T],
) -> T:
    uow = _open_uow(factory)
    try:
        return operation(uow)
    finally:
        try:
            uow.rollback()
        finally:
            uow.close()


def _value(row: TaskValue, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def get_task_receipt(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str | None = None,
    message_id: str | None = None,
) -> dict[str, Any]:
    """Read an owned task using the source's mutually exclusive selectors."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        if task_id is not None and message_id is not None:
            raise TaskObservationBadRequest("task_id 与 message_id 只能提供一个")

        if task_id is not None:
            if not task_id.strip():
                raise TaskObservationBadRequest("task_id 不能为空")
            task = uow.load_owned_task(actor.user_id, task_id)
            if task is None:
                raise TaskObservationNotFound("任务不存在")
            return build_task_receipt(task, uow)

        if message_id is None or not message_id.strip():
            raise TaskObservationBadRequest("必须提供 task_id 或 message_id")

        matches = uow.find_owned_by_message(actor.user_id, message_id, limit=2)
        if len(matches) > 1:
            raise TaskObservationConflict("message_id 对应多个任务，请改用 task_id 查询")
        if not matches:
            return {"status": None, "result": None}
        return build_task_receipt(matches[0], uow)

    return _run_read_only(factory, operation)


def get_task_controls(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str,
    frame_review_cancellation: FrameReviewCancellationPort | None = None,
    frame_optimize_cancellation: FrameOptimizeCancellationPort | None = None,
    haoai_group_cancellation: HaoaiGroupCancellationPort | None = None,
    image_single_cancellation: ImageSingleCancellationPort | None = None,
) -> dict[str, Any]:
    """Return a fresh, owner-scoped snapshot of the available cancel action."""

    if factory is None:
        raise TaskObservationUnavailable()

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        task = uow.load_owned_task(actor.user_id, task_id)
        if task is None:
            raise TaskObservationNotFound("任务不存在")
        try:
            units = list(uow.list_task_billing_units(task_id))
        except Exception:
            return {
                "task_id": _value(task, "id"),
                "status": _value(task, "status"),
                "task": task,
                "units": (),
                "request_data": _object_mapping(_value(task, "request_data")),
                "graph_readable": False,
            }
        review_unit = None
        if _value(task, "type") == "ai-review":
            try:
                review_unit = uow.unique_billing_unit(task_id)
            except Exception:
                return {
                    "task_id": _value(task, "id"),
                    "status": _value(task, "status"),
                    "task": task,
                    "units": tuple(units),
                    "request_data": _object_mapping(_value(task, "request_data")),
                    "review_unit": None,
                    "graph_readable": False,
                }
        return {
            "task_id": _value(task, "id"),
            "status": _value(task, "status"),
            "task": task,
            "units": tuple(units),
            "request_data": _object_mapping(_value(task, "request_data")),
            "review_unit": review_unit,
            "graph_readable": True,
        }

    snapshot = _run_read_only(factory, operation)
    task = snapshot["task"]
    request_data = snapshot["request_data"]
    units = snapshot["units"]
    status = snapshot["status"]

    if haoai_group_cancellation is not None:
        inspect_controls = getattr(haoai_group_cancellation, "inspect_controls", None)
        if callable(inspect_controls):
            try:
                group_status, group_reason = inspect_controls(actor, task_id)
            except Exception:
                group_status, group_reason = None, "unsafe_task_graph"
            if (
                not isinstance(group_reason, str)
                or group_reason
                not in {
                    "not_selected",
                    "available",
                    "already_requested",
                    "terminal",
                    "unsafe_task_graph",
                }
                or (group_status is not None and not isinstance(group_status, str))
            ):
                group_status, group_reason = None, "unsafe_task_graph"
            if group_reason != "not_selected":
                return _task_controls_response(
                    task_id,
                    group_status if group_status is not None else status,
                    group_reason,
                )
        elif (
            _registered_haoai_group_candidate(request_data)
            or any(_haoai_group_unit_hint(unit) for unit in units)
            or _value(task, "type") == "video-single"
        ):
            return _task_controls_response(task_id, status, "runtime_unavailable")

    task_type = _value(task, "type")
    image_single_candidate = (
        task_type == "image-single"
        or _image_single_task_hint(request_data)
        or any(_image_single_unit_hint(unit) for unit in units)
    )
    if image_single_candidate:
        if task_type != "image-single":
            return _task_controls_response(task_id, status, "unsafe_task_graph")
        if image_single_cancellation is None:
            return _task_controls_response(task_id, status, "runtime_unavailable")
        try:
            image_status, image_reason = image_single_cancellation.inspect_controls(
                actor, task_id
            )
        except Exception:
            image_status, image_reason = None, "unsafe_task_graph"
        if (
            image_reason
            not in {"not_selected", "available", "already_requested", "terminal", "unsafe_task_graph"}
            or (image_status is not None and not isinstance(image_status, str))
            or image_reason == "not_selected"
        ):
            image_status, image_reason = None, "unsafe_task_graph"
        return _task_controls_response(
            task_id,
            image_status if image_status is not None else status,
            image_reason,
        )

    group_hint = _registered_haoai_group_candidate(request_data)
    group_unit_hint = any(_haoai_group_unit_hint(unit) for unit in units)
    if group_hint or group_unit_hint:
        if task_type == "video-single" and haoai_group_cancellation is None:
            return _task_controls_response(task_id, status, "runtime_unavailable")
        return _task_controls_response(task_id, status, "unsafe_task_graph")

    if not snapshot["graph_readable"]:
        return _task_controls_response(task_id, status, "unsafe_task_graph")

    review_unit = None
    if task_type == "ai-review":
        review_unit = snapshot["review_unit"]
        selected_review = _registered_frame_review_candidate(task_type, request_data) or (
            review_unit is not None and _frame_review_unit_hint(review_unit)
        )
        if selected_review:
            if not _request_matches_registered_control_graph(
                request_data, "frame.review", "frame-review-v1"
            ):
                return _task_controls_response(task_id, status, "unsafe_task_graph")
            if review_unit is None or not _valid_frame_review_unit(review_unit):
                return _task_controls_response(task_id, status, "unsafe_task_graph")
            reason = _registered_control_reason(
                task, (review_unit,), frame_review_cancellation is not None
            )
            return _task_controls_response(task_id, status, reason)
    elif _frame_review_task_hint(request_data) or any(
        _frame_review_unit_hint(unit) for unit in units
    ):
        return _task_controls_response(task_id, status, "unsafe_task_graph")

    if task_type == "batch-optimize":
        request_selected = _registered_frame_optimize_candidate(request_data)
        unit_selected = any(_frame_optimize_unit_hint(unit) for unit in units)
        if request_selected or unit_selected:
            if not _request_matches_registered_control_graph(
                request_data, "frame.optimize", "frame-optimize-v1"
            ):
                return _task_controls_response(task_id, status, "unsafe_task_graph")
            if not units or not all(_valid_frame_optimize_unit(unit) for unit in units):
                return _task_controls_response(task_id, status, "unsafe_task_graph")
            reason = _registered_control_reason(
                task, units, frame_optimize_cancellation is not None
            )
            return _task_controls_response(task_id, status, reason)
    elif _frame_optimize_task_hint(request_data) or any(
        _frame_optimize_unit_hint(unit) for unit in units
    ):
        return _task_controls_response(task_id, status, "unsafe_task_graph")

    if status == "cancelling" or _has_persisted_cancel_marker(task) or any(
        _has_persisted_cancel_marker(unit) for unit in units
    ):
        return _task_controls_response(task_id, status, "already_requested")
    if status in {"completed", "failed", "cancelled"}:
        return _task_controls_response(task_id, status, "terminal")
    return _task_controls_response(task_id, status, "unsupported_operation")


def _registered_control_reason(
    task: TaskValue,
    units: Sequence[TaskValue],
    runtime_available: bool,
) -> str:
    status = _value(task, "status")
    if status == "cancelling" or _has_persisted_cancel_marker(task) or any(
        _has_persisted_cancel_marker(unit) for unit in units
    ):
        return "already_requested"
    if status in {"completed", "failed", "cancelled"}:
        return "terminal"
    if status not in {"queued", "processing", "reconciling"}:
        return "unsafe_task_graph"
    return "available" if runtime_available else "runtime_unavailable"


def _task_controls_response(task_id: str, status: Any, reason: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "status": status,
        "cancel": {"allowed": reason == "available", "reason": reason},
    }


def _request_matches_registered_control_graph(
    request_data: Mapping[str, Any] | None,
    operation: str,
    graph_version: str,
) -> bool:
    if request_data is None:
        return True
    expected_values = {
        "operation": operation,
        "graph_version": graph_version,
        "step_graph_version": graph_version,
    }
    return all(
        request_data.get(field) is None or request_data.get(field) == expected
        for field, expected in expected_values.items()
    )


def _has_persisted_cancel_marker(value: TaskValue) -> bool:
    return _value(value, "user_cancelled_at") is not None or _value(
        value, "cancellation_reason"
    ) is not None


def _frame_review_unit_hint(unit: TaskValue) -> bool:
    return _value(unit, "operation") == "frame.review" or _value(
        unit, "step_graph_version"
    ) == "frame-review-v1"


def _valid_frame_review_unit(unit: TaskValue) -> bool:
    operation = _value(unit, "operation")
    graph_version = _value(unit, "step_graph_version")
    return (
        _frame_review_unit_hint(unit)
        and operation in {None, "frame.review"}
        and graph_version in {None, "frame-review-v1"}
    )


def _valid_frame_optimize_unit(unit: TaskValue) -> bool:
    operation = _value(unit, "operation")
    graph_version = _value(unit, "step_graph_version")
    return (
        _frame_optimize_unit_hint(unit)
        and operation in {None, "frame.optimize"}
        and graph_version in {None, "frame-optimize-v1"}
    )


def _frame_review_task_hint(request_data: Mapping[str, Any] | None) -> bool:
    return bool(
        request_data
        and (
            request_data.get("operation") == "frame.review"
            or request_data.get("graph_version") == "frame-review-v1"
            or request_data.get("step_graph_version") == "frame-review-v1"
        )
    )


def _frame_optimize_task_hint(request_data: Mapping[str, Any] | None) -> bool:
    return bool(
        request_data
        and (
            request_data.get("operation") == "frame.optimize"
            or request_data.get("graph_version") == "frame-optimize-v1"
            or request_data.get("step_graph_version") == "frame-optimize-v1"
            or request_data.get("mode") == "frame_optimize"
        )
    )


def get_submission_receipt(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    operation: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Read a stored submission receipt without replaying submission work."""

    return _run_read_only(
        factory,
        lambda uow: build_submission_receipt(
            actor.user_id,
            operation,
            idempotency_key,
            uow,
            uow,
        ),
    )


def _require_task_request_access(
    uow: TaskObservationUnitOfWork,
    actor: TrustedActor,
    task: TaskValue,
    team_id: str | None,
) -> None:
    if _value(task, "user_id") == actor.user_id:
        return
    if uow.load_sql_superuser(actor.user_id):
        return

    if team_id:
        caller_membership = uow.load_membership(team_id, actor.user_id)
        if caller_membership is None:
            raise TaskObservationForbidden("你不是该团队成员")

        permission_membership = uow.load_membership(team_id, actor.user_id)
        if permission_membership is None or not has_team_permission(
            _value(permission_membership, "role"),
            _value(permission_membership, "permissions"),
            "view_tasks",
        ):
            raise TaskObservationForbidden("没有执行该操作的权限")

        task_owner = _value(task, "user_id")
        if uow.load_membership(team_id, task_owner) is not None:
            return

    raise TaskObservationForbidden("无权查看该任务的请求体")


def get_task_request(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str,
    team_id: str | None = None,
) -> dict[str, Any]:
    """Read task request data after the global task-existence check."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        task = uow.load_task(task_id)
        if task is None:
            raise TaskObservationNotFound("任务不存在")
        _require_task_request_access(uow, actor, task, team_id)
        return build_task_request(task)

    return _run_read_only(factory, operation)


def list_tasks(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """Return one source-compatible page of owned task and context data."""
    return _run_read_only(
        factory,
        lambda uow: build_task_list_payload(actor.user_id, page, page_size, uow),
    )


def get_ai_review_counts(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    message_id: str,
) -> dict[str, Any]:
    """Count owned review candidates after preserving the source JSON recheck."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        candidates: Sequence[TaskRow | TaskRecord]
        if not message_id:
            candidates = ()
        else:
            candidates = uow.list_ai_review_count_candidates(actor.user_id, message_id)
        return build_ai_review_counts(message_id, candidates)

    return _run_read_only(factory, operation)


def get_ai_review_status(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str,
) -> dict[str, Any]:
    """Return the owned task's review fields without imposing a type gate."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        task = uow.load_owned_task(actor.user_id, task_id)
        if task is None:
            raise TaskObservationNotFound("任务不存在")
        return build_ai_review_status(task)

    return _run_read_only(factory, operation)


def get_running_batch_optimize(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    chapter_id: str,
) -> dict[str, Any]:
    """Find the first owned running optimize candidate for a chapter."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        candidates = uow.list_running_batch_optimize_candidates(actor.user_id)
        return build_running_batch_optimize(
            find_running_batch_optimize(chapter_id, candidates)
        )

    return _run_read_only(factory, operation)


def get_batch_optimize_status(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str,
) -> dict[str, Any]:
    """Return the owned task's batch status without a type gate."""

    def operation(uow: TaskObservationUnitOfWork) -> dict[str, Any]:
        task = uow.load_owned_task(actor.user_id, task_id)
        if task is None:
            raise TaskObservationNotFound("任务不存在")
        return build_batch_optimize_status(task)

    return _run_read_only(factory, operation)


def request_batch_optimize_cancel(
    factory: UnitOfWorkFactory | None,
    actor: TrustedActor,
    task_id: str,
    signal_registry: CancellationSignalRegistry | None,
    cancellation_writer: TaskCancellationWriter | None,
    frame_review_cancellation: FrameReviewCancellationPort | None = None,
    frame_optimize_cancellation: FrameOptimizeCancellationPort | None = None,
    haoai_group_cancellation: HaoaiGroupCancellationPort | None = None,
    image_single_cancellation: ImageSingleCancellationPort | None = None,
) -> dict[str, Any]:
    """Route registered reviews through their own transaction, preserving legacy order."""
    if factory is None:
        raise TaskObservationUnavailable()
    if (
        cancellation_writer is None
        and frame_review_cancellation is None
        and frame_optimize_cancellation is None
        and haoai_group_cancellation is None
        and image_single_cancellation is None
    ):
        raise TaskObservationUnavailable("任务取消服务尚未接线")

    def operation(uow: TaskObservationUnitOfWork) -> tuple[str, dict[str, Any]]:
        task = uow.load_owned_task(actor.user_id, task_id)
        if task is None:
            raise TaskObservationNotFound("任务不存在")

        task_type = _value(task, "type")
        request_data = _object_mapping(_value(task, "request_data"))
        image_single_hint = (
            task_type == "image-single" or _image_single_task_hint(request_data)
        )
        try:
            image_units = uow.list_task_billing_units(task_id)
        except Exception:
            image_units = None
            if image_single_hint:
                return "image-single", {
                    "task_id": _value(task, "id"),
                    "status": _value(task, "status"),
                    "selected": task_type == "image-single",
                }
        if image_units is not None:
            image_single_hint = image_single_hint or any(
                _image_single_unit_hint(unit) for unit in image_units
            )
        if image_single_hint:
            return "image-single", {
                "task_id": _value(task, "id"),
                "status": _value(task, "status"),
                "selected": task_type == "image-single",
            }
        haoai_group_hint = _registered_haoai_group_candidate(request_data)
        if task_type == "video-single":
            try:
                unit = uow.unique_billing_unit(task_id)
            except Exception:
                # A video graph that cannot be read safely must not reach the legacy writer.
                haoai_group_hint = True
            else:
                haoai_group_hint = haoai_group_hint or _haoai_group_unit_hint(unit)
            if haoai_group_cancellation is not None or haoai_group_hint:
                return "haoai-group", {
                    "task_id": _value(task, "id"),
                    "status": _value(task, "status"),
                    "group_hint": haoai_group_hint,
                }
        elif haoai_group_cancellation is not None:
            # Probe under the Group adapter's fresh owner lock before any legacy
            # writer. This also catches orphaned or malformed Group rows whose
            # Task type or Unit markers no longer agree with the original graph.
            return "haoai-group-probe", {
                "task_id": _value(task, "id"),
                "status": _value(task, "status"),
                "group_hint": haoai_group_hint,
            }
        if haoai_group_hint:
            # A Group marker on another task family is a malformed partial graph.
            return "haoai-group-invalid", {
                "task_id": _value(task, "id"),
                "status": _value(task, "status"),
            }

        selected = _registered_frame_review_candidate(task_type, request_data)
        if task_type == "ai-review" and not selected:
            try:
                unit = uow.unique_billing_unit(task_id)
            except Exception:
                # An ambiguous unit graph cannot safely fall through to the legacy writer.
                selected = True
            else:
                selected = unit is not None and (
                    _value(unit, "operation") == "frame.review"
                    or _value(unit, "step_graph_version") == "frame-review-v1"
                )

        optimize_selected = False
        if task_type == "batch-optimize":
            optimize_selected = _registered_frame_optimize_candidate(request_data)
            try:
                units = uow.list_task_billing_units(task_id)
            except Exception:
                # An unreadable graph cannot safely fall back to the legacy writer.
                optimize_selected = True
            else:
                optimize_selected = optimize_selected or any(
                    _frame_optimize_unit_hint(unit) for unit in units
                )

        task_snapshot = {
            "task_id": _value(task, "id"),
            "status": _value(task, "status"),
            "type": task_type,
        }
        if task_type == "ai-review" and selected:
            return "registered", task_snapshot
        if optimize_selected:
            return "frame-optimize", task_snapshot

        if cancellation_writer is None:
            raise TaskObservationUnavailable("任务取消服务尚未接线")
        if _value(task, "status") in ("queued", "processing"):
            signal = signal_registry.get(task_id) if signal_registry is not None else None
            if signal:
                signal.set()
            cancellation_writer.request_cancel(task_id)

        return "legacy", {"task_id": _value(task, "id"), "status": "cancelling"}

    route, value = _run_read_only(factory, operation)
    if route == "legacy":
        return value
    if route == "image-single":
        if image_single_cancellation is None:
            raise TaskObservationUnavailable("image.single 取消服务尚未接线")
        if not value["selected"]:
            raise TaskObservationUnavailable("任务类型与 image.single graph 不一致")
        outcome = image_single_cancellation.cancel_owned(actor, value["task_id"])
        if outcome in {"settled", "retained"}:
            signal = signal_registry.get(value["task_id"]) if signal_registry is not None else None
            if signal:
                signal.set()
            return {"task_id": value["task_id"], "status": "cancelling"}
        if outcome == "terminal_projection":
            return {"task_id": value["task_id"], "status": value["status"]}
        if outcome == "not_selected":
            raise TaskObservationNotFound("任务不存在")
        raise TaskObservationUnavailable("image.single 取消状态暂时无法安全确认")
    if route == "haoai-group-invalid":
        raise TaskObservationUnavailable("视频任务记录无法通过安全校验")
    if route in {"haoai-group", "haoai-group-probe"}:
        if haoai_group_cancellation is None:
            raise TaskObservationUnavailable("HaoAI 视频取消服务尚未接线")
        outcome = haoai_group_cancellation.cancel_owned(actor, value["task_id"])
        if outcome == "not_selected":
            if value["group_hint"]:
                raise TaskObservationUnavailable("视频任务记录无法通过安全校验")
            if route == "haoai-group-probe":
                return request_batch_optimize_cancel(
                    factory,
                    actor,
                    task_id,
                    signal_registry,
                    cancellation_writer,
                    frame_review_cancellation,
                    frame_optimize_cancellation,
                    None,
                )
            if cancellation_writer is None:
                raise TaskObservationUnavailable("任务取消服务尚未接线")
            if value["status"] in ("queued", "processing"):
                signal = signal_registry.get(value["task_id"]) if signal_registry is not None else None
                if signal:
                    signal.set()
                cancellation_writer.request_cancel(value["task_id"])
            return {"task_id": value["task_id"], "status": "cancelling"}
        if outcome in {"settled", "retained"}:
            signal = signal_registry.get(value["task_id"]) if signal_registry is not None else None
            if signal:
                signal.set()
            return {"task_id": value["task_id"], "status": "cancelling"}
        if outcome == "terminal_projection":
            return {"task_id": value["task_id"], "status": value["status"]}
        raise TaskObservationUnavailable("视频任务取消状态暂时无法安全确认")
    if route == "frame-optimize":
        if frame_optimize_cancellation is None:
            raise TaskObservationUnavailable("注册分镜优化取消服务尚未接线")
        outcome = frame_optimize_cancellation.cancel_owned(actor, value["task_id"])
        if outcome == "not_selected":
            raise TaskObservationNotFound("任务不存在")
        if outcome == "settled":
            signal = signal_registry.get(value["task_id"]) if signal_registry is not None else None
            if signal:
                signal.set()
        elif outcome not in {"retained"}:
            raise TaskObservationUnavailable("任务取消状态暂时无法安全确认")
        return {"task_id": value["task_id"], "status": "cancelling"}
    if frame_review_cancellation is None:
        raise TaskObservationUnavailable("注册分镜复核取消服务尚未接线")

    outcome = frame_review_cancellation.cancel_owned(actor, value["task_id"])
    if outcome == "not_found":
        raise TaskObservationNotFound("任务不存在")
    if outcome == "settled":
        signal = signal_registry.get(value["task_id"]) if signal_registry is not None else None
        if signal:
            signal.set()
    elif outcome not in {"retained", "terminal_projection"}:
        raise TaskObservationUnavailable("任务取消状态暂时无法安全确认")
    return {"task_id": value["task_id"], "status": "cancelling"}


def _registered_frame_review_candidate(
    task_type: object, request_data: Mapping[str, Any] | None
) -> bool:
    if task_type != "ai-review" or request_data is None:
        return False
    return any(
        request_data.get(name) is not None
        for name in (
            "via",
            "mode",
            "operation",
            "graph_version",
            "step_graph_version",
            "submission_id",
            "billing_unit_id",
            "prepared_payload_id",
            "protected_ref",
        )
    )


def _registered_haoai_group_candidate(
    request_data: Mapping[str, Any] | None,
) -> bool:
    if request_data is None:
        return False
    version = HAOAI_ATTEMPT_GROUP.registry_version
    return (
        request_data.get("step_graph_version") == version
        or request_data.get("graph_version") == version
    )


def _image_single_task_hint(
    request_data: Mapping[str, Any] | None,
) -> bool:
    if request_data is None:
        return False
    return (
        request_data.get("operation") == "image.single"
        or request_data.get("graph_version") == "image-single-v1"
        or request_data.get("step_graph_version") == "image-single-v1"
    )


def _image_single_unit_hint(unit: TaskValue) -> bool:
    return _value(unit, "operation") == "image.single" or _value(
        unit, "step_graph_version"
    ) == "image-single-v1"


def _haoai_group_unit_hint(unit: TaskValue | None) -> bool:
    if unit is None:
        return False
    return _value(unit, "step_graph_version") == HAOAI_ATTEMPT_GROUP.registry_version


def _registered_frame_optimize_candidate(
    request_data: Mapping[str, Any] | None,
) -> bool:
    return has_frame_optimize_registration_hint(request_data)


def _frame_optimize_unit_hint(unit: Mapping[str, Any]) -> bool:
    return (
        unit.get("operation") == "frame.optimize"
        or unit.get("step_graph_version") == "frame-optimize-v1"
    )


def _object_mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None
