"""Owner cancellation for the authenticated image.single execution graph."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import insert, or_, select, update
from sqlalchemy.orm import Session

from haoai_backend.generation_contracts.records import GenerationResultReceipt
from haoai_backend.generation_contracts.types import (
    ClaimAuthority,
    CommittedIntent,
    Failure,
    OwnerTaskScope,
    StoredMedia,
)
from haoai_backend.generation_credentials.domain import CredentialCrypto, HmacProofAuthority
from haoai_backend.generation_credentials.execution_snapshot import (
    read_original_image_single_execution_facts,
)
from haoai_backend.generation_core.base_schema import (
    AITaskRow,
    BillingUnitRow,
    CreditLogRow,
    ExecutionStepRow,
    ExternalSubmissionRow,
    ResultEvidenceRow,
    TaskSubmissionRow,
    UserCreditRow,
    UserRow,
)
from haoai_backend.generation_core.image_single_intents import (
    _LockedImageGraph as _IntentGraph,
    _execution_binding,
)
from haoai_backend.generation_core.image_single_results import (
    _due_terminal,
    _safe_text,
    _valid_stored_media,
    SqlAlchemyImageSingleResults,
)
from haoai_backend.generation_core.persistence import GenerationRecordRepository
from haoai_backend.generation_core.image_single_cancellation_policy import (
    _CancellationDecision,
    _ImageCancellationGraph,
    _append_failure_projection,
    _append_result_projection,
    _as_utc,
    _cancelled_result_receipt,
    _cancellation_decision,
    _existing_original_provider_failure,
    _failure_projection_base,
    _financial_state_valid,
    _marker_state,
    _object,
    _original_failure_projection,
    _original_result_receipt_matches,
    _persisted_continuation_mode,
    _provider_failure_mode,
    _safe_stored_media,
    _valid_base_graph,
    _valid_continuation_inputs,
    _valid_identity,
    _continuation_mode,
)
from haoai_backend.generation_core.schema import GenerationResultReceiptRow
from haoai_backend.generation_credentials.execution_snapshot import (
    VerifiedImageExecutionInput,
)
from haoai_backend.shared.identity import TrustedActor

SessionFactory = Callable[[], Session]
DbClock = Callable[[], datetime]
IdFactory = Callable[[], str]
CancelOutcome = Literal[
    "settled", "retained", "not_selected", "pending", "terminal_projection"
]
ControlReason = Literal[
    "not_selected", "available", "already_requested", "terminal", "unsafe_task_graph"
]

_TASK_TYPE = "image-single"
_OPERATION = "image.single"
_MARKER_PREFIX = "image_single_cancel:"
_MARKER_PATTERN = re.compile(r"^image_single_cancel:[A-Za-z0-9_-]{1,40}$")
_CANCEL_RESULT = json.dumps(
    {"code": "user_cancelled", "error": "用户已取消图片生成"},
    ensure_ascii=False,
    sort_keys=True,
    separators=(",", ":"),
)


@dataclass(frozen=True, slots=True)
class _Refund:
    owner_id: str
    task_id: str
    unit_id: str
    debit_id: str
    refund_id: str
    amount: int
    balance_before: int
    balance_after: int


@dataclass(slots=True)
class SqlAlchemyImageSingleCancellation:
    """Serialize image.single cancellation with intent and result persistence."""

    session_factory: SessionFactory
    db_clock: DbClock
    id_factory: IdFactory
    crypto: CredentialCrypto
    proof_authority: HmacProofAuthority

    def __post_init__(self) -> None:
        if (
            not callable(self.session_factory)
            or not callable(self.db_clock)
            or not callable(self.id_factory)
            or type(self.crypto) is not CredentialCrypto
            or type(self.proof_authority) is not HmacProofAuthority
        ):
            raise ValueError("image.single cancellation dependencies must be explicit")

    def inspect_controls(
        self, actor: TrustedActor, task_id: str
    ) -> tuple[str | None, ControlReason]:
        if type(actor) is not TrustedActor or not _valid_identity(actor.user_id, task_id):
            return None, "not_selected"
        try:
            with self.session_factory() as session:
                graph = self._load_graph(session, actor.user_id, task_id, lock=False)
                if graph is None:
                    task = session.execute(
                        select(AITaskRow.__table__.c.type, AITaskRow.__table__.c.status)
                        .where(
                            AITaskRow.__table__.c.id == task_id,
                            AITaskRow.__table__.c.user_id == actor.user_id,
                        )
                    ).mappings().one_or_none()
                    return (
                        (task.get("status"), "unsafe_task_graph")
                        if task is not None and task.get("type") == _TASK_TYPE
                        else (None, "not_selected")
                    )
                task = graph.task
                if not _valid_base_graph(graph):
                    return task.get("status"), "unsafe_task_graph"
                marker_state = _marker_state(graph)
                if marker_state == "invalid":
                    return task.get("status"), "unsafe_task_graph"
                if task.get("status") == "cancelled" and marker_state != "valid":
                    return task.get("status"), "unsafe_task_graph"
                if marker_state == "valid":
                    return task.get("status"), "already_requested"
                if task.get("status") in {"completed", "failed", "cancelled"}:
                    if not _financial_state_valid(graph, for_cancel=False):
                        return task.get("status"), "unsafe_task_graph"
                    return task.get("status"), "terminal"
                if task.get("status") not in {"queued", "processing", "reconciling"}:
                    return task.get("status"), "unsafe_task_graph"
                if not _financial_state_valid(graph, for_cancel=True):
                    return task.get("status"), "unsafe_task_graph"
                if self._deadline_elapsed(graph):
                    return task.get("status"), "terminal"
                return task.get("status"), "available"
        except Exception:
            return None, "unsafe_task_graph"

    def cancel_owned(
        self, actor: TrustedActor, task_id: str
    ) -> CancelOutcome:
        if type(actor) is not TrustedActor or not _valid_identity(actor.user_id, task_id):
            return "not_selected"
        marker = self._new_marker()
        if marker is None:
            return "pending"
        try:
            with self.session_factory() as session:
                with session.begin():
                    outcome = self._cancel_locked(session, actor.user_id, task_id, marker)
            if outcome == "due_first":
                return self._settle_due_before_cancel(actor.user_id, task_id)
            return outcome
        except Exception:
            if self._confirm_cancel(actor.user_id, task_id, marker):
                return "settled"
            return "pending"

    def allows_original_result_continuation(
        self,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        fulfilled_at: datetime,
    ) -> bool:
        """Check whether this still-running worker may preserve its original response."""
        if not _valid_continuation_inputs(
            claim, intent, verified, fulfilled_at, allow_lost_signal=True
        ):
            return False
        try:
            with self.session_factory() as session:
                with session.begin():
                    graph = self._load_graph(
                        session, claim.scope.user_id, claim.scope.task_id, lock=True
                    )
                    now = self._now()
                    return bool(
                        graph is not None
                        and now is not None
                        and _continuation_mode(
                            graph, claim, intent, verified, fulfilled_at, now
                        ) is not None
                        and not graph.receipts
                        and not graph.evidences
                    )
        except Exception:
            return False

    def record_original_result(
        self,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        stored: StoredMedia,
        fulfilled_at: datetime,
    ) -> GenerationResultReceipt | Literal["pending", "ownership_lost"]:
        """Persist an already-returned image without restoring its cleared claim."""
        if (
            not _valid_continuation_inputs(
                claim, intent, verified, fulfilled_at, allow_lost_signal=True
            )
            or not _valid_stored_media(stored)
            or _safe_stored_media(stored) is False
        ):
            return "ownership_lost"

        try:
            with self.session_factory() as session:
                with session.begin():
                    graph = self._load_graph(
                        session, claim.scope.user_id, claim.scope.task_id, lock=True
                    )
                    now = self._now()
                    if graph is None or now is None:
                        return "ownership_lost"
                    existing = self._existing_original_result(
                        session, graph, claim, intent, verified, stored, fulfilled_at, now
                    )
                    if existing is not None:
                        return existing
                    mode = _continuation_mode(
                        graph, claim, intent, verified, fulfilled_at, now
                    )
                    if mode is None:
                        return "ownership_lost"
                    if graph.receipts or graph.evidences:
                        return "pending"

                    result_ref = self._new_id()
                    evidence_id = self._new_id()
                    if result_ref is None or evidence_id is None:
                        return "pending"
                    receipt = _cancelled_result_receipt(
                        result_ref=result_ref,
                        evidence_id=evidence_id,
                        claim=claim,
                        intent=intent,
                        verified=verified,
                        stored=stored,
                        now=now,
                        fulfilled_at=fulfilled_at,
                        disposition=mode,
                    )
                    result_value = _append_result_projection(
                        graph.task.get("result"), stored, receipt
                    )
                    if result_value is None:
                        return "pending"

                    task_table = AITaskRow.__table__
                    task_change = session.execute(
                        update(task_table)
                        .where(
                            task_table.c.id == claim.scope.task_id,
                            task_table.c.user_id == claim.scope.user_id,
                            task_table.c.type == _TASK_TYPE,
                            task_table.c.status == graph.task.get("status"),
                            task_table.c.result == graph.task.get("result"),
                            task_table.c.request_data == graph.task.get("request_data"),
                            task_table.c.execution_generation == claim.execution_generation,
                            task_table.c.user_cancelled_at == graph.task.get("user_cancelled_at"),
                            task_table.c.cancellation_reason == graph.task.get("cancellation_reason"),
                            task_table.c.claimed_by == graph.task.get("claimed_by"),
                            task_table.c.claim_token == graph.task.get("claim_token"),
                            task_table.c.lease_until == graph.task.get("lease_until"),
                        )
                        .values(result=result_value, updated_at=_db_time(now))
                    )
                    if task_change.rowcount != 1:
                        raise _CancellationWriteConflict

                    if mode == "user_cancelled":
                        unit_change = session.execute(
                            update(BillingUnitRow.__table__)
                            .where(
                                BillingUnitRow.__table__.c.id == verified.unit_id,
                                BillingUnitRow.__table__.c.task_id == claim.scope.task_id,
                                BillingUnitRow.__table__.c.result_status.in_(("pending", "unknown")),
                                BillingUnitRow.__table__.c.billing_status == graph.unit.get("billing_status"),
                                BillingUnitRow.__table__.c.debited_amount == graph.unit.get("debited_amount"),
                                BillingUnitRow.__table__.c.refunded_amount == graph.unit.get("refunded_amount"),
                                BillingUnitRow.__table__.c.user_cancelled_at == graph.unit.get("user_cancelled_at"),
                                BillingUnitRow.__table__.c.cancellation_reason == graph.unit.get("cancellation_reason"),
                                BillingUnitRow.__table__.c.first_intent_at == _db_time(intent.first_intent_at),
                                BillingUnitRow.__table__.c.deadline_at == _db_time(intent.deadline_at),
                            )
                            .values(
                                result_status="succeeded",
                                success_confirmed_at=_db_time(now),
                                updated_at=_db_time(now),
                            )
                        )
                        if unit_change.rowcount != 1:
                            raise _CancellationWriteConflict

                    step_change = session.execute(
                        update(ExecutionStepRow.__table__)
                        .where(
                            ExecutionStepRow.__table__.c.id == intent.step_id,
                            ExecutionStepRow.__table__.c.billing_unit_id == verified.unit_id,
                            ExecutionStepRow.__table__.c.execution_status == graph.step.get("execution_status"),
                            ExecutionStepRow.__table__.c.input_digest == intent.request_digest,
                        )
                        .values(execution_status="result_observed", updated_at=_db_time(now))
                    )
                    if step_change.rowcount != 1:
                        raise _CancellationWriteConflict

                    submission_change = session.execute(
                        update(ExternalSubmissionRow.__table__)
                        .where(
                            ExternalSubmissionRow.__table__.c.id == intent.external_submission_id,
                            ExternalSubmissionRow.__table__.c.step_id == intent.step_id,
                            ExternalSubmissionRow.__table__.c.submission_key == graph.external.get("submission_key"),
                            ExternalSubmissionRow.__table__.c.request_digest == intent.request_digest,
                            ExternalSubmissionRow.__table__.c.submission_status == graph.external.get("submission_status"),
                            ExternalSubmissionRow.__table__.c.external_task_id.is_(None),
                            ExternalSubmissionRow.__table__.c.intent_at == _db_time(intent.first_intent_at),
                            ExternalSubmissionRow.__table__.c.deadline_at == _db_time(intent.deadline_at),
                        )
                        .values(
                            submission_status="completed",
                            submitted_at=_db_time(now),
                            updated_at=_db_time(now),
                        )
                    )
                    if submission_change.rowcount != 1:
                        raise _CancellationWriteConflict

                    session.execute(
                        insert(ResultEvidenceRow.__table__).values(
                            id=evidence_id,
                            step_id=intent.step_id,
                            submission_id=intent.external_submission_id,
                            evidence_key=f"image-single-result-v1:{intent.external_submission_id}",
                            source="provider",
                            evidence_kind="provider_image",
                            payload_digest=stored.content_digest,
                            result_location=stored.locator,
                            result_digest=stored.content_digest,
                            received_at=_db_time(receipt.generation_fulfilled_at),
                            validity="valid",
                            application_status="pending",
                            applied_at=None,
                        )
                    )
                    write = GenerationRecordRepository(session).stage_record(receipt)
                    if write.status != "created":
                        raise _CancellationWriteConflict
        except Exception:
            # Any uncertain commit is confirmed by the stable original evidence key.
            pass

        confirmed = self._confirm_original_result(
            claim, intent, verified, stored, fulfilled_at
        )
        return confirmed if confirmed is not None else "pending"

    def record_original_provider_failure(
        self,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        failure: Failure,
        fulfilled_at: datetime,
        *,
        provider_request_started: bool,
    ) -> Literal["recorded", "pending", "ownership_lost"]:
        """Keep one explicit rejection from the already-sent original request."""
        if (
            not _valid_continuation_inputs(
                claim, intent, verified, fulfilled_at, allow_lost_signal=True
            )
            or type(failure) is not Failure
            or failure.code != "provider_rejected"
            or not _safe_text(failure.safe_detail, 1000)
            or provider_request_started is not True
        ):
            return "ownership_lost"

        try:
            with self.session_factory() as session:
                with session.begin():
                    graph = self._load_graph(
                        session, claim.scope.user_id, claim.scope.task_id, lock=True
                    )
                    now = self._now()
                    if graph is None or now is None:
                        return "ownership_lost"
                    existing = _existing_original_provider_failure(
                        graph,
                        claim,
                        intent,
                        verified,
                        failure,
                        fulfilled_at,
                        now,
                    )
                    if existing:
                        return "recorded"
                    mode = _provider_failure_mode(
                        graph, claim, intent, verified, fulfilled_at, now
                    )
                    if mode is None or graph.receipts or graph.evidences:
                        return "pending"

                    evidence_id = self._new_id()
                    if evidence_id is None:
                        return "pending"
                    projection, payload_digest = _original_failure_projection(
                        claim=claim,
                        intent=intent,
                        verified=verified,
                        failure=failure,
                        received_at=fulfilled_at,
                        evidence_id=evidence_id,
                        disposition=mode,
                    )
                    task_result = _append_failure_projection(
                        graph.task.get("result"), projection
                    )
                    if task_result is None:
                        return "pending"

                    task_table = AITaskRow.__table__
                    changed = session.execute(
                        update(task_table)
                        .where(
                            task_table.c.id == claim.scope.task_id,
                            task_table.c.user_id == claim.scope.user_id,
                            task_table.c.type == _TASK_TYPE,
                            task_table.c.status == graph.task.get("status"),
                            task_table.c.result == graph.task.get("result"),
                            task_table.c.request_data == graph.task.get("request_data"),
                            task_table.c.execution_generation == claim.execution_generation,
                            task_table.c.user_cancelled_at == graph.task.get("user_cancelled_at"),
                            task_table.c.cancellation_reason == graph.task.get("cancellation_reason"),
                            task_table.c.claimed_by == graph.task.get("claimed_by"),
                            task_table.c.claim_token == graph.task.get("claim_token"),
                            task_table.c.lease_until == graph.task.get("lease_until"),
                        )
                        .values(result=task_result, updated_at=_db_time(now))
                    )
                    if changed.rowcount != 1:
                        raise _CancellationWriteConflict
                    session.execute(
                        insert(ResultEvidenceRow.__table__).values(
                            id=evidence_id,
                            step_id=intent.step_id,
                            submission_id=intent.external_submission_id,
                            evidence_key=(
                                f"image-single-provider-failure-v1:"
                                f"{intent.external_submission_id}"
                            ),
                            source="provider",
                            evidence_kind="provider_failure",
                            payload_digest=payload_digest,
                            result_location=None,
                            result_digest=payload_digest,
                            received_at=_db_time(fulfilled_at),
                            validity="valid",
                            application_status="pending",
                            applied_at=None,
                        )
                    )
        except Exception:
            # Confirm an uncertain commit by the immutable original evidence key.
            pass
        return (
            "recorded"
            if self._confirm_original_provider_failure(
                claim, intent, verified, failure, fulfilled_at
            )
            else "pending"
        )


    def _confirm_original_provider_failure(
        self,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        failure: Failure,
        fulfilled_at: datetime,
    ) -> bool:
        try:
            with self.session_factory() as session:
                graph = self._load_graph(
                    session, claim.scope.user_id, claim.scope.task_id, lock=False
                )
                now = self._now()
                return bool(
                    graph is not None
                    and now is not None
                    and _valid_base_graph(graph)
                    and _existing_original_provider_failure(
                        graph, claim, intent, verified, failure, fulfilled_at, now
                    )
                )
        except Exception:
            return False


    def _existing_original_result(
        self,
        session: Session,
        graph: _ImageCancellationGraph,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        stored: StoredMedia,
        fulfilled_at: datetime,
        now: datetime,
    ) -> GenerationResultReceipt | None:
        external = graph.external
        if external is None:
            return None
        mode = _persisted_continuation_mode(
            graph, claim, intent, verified, fulfilled_at, now
        )
        if mode is None or len(graph.receipts) != 1:
            return None
        receipt_row = graph.receipts[0]
        receipt_ref = receipt_row.get("result_ref")
        result_ref = GenerationRecordRepository(session).find_result_receipt(
            claim.scope.user_id, claim.scope.task_id, receipt_ref
        ) if isinstance(receipt_ref, str) else None
        if result_ref is None:
            return None
        return (
            result_ref
            if _original_result_receipt_matches(
                graph,
                claim,
                intent,
                verified,
                stored,
                fulfilled_at,
                mode,
                result_ref,
            )
            else None
        )


    def _confirm_original_result(
        self,
        claim: ClaimAuthority,
        intent: CommittedIntent,
        verified: VerifiedImageExecutionInput,
        stored: StoredMedia,
        fulfilled_at: datetime,
    ) -> GenerationResultReceipt | None:
        try:
            with self.session_factory() as session:
                graph = self._load_graph(
                    session, claim.scope.user_id, claim.scope.task_id, lock=False
                )
                now = self._now()
                if graph is None or now is None or not _valid_base_graph(graph):
                    return None
                return self._existing_original_result(
                    session, graph, claim, intent, verified, stored, fulfilled_at, now
                )
        except Exception:
            return None

    def _cancel_locked(
        self, session: Session, owner_id: str, task_id: str, marker: str
    ) -> CancelOutcome | Literal["due_first"]:
        graph = self._load_graph(session, owner_id, task_id, lock=True)
        if graph is None:
            return "not_selected"
        now = self._now()
        if now is None:
            return "pending"
        decision = _cancellation_decision(graph, now)
        if decision.disposition != "cancel":
            return decision.disposition

        refund = None
        if not decision.started:
            refund = self._stage_refund(session, graph)
            if refund is False:
                return "pending"
            if isinstance(refund, _Refund) and refund.amount != decision.refund_amount:
                return "pending"
            if refund is None and decision.refund_amount != 0:
                return "pending"

        fresh_now = self._now()
        if fresh_now is None:
            return "pending"
        fresh_decision = _cancellation_decision(graph, fresh_now)
        if fresh_decision.disposition != "cancel":
            return fresh_decision.disposition
        if fresh_decision.started != decision.started:
            return "pending"
        return self._apply_cancel_decision(
            session,
            graph,
            owner_id=owner_id,
            task_id=task_id,
            marker=marker,
            decision=decision,
            refund=refund if isinstance(refund, _Refund) else None,
            now=fresh_now,
        )

    def _apply_cancel_decision(
        self,
        session: Session,
        graph: _ImageCancellationGraph,
        *,
        owner_id: str,
        task_id: str,
        marker: str,
        decision: _CancellationDecision,
        refund: _Refund | None,
        now: datetime,
    ) -> Literal["settled", "pending"]:
        """Apply the policy decision with locked SQL updates and exact CAS checks."""
        started = decision.started
        task = graph.task
        cancelled_result = (
            task.get("result")
            if task.get("result") is not None
            else _CANCEL_RESULT
        )
        task_table = AITaskRow.__table__
        changed_task = session.execute(
            update(task_table)
            .where(
                task_table.c.id == task_id,
                task_table.c.user_id == owner_id,
                task_table.c.type == _TASK_TYPE,
                task_table.c.status == task.get("status"),
                task_table.c.user_cancelled_at.is_(None),
                task_table.c.cancellation_reason.is_(None),
                task_table.c.request_data == task.get("request_data"),
                task_table.c.result == task.get("result"),
                task_table.c.execution_generation == task.get("execution_generation"),
                task_table.c.claim_token == task.get("claim_token"),
                task_table.c.claimed_by == task.get("claimed_by"),
            )
            .values(
                status="cancelled",
                billing_status=(
                    task.get("billing_status")
                    if started
                    else "no_charge"
                    if graph.unit.get("debited_amount") == 0
                    else "refunded"
                ),
                claimed_by=None,
                claim_token=None,
                lease_until=None,
                user_cancelled_at=_db_time(now),
                cancellation_reason=marker,
                progress=100,
                progress_message="用户已取消图片生成",
                result=cancelled_result,
                updated_at=_db_time(now),
            )
        )
        if changed_task.rowcount != 1:
            raise _CancellationWriteConflict

        unit_values: dict[str, object] = {
            "user_cancelled_at": _db_time(now),
            "cancellation_reason": marker,
            "updated_at": _db_time(now),
        }
        if not started:
            amount = int(graph.unit["debited_amount"])
            unit_values.update(
                result_status="failed",
                billing_status="no_charge" if amount == 0 else "refunded",
                refunded_amount=amount,
            )
        unit_table = BillingUnitRow.__table__
        changed_unit = session.execute(
            update(unit_table)
            .where(
                unit_table.c.id == graph.unit["id"],
                unit_table.c.task_id == task_id,
                unit_table.c.user_cancelled_at.is_(None),
                unit_table.c.cancellation_reason.is_(None),
                unit_table.c.billing_status == graph.unit.get("billing_status"),
                unit_table.c.result_status == graph.unit.get("result_status"),
                unit_table.c.debited_amount == graph.unit.get("debited_amount"),
                unit_table.c.refunded_amount == graph.unit.get("refunded_amount"),
                unit_table.c.first_intent_at == graph.unit.get("first_intent_at"),
                unit_table.c.deadline_at == graph.unit.get("deadline_at"),
            )
            .values(**unit_values)
        )
        if changed_unit.rowcount != 1:
            raise _CancellationWriteConflict

        if not started:
            changed_step = session.execute(
                update(ExecutionStepRow.__table__)
                .where(
                    ExecutionStepRow.__table__.c.id == graph.step["id"],
                    ExecutionStepRow.__table__.c.billing_unit_id == graph.unit["id"],
                    ExecutionStepRow.__table__.c.execution_status == "prepared",
                )
                .values(execution_status="failed", updated_at=_db_time(now))
            )
            if changed_step.rowcount != 1:
                raise _CancellationWriteConflict
        if isinstance(refund, _Refund):
            self._apply_refund(session, refund, now)
        session.flush()
        if not self._confirm_graph(session, owner_id, task_id, marker, started, refund):
            raise _CancellationWriteConflict
        return "settled"

    def _load_graph(
        self, session: Session, owner_id: str, task_id: str, *, lock: bool
    ) -> _ImageCancellationGraph | None:
        lock_clause = lambda query: query.with_for_update() if lock else query
        user = session.execute(
            lock_clause(select(UserRow.__table__.c.id).where(UserRow.__table__.c.id == owner_id))
        ).scalar_one_or_none()
        if user is None:
            return None
        task_row = session.execute(
            lock_clause(
                select(AITaskRow.__table__).where(
                    AITaskRow.__table__.c.id == task_id,
                    AITaskRow.__table__.c.user_id == owner_id,
                )
            )
        ).mappings().one_or_none()
        if task_row is None:
            return None
        task = dict(task_row)
        if task.get("type") != _TASK_TYPE:
            return None
        units = session.execute(
            lock_clause(
                select(BillingUnitRow.__table__)
                .where(BillingUnitRow.__table__.c.task_id == task_id)
                .order_by(BillingUnitRow.__table__.c.id)
            )
        ).mappings().all()
        if len(units) != 1:
            return None
        unit = dict(units[0])
        steps = session.execute(
            lock_clause(
                select(ExecutionStepRow.__table__)
                .where(ExecutionStepRow.__table__.c.billing_unit_id == unit["id"])
                .order_by(ExecutionStepRow.__table__.c.step_order, ExecutionStepRow.__table__.c.id)
            )
        ).mappings().all()
        if len(steps) != 1:
            return None
        step = dict(steps[0])
        request_data = _object(task.get("request_data"))
        if request_data is None:
            return None
        parent_id = request_data.get("submission_id")
        if not isinstance(parent_id, str) or not parent_id:
            return None
        parent_row = session.execute(
            lock_clause(
                select(TaskSubmissionRow.__table__).where(
                    TaskSubmissionRow.__table__.c.id == parent_id,
                    TaskSubmissionRow.__table__.c.user_id == owner_id,
                )
            )
        ).mappings().one_or_none()
        if parent_row is None:
            return None
        parent = dict(parent_row)
        externals = session.execute(
            lock_clause(
                select(ExternalSubmissionRow.__table__)
                .where(ExternalSubmissionRow.__table__.c.step_id == step["id"])
                .order_by(ExternalSubmissionRow.__table__.c.id)
            )
        ).mappings().all()
        if len(externals) > 1:
            return None
        external = dict(externals[0]) if externals else None
        raw_graph = _IntentGraph(
            task=task,
            unit=unit,
            step=step,
            parent_submission=parent,
            request_data=request_data,
            existing_submissions=tuple(externals),
        )
        binding = _execution_binding(raw_graph)
        if binding is None:
            return None
        facts = read_original_image_single_execution_facts(
            session,
            binding,
            crypto=self.crypto,
            proof_authority=self.proof_authority,
        )
        if facts is None:
            return None
        wallet_row = None
        if lock:
            wallet_row = session.execute(
                select(UserCreditRow.__table__)
                .where(UserCreditRow.__table__.c.user_id == owner_id)
                .with_for_update()
            ).mappings().one_or_none()
        else:
            wallet_row = session.execute(
                select(UserCreditRow.__table__).where(
                    UserCreditRow.__table__.c.user_id == owner_id
                )
            ).mappings().one_or_none()
        ledgers = session.execute(
            lock_clause(
                select(CreditLogRow.__table__)
                .where(
                    or_(
                        CreditLogRow.__table__.c.task_id == task_id,
                        CreditLogRow.__table__.c.billing_unit_id == unit["id"],
                    )
                )
                .order_by(CreditLogRow.__table__.c.id)
            )
        ).mappings().all()
        evidences = session.execute(
            lock_clause(
                select(ResultEvidenceRow.__table__)
                .where(ResultEvidenceRow.__table__.c.step_id == step["id"])
                .order_by(ResultEvidenceRow.__table__.c.id)
            )
        ).mappings().all()
        receipts = session.execute(
            lock_clause(
                select(GenerationResultReceiptRow.__table__)
                .where(
                    or_(
                        GenerationResultReceiptRow.__table__.c.task_id == task_id,
                        GenerationResultReceiptRow.__table__.c.unit_id == unit["id"],
                    )
                )
                .order_by(GenerationResultReceiptRow.__table__.c.result_ref)
            )
        ).mappings().all()
        return _ImageCancellationGraph(
            task=task,
            unit=unit,
            step=step,
            parent=parent,
            request_data=request_data,
            external=external,
            binding=binding,
            facts=facts,
            ledgers=tuple(dict(row) for row in ledgers),
            evidences=tuple(dict(row) for row in evidences),
            receipts=tuple(dict(row) for row in receipts),
            wallet=None if wallet_row is None else dict(wallet_row),
        )


    def _stage_refund(
        self, session: Session, graph: _ImageCancellationGraph
    ) -> _Refund | None | Literal[False]:
        unit, task = graph.unit, graph.task
        if unit.get("debited_amount") == 0:
            return None
        amount = unit.get("debited_amount")
        if type(amount) is not int or graph.wallet is None:
            return False
        debit = next((row for row in graph.ledgers if row.get("type") == "usage"), None)
        if debit is None:
            return False
        refund_id = self._new_id()
        balance = graph.wallet.get("credits")
        if refund_id is None or type(balance) is not int:
            return False
        return _Refund(
            owner_id=str(task["user_id"]),
            task_id=str(task["id"]),
            unit_id=str(unit["id"]),
            debit_id=str(debit["id"]),
            refund_id=refund_id,
            amount=amount,
            balance_before=balance,
            balance_after=balance + amount,
        )

    def _apply_refund(self, session: Session, refund: _Refund, now: datetime) -> None:
        changed = session.execute(
            update(UserCreditRow.__table__)
            .where(
                UserCreditRow.__table__.c.user_id == refund.owner_id,
                UserCreditRow.__table__.c.credits == refund.balance_before,
            )
            .values(credits=refund.balance_after, updated_at=_db_time(now))
        )
        if changed.rowcount != 1:
            raise _CancellationWriteConflict
        session.execute(
            insert(CreditLogRow.__table__).values(
                id=refund.refund_id,
                user_id=refund.owner_id,
                amount=refund.amount,
                balance_after=refund.balance_after,
                type="refund",
                description="image.single user cancellation before provider intent",
                task_id=refund.task_id,
                business_key=f"refund:{refund.unit_id}",
                billing_unit_id=refund.unit_id,
                related_debit_id=refund.debit_id,
                created_at=_db_time(now),
            )
        )

    def _confirm_graph(
        self,
        session: Session,
        owner_id: str,
        task_id: str,
        marker: str,
        started: bool,
        refund: _Refund | None | Literal[False],
    ) -> bool:
        graph = self._load_graph(session, owner_id, task_id, lock=True)
        if (
            graph is None
            or not _valid_base_graph(graph)
            or _marker_state(graph) != "valid"
            or graph.task.get("cancellation_reason") != marker
        ):
            return False
        if started:
            return graph.external is not None and graph.task.get("status") == "cancelled"
        if graph.external is not None or graph.task.get("status") != "cancelled":
            return False
        if not _financial_state_valid(graph, for_cancel=False):
            return False
        if isinstance(refund, _Refund):
            actual = next(
                (
                    row
                    for row in graph.ledgers
                    if row.get("business_key") == f"refund:{refund.unit_id}"
                ),
                None,
            )
            return bool(
                actual is not None
                and actual.get("id") == refund.refund_id
                and actual.get("amount") == refund.amount
                and actual.get("related_debit_id") == refund.debit_id
            )
        return graph.unit.get("debited_amount") == 0

    def _confirm_cancel(self, owner_id: str, task_id: str, marker: str) -> bool:
        try:
            with self.session_factory() as session:
                graph = self._load_graph(session, owner_id, task_id, lock=False)
                if graph is None or not _valid_base_graph(graph):
                    return False
                return (
                    graph.task.get("status") == "cancelled"
                    and graph.task.get("cancellation_reason") == marker
                    and _marker_state(graph) == "valid"
                )
        except Exception:
            return False

    def _settle_due_before_cancel(self, owner_id: str, task_id: str) -> CancelOutcome:
        result = SqlAlchemyImageSingleResults(
            self.session_factory, self.db_clock, self.id_factory
        ).settle_due(OwnerTaskScope(owner_id, task_id, _OPERATION))
        return "terminal_projection" if result in {"settled", "retained"} else "pending"

    def _deadline_elapsed(self, graph: _ImageCancellationGraph) -> bool:
        deadline = graph.unit.get("deadline_at")
        now = self._now()
        return (
            isinstance(deadline, datetime)
            and now is not None
            and _as_utc(deadline) <= now
        )

    def _new_id(self) -> str | None:
        try:
            value = self.id_factory()
        except Exception:
            return None
        return value if isinstance(value, str) and 1 <= len(value) <= 36 else None

    def _new_marker(self) -> str | None:
        value = self._new_id()
        marker = f"{_MARKER_PREFIX}{value}" if value is not None else ""
        return marker if _MARKER_PATTERN.fullmatch(marker) else None

    def _now(self) -> datetime | None:
        try:
            value = self.db_clock()
        except Exception:
            return None
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)


class _CancellationWriteConflict(RuntimeError):
    """Abort every state write if the owner graph or financial CAS moved."""


def _db_time(value: datetime) -> datetime:
    return _as_utc(value).replace(tzinfo=None)


__all__ = ("SqlAlchemyImageSingleCancellation",)
