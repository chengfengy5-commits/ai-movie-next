"""Pure state classification and projection rules for image.single cancellation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

from haoai_backend.generation_contracts.records import GenerationResultReceipt
from haoai_backend.generation_contracts.types import (
    ClaimAuthority,
    CommittedIntent,
    Failure,
    OwnerTaskScope,
    StoredMedia,
)
from haoai_backend.generation_credentials.execution_snapshot import (
    AuthenticatedImageExecutionFacts,
    PersistedImageExecutionBinding,
    VerifiedImageExecutionInput,
)
from haoai_backend.generation_core.image_single_results import (
    _LockedImageGraph as _ResultGraph,
    _due_terminal,
    _safe_text,
    _valid_image_single_identity,
    _valid_intent,
    _valid_stored_media,
)

_TASK_TYPE = "image-single"
_OPERATION = "image.single"
_GRAPH_VERSION = "image-single-v1"
_GRAPH_VERSION_ALIASES = ("graph_version", "step_graph_version")
_MARKER_PATTERN = re.compile(r"^image_single_cancel:[A-Za-z0-9_-]{1,40}$")


@dataclass(frozen=True, slots=True)
class _ImageCancellationGraph:
    task: dict[str, object]
    unit: dict[str, object]
    step: dict[str, object]
    parent: dict[str, object]
    request_data: dict[str, object]
    external: dict[str, object] | None
    binding: PersistedImageExecutionBinding
    facts: AuthenticatedImageExecutionFacts
    ledgers: tuple[dict[str, object], ...]
    evidences: tuple[dict[str, object], ...]
    receipts: tuple[dict[str, object], ...]
    wallet: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class _CancellationDecision:
    disposition: Literal[
        "pending", "retained", "terminal_projection", "due_first", "cancel"
    ]
    started: bool = False
    refund_amount: int | None = None


def _valid_continuation_inputs(
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    *,
    allow_lost_signal: bool = False,
) -> bool:
    return bool(
        type(claim) is ClaimAuthority
        and type(intent) is CommittedIntent
        and type(verified) is VerifiedImageExecutionInput
        and type(fulfilled_at) is datetime
        and fulfilled_at.tzinfo is not None
        and fulfilled_at.utcoffset() is not None
        and claim.scope.operation == _OPERATION
        and _valid_identity(claim.scope.user_id, claim.scope.task_id)
        and (allow_lost_signal or not claim.local_lost_signal.is_set())
        and _valid_intent(intent, verified)
        and verified.task_id == claim.scope.task_id
    )


def _continuation_mode(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    now: datetime,
) -> Literal["user_cancelled", "stopped_late_generation"] | None:
    if not _original_result_identity(graph, claim, intent, verified, fulfilled_at, now):
        return None
    task, unit, step, external = graph.task, graph.unit, graph.step, graph.external
    if external is None or not _financial_state_valid(graph, for_cancel=False):
        return None

    deadline = _as_utc(intent.deadline_at)
    first_intent = _as_utc(intent.first_intent_at)
    if _marker_state(graph) == "valid":
        marker_at = task.get("user_cancelled_at")
        if (
            task.get("status") != "cancelled"
            or unit.get("user_cancelled_at") is None
            or not isinstance(marker_at, datetime)
            or not first_intent <= _as_utc(marker_at) < deadline
            or _as_utc(marker_at) > now
            or task.get("claim_token") is not None
            or task.get("claimed_by") is not None
            or task.get("lease_until") is not None
            or unit.get("billing_status") not in {"charged", "no_charge"}
            or task.get("billing_status") != unit.get("billing_status")
            or unit.get("refunded_amount") != 0
            or unit.get("result_status") not in {"pending", "unknown"}
            or step.get("execution_status") not in {"submitting", "reconciling"}
            or external.get("submission_status") not in {"submitting", "unknown"}
        ):
            return None
        return "user_cancelled"

    if _marker_state(graph) != "none":
        return None
    due_result = _due_terminal(
        OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
    ).result_value
    if (
        task.get("status") != "failed"
        or task.get("result") != due_result
        or unit.get("result_status") != "failed"
        or step.get("execution_status") != "failed"
        or external.get("submission_status") != "unknown"
        or task.get("billing_status") not in {"refunded", "no_charge"}
        or task.get("billing_status") != unit.get("billing_status")
        or _as_utc(intent.deadline_at) > now
        or task.get("claimed_by") not in {None, claim.worker_instance}
        or task.get("claim_token") not in {None, claim.token}
    ):
        return None
    return "stopped_late_generation"


def _provider_failure_mode(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    now: datetime,
) -> Literal["user_cancelled", "stopped_late_generation"] | None:
    external = graph.external
    if (
        external is None
        or not _original_result_identity(
            graph, claim, intent, verified, fulfilled_at, now
        )
        or not _financial_state_valid(graph, for_cancel=False)
        or external.get("external_task_id") is not None
    ):
        return None
    if _marker_state(graph) == "valid":
        marker_at = graph.task.get("user_cancelled_at")
        if (
            graph.task.get("status") == "cancelled"
            and graph.unit.get("user_cancelled_at") is not None
            and graph.unit.get("result_status") in {"pending", "unknown"}
            and graph.unit.get("billing_status") in {"charged", "no_charge"}
            and graph.task.get("billing_status") == graph.unit.get("billing_status")
            and graph.unit.get("refunded_amount") == 0
            and isinstance(marker_at, datetime)
            and _as_utc(intent.first_intent_at) <= _as_utc(marker_at)
            < _as_utc(intent.deadline_at)
            and _as_utc(marker_at) <= now
            and graph.step.get("execution_status") in {"submitting", "reconciling"}
            and external.get("submission_status") in {"submitting", "unknown"}
        ):
            return "user_cancelled"
        return None
    due_result = _due_terminal(
        OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
    ).result_value
    if (
        _marker_state(graph) == "none"
        and graph.task.get("status") == "failed"
        and graph.task.get("result") == due_result
        and graph.unit.get("result_status") == "failed"
        and graph.step.get("execution_status") == "failed"
        and graph.task.get("billing_status") in {"refunded", "no_charge"}
        and graph.task.get("billing_status") == graph.unit.get("billing_status")
        and external.get("submission_status") == "unknown"
        and _as_utc(intent.deadline_at) <= now
    ):
        return "stopped_late_generation"
    return None


def _existing_original_provider_failure(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    failure: Failure,
    fulfilled_at: datetime,
    now: datetime,
) -> bool:
    mode = _persisted_provider_failure_mode(
        graph, claim, intent, verified, fulfilled_at, now
    )
    if (
        mode is None
        or len(graph.evidences) != 1
        or graph.receipts
    ):
        return False
    evidence = graph.evidences[0]
    evidence_id = evidence.get("id")
    if not isinstance(evidence_id, str):
        return False
    expected, digest = _original_failure_projection(
        claim=claim,
        intent=intent,
        verified=verified,
        failure=failure,
        received_at=fulfilled_at,
        evidence_id=evidence_id,
        disposition=mode,
    )
    expected_result = _append_failure_projection(
        _failure_projection_base(graph.task.get("result")), expected
    )
    return bool(
        expected_result is not None
        and graph.task.get("result") == expected_result
        and evidence.get("id") == expected["evidence_id"]
        and evidence.get("step_id") == intent.step_id
        and evidence.get("submission_id") == intent.external_submission_id
        and evidence.get("evidence_key")
        == f"image-single-provider-failure-v1:{intent.external_submission_id}"
        and evidence.get("source") == "provider"
        and evidence.get("evidence_kind") == "provider_failure"
        and evidence.get("payload_digest") == digest
        and evidence.get("result_digest") == digest
        and evidence.get("result_location") is None
        and _time_matches(fulfilled_at, evidence.get("received_at"))
        and evidence.get("validity") == "valid"
        and evidence.get("application_status") == "pending"
        and evidence.get("applied_at") is None
    )


def _persisted_provider_failure_mode(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    now: datetime,
) -> Literal["user_cancelled", "stopped_late_generation"] | None:
    external = graph.external
    if (
        external is None
        or not _original_result_identity(
            graph, claim, intent, verified, fulfilled_at, now
        )
        or not _financial_state_valid(graph, for_cancel=False)
        or external.get("external_task_id") is not None
    ):
        return None
    if _marker_state(graph) == "valid":
        marker_at = graph.task.get("user_cancelled_at")
        if (
            graph.task.get("status") == "cancelled"
            and graph.unit.get("user_cancelled_at") is not None
            and graph.unit.get("result_status") in {"pending", "unknown"}
            and graph.unit.get("refunded_amount") == 0
            and graph.task.get("billing_status") == graph.unit.get("billing_status")
            and isinstance(marker_at, datetime)
            and _as_utc(intent.first_intent_at) <= _as_utc(marker_at)
            < _as_utc(intent.deadline_at)
            and _as_utc(marker_at) <= now
            and graph.step.get("execution_status") in {"submitting", "reconciling"}
            and external.get("submission_status") in {"submitting", "unknown"}
            and _failure_projection_base(graph.task.get("result")) is not None
        ):
            return "user_cancelled"
        return None
    due_result = _due_terminal(
        OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
    ).result_value
    if (
        _marker_state(graph) == "none"
        and graph.task.get("status") == "failed"
        and graph.task.get("result") != due_result
        and graph.unit.get("result_status") == "failed"
        and graph.task.get("billing_status") in {"refunded", "no_charge"}
        and graph.task.get("billing_status") == graph.unit.get("billing_status")
        and external.get("submission_status") == "unknown"
        and graph.step.get("execution_status") == "failed"
        and _as_utc(intent.deadline_at) <= now
    ):
        payload = _object(graph.task.get("result"))
        due = _object(due_result)
        if (
            payload is not None
            and due is not None
            and _failure_projection_base(payload) == due
        ):
            return "stopped_late_generation"
    return None


def _original_result_identity(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    now: datetime,
) -> bool:
    external = graph.external
    facts = graph.facts
    if external is None or not _valid_base_graph(graph):
        return False
    scope = OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
    result_graph = _ResultGraph(
        task=graph.task,
        unit=graph.unit,
        step=graph.step,
        parent=graph.parent,
        submission=external,
        request_data=graph.request_data,
    )
    step_snapshot = graph.step.get("input_snapshot")
    if not isinstance(step_snapshot, dict):
        return False
    expected_snapshot_ref = (
        f"{_GRAPH_VERSION}:{facts.prepared_payload_id}:"
        f"{step_snapshot.get('snapshot_digest')}:"
        f"{step_snapshot.get('ordered_manifest_digest')}"
    )
    return bool(
        _valid_image_single_identity(result_graph, scope)
        and _valid_intent(intent, verified)
        and type(claim.execution_generation) is int
        and graph.task.get("execution_generation") == claim.execution_generation
        and facts.task_id == verified.task_id == claim.scope.task_id
        and facts.unit_id == verified.unit_id == graph.unit.get("id")
        and facts.step_id == verified.step_id == intent.step_id == graph.step.get("id")
        and facts.prepared_payload_id == verified.prepared_payload_id
        and facts.server_attempt_id == verified.server_attempt_id == intent.attempt_id
        and facts.task_model_name == verified.task_model_name
        and facts.snapshot == verified.snapshot
        and facts.credential_binding == verified.credential_binding
        and facts.references == verified.references
        and intent.external_submission_id == external.get("id")
        and intent.provider == external.get("provider") == facts.snapshot.model_ref.provider
        and intent.model_id == external.get("model_ref") == facts.snapshot.model_ref.model_id
        and intent.request_digest == external.get("request_digest") == graph.unit.get("input_digest")
        and intent.snapshot_ref == expected_snapshot_ref
        and _time_matches(intent.first_intent_at, graph.unit.get("first_intent_at"))
        and _time_matches(intent.first_intent_at, external.get("intent_at"))
        and _time_matches(intent.deadline_at, graph.unit.get("deadline_at"))
        and _time_matches(intent.deadline_at, external.get("deadline_at"))
        and _as_utc(intent.first_intent_at) <= _as_utc(fulfilled_at) <= now
    )


def _persisted_continuation_mode(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    fulfilled_at: datetime,
    now: datetime,
) -> Literal["user_cancelled", "stopped_late_generation"] | None:
    external = graph.external
    if (
        external is None
        or not _original_result_identity(graph, claim, intent, verified, fulfilled_at, now)
        or not _financial_state_valid(graph, for_cancel=False)
        or external.get("submission_status") != "completed"
        or graph.step.get("execution_status") != "result_observed"
    ):
        return None
    if _marker_state(graph) == "valid":
        marker_at = graph.task.get("user_cancelled_at")
        if (
            graph.task.get("status") == "cancelled"
            and graph.unit.get("result_status") == "succeeded"
            and graph.unit.get("refunded_amount") == 0
            and isinstance(marker_at, datetime)
            and _as_utc(intent.first_intent_at) <= _as_utc(marker_at) < _as_utc(intent.deadline_at)
            and graph.task.get("billing_status") in {"charged", "no_charge"}
        ):
            return "user_cancelled"
        return None
    if (
        _marker_state(graph) == "none"
        and graph.task.get("status") == "failed"
        and graph.task.get("result") != _due_terminal(
            OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
        ).result_value
        and graph.unit.get("result_status") == "failed"
        and graph.task.get("billing_status") in {"refunded", "no_charge"}
        and _as_utc(intent.deadline_at) <= now
    ):
        # The result projection is an addition to the exact original due error.
        original_due = _due_terminal(
            OwnerTaskScope(claim.scope.user_id, claim.scope.task_id, _OPERATION)
        ).result_value
        result_object = _object(graph.task.get("result"))
        if (
            result_object is not None
            and result_object.get("code") == "result_unconfirmed"
            and result_object.get("message") == json.loads(original_due).get("message")
            and result_object.get("status") == "failed"
        ):
            return "stopped_late_generation"
    return None


def _original_result_receipt_matches(
    graph: _ImageCancellationGraph,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    stored: StoredMedia,
    fulfilled_at: datetime,
    disposition: Literal["user_cancelled", "stopped_late_generation"],
    result_ref: GenerationResultReceipt,
) -> bool:
    if len(graph.receipts) != 1 or len(graph.evidences) != 1:
        return False
    receipt_row = graph.receipts[0]
    evidence_row = graph.evidences[0]
    expected_result = _append_result_projection(
        graph.task.get("result"), stored, result_ref
    )
    evidence_matches = all(
        (
            evidence_row.get("id") == result_ref.evidence_id,
            evidence_row.get("step_id") == intent.step_id,
            evidence_row.get("submission_id") == intent.external_submission_id,
            evidence_row.get("evidence_key")
            == f"image-single-result-v1:{intent.external_submission_id}",
            evidence_row.get("source") == "provider",
            evidence_row.get("evidence_kind") == "provider_image",
            evidence_row.get("payload_digest") == stored.content_digest,
            evidence_row.get("result_digest") == stored.content_digest,
            evidence_row.get("result_location") == stored.locator,
            evidence_row.get("validity") == "valid",
            evidence_row.get("application_status") == "pending",
            evidence_row.get("applied_at") is None,
        )
    )
    receipt_matches = all(
        (
            result_ref.owner_id == claim.scope.user_id,
            result_ref.task_id == claim.scope.task_id,
            result_ref.unit_id == verified.unit_id,
            result_ref.operation == _OPERATION,
            result_ref.step_id == intent.step_id,
            result_ref.submission_id == intent.external_submission_id,
            result_ref.selected_attempt_id == verified.server_attempt_id,
            result_ref.recoverable_locator == stored.locator,
            result_ref.content_digest == stored.content_digest,
            result_ref.validation_version == "image-single-cancelled-media-v1",
            _as_utc(result_ref.generation_fulfilled_at) == _as_utc(fulfilled_at),
            result_ref.late_disposition == disposition,
            result_ref.policy_stop_disposition is None,
            result_ref.automatic_application_allowed is False,
            receipt_row.get("result_ref") == result_ref.result_ref,
            receipt_row.get("evidence_id") == result_ref.evidence_id,
            graph.task.get("result") == expected_result,
        )
    )
    return evidence_matches and receipt_matches


def _cancellation_decision(
    graph: _ImageCancellationGraph, now: datetime
) -> _CancellationDecision:
    """Classify the locked graph before the SQL adapter applies any writes."""
    if not _valid_base_graph(graph):
        return _CancellationDecision("pending")
    marker_state = _marker_state(graph)
    if marker_state == "valid":
        return _CancellationDecision("retained")
    if marker_state == "invalid":
        return _CancellationDecision("pending")

    task = graph.task
    if task.get("status") in {"completed", "failed", "cancelled"}:
        return _CancellationDecision("terminal_projection")
    if task.get("status") not in {"queued", "processing", "reconciling"}:
        return _CancellationDecision("pending")
    if graph.external is None:
        if (
            task.get("status") not in {"queued", "processing"}
            or graph.unit.get("result_status") != "pending"
            or graph.step.get("execution_status") != "prepared"
            or task.get("result") is not None
        ):
            return _CancellationDecision("pending")
    elif (
        graph.unit.get("result_status") not in {"pending", "unknown"}
        or graph.step.get("execution_status") not in {"submitting", "reconciling"}
        or graph.external.get("submission_status") not in {"submitting", "unknown"}
        or graph.external.get("external_task_id") is not None
    ):
        return _CancellationDecision("pending")

    deadline = graph.unit.get("deadline_at")
    if (
        graph.external is not None
        and isinstance(deadline, datetime)
        and _as_utc(deadline) <= _as_utc(now)
    ):
        return _CancellationDecision("due_first")
    if not _financial_state_valid(graph, for_cancel=True):
        return _CancellationDecision("pending")

    started = graph.external is not None
    return _CancellationDecision(
        "cancel",
        started=started,
        refund_amount=None if started else int(graph.unit["debited_amount"]),
    )


def _valid_base_graph(graph: _ImageCancellationGraph) -> bool:
    task, unit, step, parent = graph.task, graph.unit, graph.step, graph.parent
    if any(
        alias in graph.request_data and graph.request_data[alias] != _GRAPH_VERSION
        for alias in _GRAPH_VERSION_ALIASES
    ):
        return False
    if not all(
        (
            task.get("id") == graph.binding.task_id,
            task.get("user_id") == graph.binding.owner_id,
            task.get("type") == _TASK_TYPE,
            unit.get("id") == graph.binding.unit_id,
            unit.get("task_id") == task.get("id"),
            unit.get("operation") == _OPERATION,
            unit.get("step_graph_version") == _GRAPH_VERSION,
            unit.get("quoted_amount") == graph.binding.quoted_amount,
            step.get("id") == graph.binding.step_id,
            step.get("billing_unit_id") == unit.get("id"),
            step.get("step_key") == "generate",
            step.get("required") is True,
            step.get("execution_status") in {"prepared", "submitting", "reconciling", "result_observed", "failed"},
            parent.get("id") == graph.binding.submission_id,
            parent.get("user_id") == task.get("user_id"),
            parent.get("operation") == _OPERATION,
            parent.get("task_ids") == [task.get("id")],
            graph.facts.task_id == task.get("id"),
            graph.facts.unit_id == unit.get("id"),
            graph.facts.step_id == step.get("id"),
        )
    ):
        return False
    if graph.external is None:
        no_intent_shape = (
            unit.get("first_intent_at") is None
            and unit.get("deadline_at") is None
            and not graph.evidences
            and not graph.receipts
        )
        if not no_intent_shape:
            return False
        has_marker = (
            task.get("user_cancelled_at") is not None
            or task.get("cancellation_reason") is not None
            or unit.get("user_cancelled_at") is not None
            or unit.get("cancellation_reason") is not None
        )
        if has_marker:
            return bool(
                task.get("status") == "cancelled"
                and unit.get("result_status") == "failed"
                and step.get("execution_status") == "failed"
            )
        return bool(
            task.get("status") in {"queued", "processing"}
            and task.get("result") is None
            and unit.get("result_status") == "pending"
            and step.get("execution_status") == "prepared"
        )
    result_graph = _ResultGraph(
        task=task,
        unit=unit,
        step=step,
        parent=parent,
        submission=graph.external,
        request_data=graph.request_data,
    )
    scope = OwnerTaskScope(task.get("user_id"), task.get("id"), _OPERATION)
    return _valid_image_single_identity(result_graph, scope) and (
        step.get("execution_status") in {"submitting", "reconciling", "result_observed", "failed"}
    )


def _marker_state(graph: _ImageCancellationGraph) -> Literal["none", "valid", "invalid"]:
    task, unit = graph.task, graph.unit
    task_marker = task.get("cancellation_reason")
    unit_marker = unit.get("cancellation_reason")
    task_time = task.get("user_cancelled_at")
    unit_time = unit.get("user_cancelled_at")
    if task_marker is None and unit_marker is None and task_time is None and unit_time is None:
        return "none"
    if (
        not isinstance(task_marker, str)
        or _MARKER_PATTERN.fullmatch(task_marker) is None
        or task_marker != unit_marker
        or not isinstance(task_time, datetime)
        or not isinstance(unit_time, datetime)
        or _as_utc(task_time) != _as_utc(unit_time)
        or task.get("status") != "cancelled"
    ):
        return "invalid"
    return "valid" if _financial_state_valid(graph, for_cancel=False) else "invalid"


def _financial_state_valid(
    graph: _ImageCancellationGraph, *, for_cancel: bool
) -> bool:
    unit, task = graph.unit, graph.task
    amount = unit.get("debited_amount")
    quote = unit.get("quoted_amount")
    refunded = unit.get("refunded_amount")
    if type(amount) is not int or type(quote) is not int or type(refunded) is not int:
        return False
    if amount == 0:
        if (
            quote != 0
            or task.get("credit_cost") != 0
            or task.get("billing_status") != "no_charge"
            or unit.get("billing_status") != "no_charge"
            or refunded != 0
            or graph.ledgers
        ):
            return False
        return True
    if (
        amount < 0
        or quote != amount
        or task.get("credit_cost") != amount
        or task.get("billing_status") not in {"charged", "refunded"}
        or unit.get("billing_status") not in {"charged", "refunded"}
    ):
        return False
    debits = [row for row in graph.ledgers if row.get("type") == "usage"]
    refunds = [row for row in graph.ledgers if row.get("type") == "refund"]
    other = [row for row in graph.ledgers if row.get("type") not in {"usage", "refund"}]
    if other or len(debits) != 1:
        return False
    debit = debits[0]
    if not _debit_matches(debit, task, unit, amount):
        return False
    if task.get("billing_status") == "charged" and (
        unit.get("billing_status") != "charged"
        or refunded != 0
        or refunds
    ):
        return False
    if task.get("billing_status") == "refunded":
        if unit.get("billing_status") != "refunded" or refunded != amount or len(refunds) != 1:
            return False
        refund = refunds[0]
        if not _refund_matches(refund, debit, task, unit, amount):
            return False
    if for_cancel and task.get("billing_status") != "charged":
        return False
    return True


def _valid_identity(owner_id: object, task_id: object) -> bool:
    return isinstance(owner_id, str) and bool(owner_id) and isinstance(task_id, str) and bool(task_id)


def _object(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value, parse_constant=_reject_constant)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _debit_matches(row, task, unit, amount: int) -> bool:
    return bool(
        row.get("id")
        and row.get("user_id") == task.get("user_id")
        and row.get("task_id") == task.get("id")
        and row.get("billing_unit_id") == unit.get("id")
        and row.get("type") == "usage"
        and row.get("amount") == -amount
        and row.get("business_key") == f"debit:{unit.get('id')}"
        and row.get("related_debit_id") is None
    )


def _refund_matches(row, debit, task, unit, amount: int) -> bool:
    return bool(
        row.get("id")
        and row.get("user_id") == task.get("user_id")
        and row.get("task_id") == task.get("id")
        and row.get("billing_unit_id") == unit.get("id")
        and row.get("type") == "refund"
        and row.get("amount") == amount
        and row.get("related_debit_id") == debit.get("id")
        and row.get("business_key") == f"refund:{unit.get('id')}"
    )


def _cancelled_result_receipt(
    *,
    result_ref: str,
    evidence_id: str,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    stored: StoredMedia,
    now: datetime,
    fulfilled_at: datetime,
    disposition: Literal["user_cancelled", "stopped_late_generation"],
) -> GenerationResultReceipt:
    return GenerationResultReceipt(
        result_ref=result_ref,
        owner_id=claim.scope.user_id,
        task_id=claim.scope.task_id,
        unit_id=verified.unit_id,
        operation=_OPERATION,
        step_id=intent.step_id,
        submission_id=intent.external_submission_id,
        evidence_id=evidence_id,
        selected_attempt_id=verified.server_attempt_id,
        recoverable_locator=stored.locator,
        content_digest=stored.content_digest,
        validation_version="image-single-cancelled-media-v1",
        validated_at=_as_utc(now),
        generation_fulfilled_at=_as_utc(fulfilled_at),
        late_disposition=disposition,
        policy_stop_disposition=None,
        automatic_application_allowed=False,
    )


def _append_result_projection(
    original: object,
    stored: StoredMedia,
    receipt: GenerationResultReceipt,
) -> str | None:
    payload = _object(original)
    if payload is None:
        return None
    additions = {
        "kind": "image",
        "url": stored.locator,
        "result_ref": receipt.result_ref,
        "content_digest": stored.content_digest,
    }
    for key, value in additions.items():
        if key in payload and payload[key] != value:
            return None
    payload.update(additions)
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None


def _original_failure_projection(
    *,
    claim: ClaimAuthority,
    intent: CommittedIntent,
    verified: VerifiedImageExecutionInput,
    failure: Failure,
    received_at: datetime,
    evidence_id: str,
    disposition: Literal["user_cancelled", "stopped_late_generation"],
) -> tuple[dict[str, object], str]:
    received = _as_utc(received_at)
    signed_facts = {
        "version": "image-single-provider-failure-v1",
        "owner_id": claim.scope.user_id,
        "task_id": claim.scope.task_id,
        "unit_id": verified.unit_id,
        "step_id": intent.step_id,
        "submission_id": intent.external_submission_id,
        "attempt_id": verified.server_attempt_id,
        "execution_generation": claim.execution_generation,
        "request_digest": intent.request_digest,
        "provider": intent.provider,
        "model_id": intent.model_id,
        "code": failure.code,
        "safe_detail": failure.safe_detail,
        "received_at": received.isoformat(),
        "disposition": disposition,
    }
    encoded = json.dumps(
        signed_facts,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    projection: dict[str, object] = {
        "kind": "provider_failure",
        "code": failure.code,
        "safe_detail": failure.safe_detail,
        "submission_id": intent.external_submission_id,
        "attempt_id": verified.server_attempt_id,
        "execution_generation": claim.execution_generation,
        "request_digest": intent.request_digest,
        "received_at": received.isoformat(),
        "disposition": disposition,
        "evidence_id": evidence_id,
        "evidence_digest": digest,
    }
    return projection, digest


def _append_failure_projection(
    original: object,
    projection: Mapping[str, object],
) -> str | None:
    payload = _object(original)
    if payload is None:
        return None
    existing = payload.get("provider_failure")
    if existing is not None and existing != dict(projection):
        return None
    payload["provider_failure"] = dict(projection)
    try:
        return json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return None


def _failure_projection_base(value: object) -> dict[str, object] | None:
    payload = _object(value)
    if payload is None:
        return None
    if "provider_failure" in payload:
        if not isinstance(payload["provider_failure"], dict):
            return None
        payload.pop("provider_failure")
    return payload


def _safe_stored_media(stored: StoredMedia) -> bool:
    if not _valid_stored_media(stored) or len(stored.locator) > 2048:
        return False
    try:
        parsed = urlsplit(stored.locator)
        return bool(
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and urlsplit(stored.locator).geturl() == stored.locator
        )
    except ValueError:
        return False


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _time_matches(value: object, expected: object) -> bool:
    return (
        isinstance(value, datetime)
        and isinstance(expected, datetime)
        and _as_utc(value) == _as_utc(expected)
    )
