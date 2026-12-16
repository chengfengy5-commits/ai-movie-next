from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from itertools import count
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from haoai_backend.generation_catalog.domain import ModelSource
from haoai_backend.generation_catalog.tables import system_models
from haoai_backend.generation_credentials.application import build_credential_registry
from haoai_backend.generation_credentials.domain import (
    RegistrationStaged,
    make_server_attempt,
)
from haoai_backend.generation_credentials.execution_snapshot import (
    read_original_image_single_execution_facts,
    read_original_image_single_execution_input,
)
from haoai_backend.generation_credentials.persistence import credential_bindings
from haoai_backend.generation_core.base_schema import (
    AITaskRow,
    BillingUnitRow,
    CreditLogRow,
    ExecutionStepRow,
    ExternalSubmissionRow,
    UserCreditRow,
)
from haoai_backend.generation_core.image_single_cancellation import (
    SqlAlchemyImageSingleCancellation,
)
from haoai_backend.shared.identity import TrustedActor
from haoai_backend.task_observation.http import build_task_observation_router
from haoai_backend.task_observation.persistence import SqlAlchemyTaskObservationUnitOfWork
from test_image_single_intents import _claimed_image_task, _intents
from test_image_single_worker import _admitted_image_task
from test_admission_staging import _joint_allow_credential_rotation
from test_execution_snapshot_reader import _binding_from_committed_rows


NOW = datetime(2026, 10, 16, 2, 0, 30, tzinfo=timezone.utc)


class _LegacyWriter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def request_cancel(self, task_id: str) -> bool:
        self.calls.append(task_id)
        return True


def _send(app: FastAPI, method: str, path: str) -> httpx.Response:
    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://image-single-cancel.test",
        ) as client:
            return await client.request(method, path)

    return asyncio.run(perform())


def _service(environment) -> SqlAlchemyImageSingleCancellation:
    capabilities = environment.capabilities
    assert capabilities.crypto is not None
    assert capabilities.proof_authority is not None
    identifier = count()
    return SqlAlchemyImageSingleCancellation(
        session_factory=lambda: Session(environment.engine),
        db_clock=lambda: NOW,
        id_factory=lambda: f"image-cancel-{next(identifier):04d}",
        crypto=capabilities.crypto,
        proof_authority=capabilities.proof_authority,
    )


def _router_app(environment, cancellation, legacy_writer, haoai_group=None) -> FastAPI:
    def resolve_actor(_request) -> TrustedActor:
        with Session(environment.engine) as session:
            owner_id = session.execute(select(AITaskRow.user_id).limit(1)).scalar_one()
        return TrustedActor(user_id=owner_id)

    app = FastAPI()
    app.include_router(
        build_task_observation_router(
            uow_factory=lambda: SqlAlchemyTaskObservationUnitOfWork(
                Session(environment.engine)
            ),
            resolve_account_actor=resolve_actor,
            resolve_active_actor=resolve_actor,
            cancellation_writer=legacy_writer,
            haoai_group_cancellation=haoai_group,
            image_single_cancellation=cancellation,
        )
    )
    return app


def test_real_admission_graph_cancels_before_intent_with_one_exact_refund(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, task_id = _admitted_image_task(
        tmp_path, monkeypatch, "image-cancel-before-intent-http"
    )
    cancellation = _service(environment)
    legacy_writer = _LegacyWriter()
    app = _router_app(environment, cancellation, legacy_writer)

    with Session(environment.engine) as reader:
        before_task = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        before_unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        before_wallet = reader.execute(
            select(UserCreditRow.credits).where(
                UserCreditRow.user_id == before_task["user_id"]
            )
        ).scalar_one()
        before_ledgers = reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id
            )
        ).scalar_one()

    locking_selects: list[object] = []

    def detect_row_lock(orm_execute_state) -> None:
        if getattr(orm_execute_state.statement, "_for_update_arg", None) is not None:
            locking_selects.append(orm_execute_state.statement)

    event.listen(Session, "do_orm_execute", detect_row_lock)
    try:
        controls = _send(app, "GET", f"/api/chat/tasks/{task_id}/controls")
    finally:
        event.remove(Session, "do_orm_execute", detect_row_lock)

    assert controls.status_code == 200
    assert controls.json()["cancel"] == {"allowed": True, "reason": "available"}
    assert locking_selects == []
    with Session(environment.engine) as reader:
        after_get = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        after_get_unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        assert after_get["updated_at"] == before_task["updated_at"]
        assert after_get_unit["updated_at"] == before_unit["updated_at"]
        assert reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id
            )
        ).scalar_one() == before_ledgers

    cancelled = _send(
        app,
        "POST",
        f"/api/chat/batch-optimize/{task_id}/cancel",
    )

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json() == {"task_id": task_id, "status": "cancelling"}
    assert legacy_writer.calls == []
    with Session(environment.engine) as reader:
        task = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        refunds = reader.execute(
            select(CreditLogRow.__table__).where(
                CreditLogRow.__table__.c.task_id == task_id,
                CreditLogRow.__table__.c.type == "refund",
            )
        ).mappings().all()
        wallet = reader.execute(
            select(UserCreditRow.credits).where(
                UserCreditRow.user_id == task["user_id"]
            )
        ).scalar_one()
        assert task["status"] == "cancelled"
        assert task["user_cancelled_at"] is not None
        assert task["cancellation_reason"] == unit["cancellation_reason"]
        assert task["result"] is not None
        assert unit["result_status"] == "failed"
        assert unit["billing_status"] == task["billing_status"] == "refunded"
        assert unit["refunded_amount"] == unit["debited_amount"] == 3
        assert len(refunds) == 1
        assert refunds[0]["business_key"] == f"refund:{unit['id']}"
        assert refunds[0]["amount"] == 3
        assert wallet == before_wallet + 3
        assert reader.execute(
            select(func.count()).select_from(ExternalSubmissionRow).where(
                ExternalSubmissionRow.__table__.c.step_id.in_(
                    select(ExecutionStepRow.__table__.c.id).where(
                        ExecutionStepRow.__table__.c.billing_unit_id == unit["id"]
                    )
                )
            )
        ).scalar_one() == 0

    replay = _send(
        app,
        "POST",
        f"/api/chat/batch-optimize/{task_id}/cancel",
    )
    assert replay.status_code == 200
    assert legacy_writer.calls == []
    with Session(environment.engine) as reader:
        assert reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id,
                CreditLogRow.type == "refund",
            )
        ).scalar_one() == 1
        assert reader.execute(
            select(UserCreditRow.credits).where(
                UserCreditRow.user_id == before_task["user_id"]
            )
        ).scalar_one() == before_wallet + 3
    environment.engine.dispose()


def test_byok_cancellation_before_intent_records_no_financial_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, task_id = _admitted_image_task(
        tmp_path,
        monkeypatch,
        "image-cancel-byok-before-intent",
        model_source=ModelSource.USER,
        wallet_credits=None,
    )
    cancellation = _service(environment)
    legacy_writer = _LegacyWriter()
    app = _router_app(environment, cancellation, legacy_writer)

    controls = _send(app, "GET", f"/api/chat/tasks/{task_id}/controls")
    assert controls.status_code == 200
    assert controls.json()["cancel"] == {"allowed": True, "reason": "available"}

    cancelled = _send(app, "POST", f"/api/chat/batch-optimize/{task_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    with Session(environment.engine) as reader:
        task = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        assert task["status"] == "cancelled"
        assert unit["result_status"] == "failed"
        assert task["billing_status"] == unit["billing_status"] == "no_charge"
        assert unit["debited_amount"] == unit["refunded_amount"] == 0
        assert reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id
            )
        ).scalar_one() == 0
    assert legacy_writer.calls == []
    environment.engine.dispose()


def test_disabled_current_model_and_binding_do_not_block_original_refund(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_key = "image-cancel-after-model-and-binding-disabled"
    environment, task_id = _admitted_image_task(tmp_path, monkeypatch, raw_key)
    capabilities = environment.capabilities
    authority = capabilities.proof_authority
    record = capabilities.enrollment_source.records[0]
    assert authority is not None
    cancellation = _service(environment)
    legacy_writer = _LegacyWriter()
    app = _router_app(environment, cancellation, legacy_writer)

    with _joint_allow_credential_rotation(environment.engine):
        with Session(environment.engine) as session:
            task = session.execute(
                select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
            ).mappings().one()
            binding_row = session.execute(
                select(credential_bindings).where(
                    credential_bindings.c.source == record.scope.source,
                    credential_bindings.c.row_id == record.scope.row_id,
                    credential_bindings.c.owner_or_system == record.scope.owner_or_system,
                    credential_bindings.c.provider == record.scope.provider,
                )
            ).mappings().one()
            disable_attempt = make_server_attempt(
                authority,
                attempt_id="image-cancel-disable-original-binding",
                actor_id=task["user_id"],
                operation="disable",
                scope=record.scope,
                expected_revision=binding_row["revision"],
                predecessor_version=binding_row["current_version"],
                protected_record_id=record.record_id,
            )
            registry = build_credential_registry(capabilities)
            staged = registry.stage_disable_binding(
                session,
                TrustedActor(user_id=task["user_id"]),
                record.scope,
                binding_row["revision"],
                disable_attempt,
            )
            assert isinstance(staged, RegistrationStaged)
            session.commit()

    with environment.engine.begin() as connection:
        changed = connection.execute(
            update(system_models)
            .where(system_models.c.id == record.scope.row_id)
            .values(is_active=False)
        )
        assert changed.rowcount == 1

    with Session(environment.engine) as session:
        binding = _binding_from_committed_rows(
            session,
            task_id=task_id,
            raw_key=raw_key,
        )
        facts = read_original_image_single_execution_facts(
            session,
            binding,
            crypto=capabilities.crypto,
            proof_authority=authority,
        )
        assert facts is not None
        assert read_original_image_single_execution_input(
            session,
            binding,
            registry=registry,
            crypto=capabilities.crypto,
            proof_authority=authority,
        ) is None

    controls = _send(app, "GET", f"/api/chat/tasks/{task_id}/controls")
    assert controls.status_code == 200
    assert controls.json()["cancel"] == {"allowed": True, "reason": "available"}
    cancelled = _send(app, "POST", f"/api/chat/batch-optimize/{task_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text

    with Session(environment.engine) as reader:
        task = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        assert task["status"] == "cancelled"
        assert task["billing_status"] == unit["billing_status"] == "refunded"
        assert unit["refunded_amount"] == unit["debited_amount"] == 3
        assert reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id,
                CreditLogRow.type == "refund",
            )
        ).scalar_one() == 1
        assert reader.execute(
            select(func.count()).select_from(ExternalSubmissionRow).where(
                ExternalSubmissionRow.step_id == binding.step_id
            )
        ).scalar_one() == 0
    assert legacy_writer.calls == []
    environment.engine.dispose()


def test_cancel_after_original_intent_retains_fee_and_external_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, claim = _claimed_image_task(
        tmp_path, monkeypatch, "image-cancel-after-original-intent"
    )
    prepared = _intents(environment).prepare(claim)
    assert prepared.disposition == "committed"
    assert prepared.intent is not None
    task_id = claim.scope.task_id
    cancellation = _service(environment)
    legacy_writer = _LegacyWriter()
    app = _router_app(environment, cancellation, legacy_writer)

    controls = _send(app, "GET", f"/api/chat/tasks/{task_id}/controls")
    assert controls.status_code == 200
    assert controls.json()["cancel"] == {"allowed": True, "reason": "available"}

    cancelled = _send(app, "POST", f"/api/chat/batch-optimize/{task_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    with Session(environment.engine) as reader:
        task = reader.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        unit = reader.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        step = reader.execute(
            select(ExecutionStepRow.__table__).where(
                ExecutionStepRow.__table__.c.id == prepared.intent.step_id
            )
        ).mappings().one()
        submission = reader.execute(
            select(ExternalSubmissionRow.__table__).where(
                ExternalSubmissionRow.__table__.c.id
                == prepared.intent.external_submission_id
            )
        ).mappings().one()
        assert task["status"] == "cancelled"
        assert task["billing_status"] == unit["billing_status"] == "charged"
        assert task["user_cancelled_at"] == unit["user_cancelled_at"]
        assert unit["result_status"] == "pending"
        assert unit["refunded_amount"] == 0
        assert step["execution_status"] == "submitting"
        assert submission["submission_status"] == "submitting"
        assert submission["id"] == prepared.intent.external_submission_id
        assert reader.execute(
            select(func.count()).select_from(CreditLogRow).where(
                CreditLogRow.task_id == task_id,
                CreditLogRow.type == "refund",
            )
        ).scalar_one() == 0
    assert legacy_writer.calls == []
    environment.engine.dispose()


@pytest.mark.parametrize("with_group_adapter", (False, True))
def test_contradictory_registered_graph_version_alias_fails_closed_for_controls_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_group_adapter: bool,
) -> None:
    environment, task_id = _admitted_image_task(
        tmp_path, monkeypatch, "image-cancel-contradictory-graph-version"
    )
    cancellation = _service(environment)
    with Session(environment.engine) as session:
        task = session.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        request = json.loads(task["request_data"])
        request["graph_version"] = "video-haoai-attempt-group-v1"
        session.execute(
            update(AITaskRow.__table__)
            .where(AITaskRow.__table__.c.id == task_id)
            .values(request_data=json.dumps(request))
        )
        session.commit()

    legacy_writer = _LegacyWriter()

    class GroupProbe:
        def inspect_controls(self, actor: TrustedActor, selected_task_id: str):
            return None, "not_selected"

    app = _router_app(
        environment,
        cancellation,
        legacy_writer,
        GroupProbe() if with_group_adapter else None,
    )
    before = _cancellation_snapshot(environment, task_id)
    controls = _send(app, "GET", f"/api/chat/tasks/{task_id}/controls")
    assert controls.status_code == 200
    assert controls.json()["cancel"] == {
        "allowed": False,
        "reason": "unsafe_task_graph",
    }
    response = _send(app, "POST", f"/api/chat/batch-optimize/{task_id}/cancel")
    assert response.status_code == 503
    assert legacy_writer.calls == []
    assert _cancellation_snapshot(environment, task_id) == before
    environment.engine.dispose()


@pytest.mark.parametrize("graph_version", (None, "image-single-v1"))
def test_optional_matching_graph_version_alias_remains_valid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    graph_version: str | None,
) -> None:
    environment, task_id = _admitted_image_task(
        tmp_path,
        monkeypatch,
        f"image-cancel-matching-graph-version-{graph_version or 'absent'}",
    )
    if graph_version is not None:
        with Session(environment.engine) as session:
            task = session.execute(
                select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
            ).mappings().one()
            request = json.loads(task["request_data"])
            request["graph_version"] = graph_version
            session.execute(
                update(AITaskRow.__table__)
                .where(AITaskRow.__table__.c.id == task_id)
                .values(request_data=json.dumps(request))
            )
            session.commit()

    with Session(environment.engine) as session:
        owner_id = session.execute(
            select(AITaskRow.user_id).where(AITaskRow.id == task_id)
        ).scalar_one()
    assert _service(environment).inspect_controls(
        TrustedActor(user_id=owner_id), task_id
    ) == ("queued", "available")
    environment.engine.dispose()


def _cancellation_snapshot(environment, task_id: str) -> tuple[object, ...]:
    with Session(environment.engine) as session:
        task = session.execute(
            select(AITaskRow.__table__).where(AITaskRow.__table__.c.id == task_id)
        ).mappings().one()
        unit = session.execute(
            select(BillingUnitRow.__table__).where(
                BillingUnitRow.__table__.c.task_id == task_id
            )
        ).mappings().one()
        wallet = session.execute(
            select(UserCreditRow.credits).where(
                UserCreditRow.user_id == task["user_id"]
            )
        ).scalar_one()
        ledgers = session.execute(
            select(CreditLogRow.__table__)
            .where(CreditLogRow.__table__.c.task_id == task_id)
            .order_by(CreditLogRow.__table__.c.id)
        ).mappings().all()
        return (
            task["status"],
            task["billing_status"],
            task["result"],
            task["user_cancelled_at"],
            task["cancellation_reason"],
            unit["billing_status"],
            unit["result_status"],
            unit["debited_amount"],
            unit["refunded_amount"],
            unit["user_cancelled_at"],
            unit["cancellation_reason"],
            wallet,
            tuple(tuple(row.items()) for row in ledgers),
        )
