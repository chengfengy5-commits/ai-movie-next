from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from itertools import count
from time import monotonic

import httpx
import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.orm import Session

from haoai_backend.app import create_app
from haoai_backend.generation_contracts.ports import GenerationRuntimeConfig
from haoai_backend.generation_contracts.types import StoredMedia
from haoai_backend.generation_credentials.application import build_credential_registry
from haoai_backend.generation_runtime.assembly import GenerationWorkerConfiguration
from haoai_backend.authentication.tables import user_sessions, users
from haoai_backend.generation_core.base_schema import AITaskRow, BillingUnitRow, CreditLogRow
import test_app_chat_media_admission_integration as admission_app_module
import haoai_backend.app as app_module
import test_execution_snapshot_reader as snapshot_reader_module
import generation_core.test_admission_staging as app_admission_staging_module


_PNG = b"\x89PNG\r\n\x1a\n"
_PNG_BASE64 = base64.b64encode(_PNG).decode("ascii")


class _Response:
    headers = {"content-length": "0"}

    def __init__(self, body: bytes, status_code: int = 200) -> None:
        self._body = body
        self.status_code = status_code

    async def iter_bytes(self, *, chunk_size: int):
        assert chunk_size > 0
        yield self._body


class _HttpClient:
    def __init__(
        self, body: bytes, calls: list[dict[str, object]], status_code: int = 200
    ) -> None:
        self._body = body
        self._calls = calls
        self._status_code = status_code

    async def request(self, method, url, *, headers=None, content=None, **kwargs):
        self._calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers or {},
                "content": content,
                "follow_redirects": kwargs.get("follow_redirects"),
            }
        )
        return _Response(self._body, self._status_code)


class _HttpClientContext(AbstractAsyncContextManager):
    def __init__(self, client: _HttpClient) -> None:
        self._client = client

    async def __aenter__(self):
        return self._client

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _Storage:
    def __init__(self, calls: list[StoredMedia]) -> None:
        self._calls = calls

    def store_bytes_or_provider_content(self, reference, object_policy):
        assert reference.kind == "bytes"
        assert reference.content is not None
        assert object_policy == {"max_bytes": 10 * 1024 * 1024}
        stored = StoredMedia(
            locator="https://managed.example.test/image.png",
            content_digest=hashlib.sha256(reference.content).hexdigest(),
            media_type=reference.media_type or "",
            size_bytes=len(reference.content),
        )
        self._calls.append(stored)
        return stored


class _UnusedFetcher:
    async def fetch_public(self, reference, *, max_bytes, timeout_seconds):
        raise AssertionError("base64 results must not fetch public media")


def test_default_app_lifespan_does_not_start_generation_resources() -> None:
    app = create_app()

    async def run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            assert app.state.generation_worker_runtime is None
            assert app.state.generation_worker_service is None

    asyncio.run(run_lifespan())
    assert app.state.generation_worker_service is None


@pytest.mark.parametrize("provider_status", (200, 500))
def test_http_admission_is_processed_by_server_worker_and_readable_by_task_get(
    tmp_path: Path,
    monkeypatch,
    provider_status: int,
) -> None:
    monkeypatch.setattr(app_admission_staging_module, "_G2_JOINT_PROVIDER", "openai")
    monkeypatch.setattr(
        app_admission_staging_module,
        "_joint_local_dummy_crypto",
        snapshot_reader_module._authenticated_joint_crypto,
    )

    provider_calls: list[dict[str, object]] = []
    stored_media: list[StoredMedia] = []
    worker_session_calls = 0
    clock_origin = datetime(2026, 10, 16, 2, 0, 30, tzinfo=timezone.utc)
    clock_state = {"now": clock_origin}
    provider_body = (
        b'{"data":[{"b64_json":"'
        + _PNG_BASE64.encode("ascii")
        + b'"}]}'
        if provider_status == 200
        else b"{}"
    )
    runtime_id = 0
    original_create_app = admission_app_module.create_app

    def create_app_with_worker(**kwargs):
        nonlocal runtime_id
        admission_configuration = kwargs["chat_media_admission_configuration"]
        original_session_factory = kwargs["session_factory"]

        def worker_session_factory():
            nonlocal worker_session_calls
            worker_session_calls += 1
            return original_session_factory()

        def new_runtime_id() -> str:
            nonlocal runtime_id
            runtime_id += 1
            return f"server-worker-id-{runtime_id}"

        registry = build_credential_registry(
            admission_configuration.registry_capabilities
        )
        runtime = GenerationRuntimeConfig(
            session_factory=worker_session_factory,
            db_clock=lambda: clock_state["now"],
            id_factory=new_runtime_id,
            http_client_factory=lambda: _HttpClientContext(
                _HttpClient(provider_body, provider_calls, provider_status)
            ),
            credential_resolver=registry.resolve_original_credential,
            provider_factories=(),
            media_store_factory=lambda: _Storage(stored_media),
            local_muse_staging_dir=None,
            public_media_fetcher_factory=lambda: _UnusedFetcher(),
            bound_provider_content_fetcher_factory=lambda: object(),
            local_muse_capability_factory=lambda: object(),
            r2_storage_factory=lambda: object(),
            shutdown_timeout_seconds=2.0,
        )
        kwargs["generation_worker_configuration"] = GenerationWorkerConfiguration(
            runtime,
            admission_configuration.registry_capabilities,
        )
        return original_create_app(**kwargs)

    monkeypatch.setattr(admission_app_module, "create_app", create_app_with_worker)
    system = admission_app_module._build_system(tmp_path)

    assert worker_session_calls == 0
    assert provider_calls == []
    assert stored_media == []
    app_runtime = system.app.state.generation_worker_runtime
    assert app_runtime is not None

    async def exercise_http_and_lifespan() -> dict[str, object]:
        headers = {
            "Authorization": f"Bearer {system.token_for()}",
            "Idempotency-Key": "server-worker-image-single-01",
        }
        body = {
            "model_id": app_admission_staging_module._G2_JOINT_MODEL_ID,
            "prompt": "A quiet room at sunrise",
            "target": {"kind": "standalone"},
            "size": None,
            "reference_images": [],
        }
        async with system.app.router.lifespan_context(system.app):
            assert system.app.state.generation_worker_service is not None
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=system.app,
                    raise_app_exceptions=False,
                ),
                base_url="http://image-worker.test",
            ) as client:
                admitted = await client.post(
                    "/api/chat/image",
                    headers=headers,
                    json=body,
                )
                assert admitted.status_code == 200, admitted.text
                task_id = admitted.json()["task_id"]
                expected_status = "completed" if provider_status == 200 else "failed"
                deadline = monotonic() + 5.0
                observed: dict[str, object] = {}
                while monotonic() < deadline:
                    response = await client.get(
                        "/api/chat/tasks",
                        params={"task_id": task_id},
                        headers=headers,
                    )
                    assert response.status_code == 200, response.text
                    observed = response.json()
                    if provider_status == 500 and observed.get("status") == "reconciling":
                        clock_state["now"] = clock_origin + timedelta(seconds=7201)
                    if observed.get("status") == expected_status:
                        break
                    await asyncio.sleep(0.025)
                assert observed.get("status") == expected_status, observed
                if provider_status == 200:
                    result = observed.get("result")
                    assert isinstance(result, str)
                    result = json.loads(result)
                    assert result.get("url") == stored_media[0].locator
                    assert result.get("content_digest") == stored_media[0].content_digest
                return observed

    observed = asyncio.run(exercise_http_and_lifespan())

    assert observed["status"] == ("completed" if provider_status == 200 else "failed")
    assert len(provider_calls) == 1
    assert provider_calls[0]["method"] == "POST"
    assert provider_calls[0]["url"].endswith("/images/generations")
    assert provider_calls[0]["follow_redirects"] is False
    assert len(stored_media) == (1 if provider_status == 200 else 0)
    assert worker_session_calls > 0
    shutdown = system.app.state.generation_worker_shutdown
    assert shutdown.reason == "application lifespan shutdown"
    assert shutdown.timed_out is False
    assert shutdown.unreleased_resources == ()
    system.engine.dispose()


def test_create_app_wires_image_cancellation_to_shared_active_owner_session_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_create_app = admission_app_module.create_app
    original_cancellation_type = app_module.SqlAlchemyImageSingleCancellation
    captured: dict[str, object] = {}
    identifier = count()

    def create_app_with_worker(**kwargs):
        session_factory = kwargs["session_factory"]
        admission = kwargs["chat_media_admission_configuration"]
        registry = build_credential_registry(admission.registry_capabilities)
        runtime = GenerationRuntimeConfig(
            session_factory=session_factory,
            db_clock=lambda: datetime(2026, 10, 16, 2, 0, 30, tzinfo=timezone.utc),
            id_factory=lambda: f"app-cancel-id-{next(identifier)}",
            http_client_factory=lambda: _HttpClientContext(
                _HttpClient(b"{}", [], 400)
            ),
            credential_resolver=registry.resolve_original_credential,
            provider_factories=(),
            media_store_factory=lambda: _Storage([]),
            local_muse_staging_dir=None,
            public_media_fetcher_factory=lambda: _UnusedFetcher(),
            bound_provider_content_fetcher_factory=lambda: object(),
            local_muse_capability_factory=lambda: object(),
            r2_storage_factory=lambda: object(),
        )
        kwargs["generation_worker_configuration"] = GenerationWorkerConfiguration(
            runtime,
            admission.registry_capabilities,
        )
        captured["create_kwargs"] = dict(kwargs)
        captured["session_factory"] = session_factory
        return original_create_app(**kwargs)

    def capture_cancellation_factory(**kwargs):
        captured["cancellation_session_factory"] = kwargs["session_factory"]
        return original_cancellation_type(**kwargs)

    monkeypatch.setattr(admission_app_module, "create_app", create_app_with_worker)
    monkeypatch.setattr(app_module, "SqlAlchemyImageSingleCancellation", capture_cancellation_factory)
    system = admission_app_module._build_system(tmp_path)
    try:
        assert captured["cancellation_session_factory"] is captured["session_factory"]
        admission = admission_app_module._post(
            system,
            "/api/chat/image",
            body=admission_app_module._body("image.single"),
            key="image-single-create-app-cancel",
        )
        assert admission.status_code == 200, admission.text
        task_id = admission.json()["task_id"]
        owner_token = system.token_for()
        controls_path = f"/api/chat/tasks/{task_id}/controls"
        cancel_path = f"/api/chat/batch-optimize/{task_id}/cancel"

        # Default task authentication requires an active member even for controls.
        with system.engine.begin() as connection:
            connection.execute(
                update(users)
                .where(users.c.id == admission_app_module._G2_JOINT_ACTOR_ID)
                .values(membership_type="free")
            )
        inactive_controls = admission_app_module._get(
            system, controls_path, token=owner_token
        )
        inactive_cancel = admission_app_module._post(
            system, cancel_path, key=None, token=owner_token
        )
        assert inactive_controls.status_code == 403
        assert inactive_cancel.status_code == 403
        with system.engine.begin() as connection:
            connection.execute(
                update(users)
                .where(users.c.id == admission_app_module._G2_JOINT_ACTOR_ID)
                .values(membership_type="premium")
            )

        other_user_id = "isc1233-app-cancel-other-owner"
        other_jti = "isc1233-app-cancel-other-session"
        with system.engine.begin() as connection:
            connection.execute(
                insert(users).values(
                    id=other_user_id,
                    username="isc1233_cancel_other",
                    email="isc1233-cancel-other@example.test",
                    hashed_password="synthetic-only",
                    is_superuser=False,
                    membership_type="premium",
                    membership_expires_at=None,
                    avatar_url=None,
                    bio=None,
                    created_at=datetime(2026, 10, 16, 2, 0, 30),
                    password_updated_at=None,
                )
            )
            connection.execute(
                insert(user_sessions).values(
                    id="isc1233-app-cancel-other-session-row",
                    user_id=other_user_id,
                    jti=other_jti,
                    user_agent="synthetic test",
                    ip_address="127.0.0.1",
                    device_name="synthetic test",
                    is_active=True,
                    created_at=datetime(2026, 10, 16, 2, 0, 30),
                    last_seen_at=datetime(2026, 10, 16, 2, 0, 30),
                    revoked_at=None,
                )
            )
        other_token = admission_app_module.JoseTokenCodec(
            admission_app_module.SECRET
        ).encode(
            {
                "sub": other_user_id,
                "jti": other_jti,
                "exp": datetime.now(timezone.utc) + timedelta(hours=1),
            }
        )
        assert admission_app_module._get(
            system, controls_path, token=other_token
        ).status_code == 404
        assert admission_app_module._post(
            system, cancel_path, key=None, token=other_token
        ).status_code == 404

        mismatch_kwargs = dict(captured["create_kwargs"])
        mismatched_runtime = mismatch_kwargs["generation_worker_configuration"].runtime
        mismatch_kwargs["generation_worker_configuration"] = GenerationWorkerConfiguration(
            replace(
                mismatched_runtime,
                session_factory=lambda: Session(system.engine),
            ),
            system.capabilities,
        )
        mismatched_app = original_create_app(**mismatch_kwargs)
        mismatch_get = _send_app_request(mismatched_app, "GET", controls_path, owner_token)
        mismatch_post = _send_app_request(mismatched_app, "POST", cancel_path, owner_token)
        assert mismatch_get.status_code == 200
        assert mismatch_get.json()["cancel"] == {
            "allowed": False,
            "reason": "runtime_unavailable",
        }
        assert mismatch_post.status_code == 503

        locking_selects: list[object] = []

        def observe_locks(state) -> None:
            if getattr(state.statement, "_for_update_arg", None) is not None:
                locking_selects.append(state.statement)

        event.listen(Session, "do_orm_execute", observe_locks)
        try:
            owner_controls = admission_app_module._get(
                system, controls_path, token=owner_token
            )
        finally:
            event.remove(Session, "do_orm_execute", observe_locks)
        assert owner_controls.status_code == 200, owner_controls.text
        assert owner_controls.json()["cancel"] == {
            "allowed": True,
            "reason": "available",
        }
        assert locking_selects == []

        ack_state = {"raised": False}

        def lose_cancel_commit_ack(session) -> None:
            if session.info.get("kind") == "business" and not ack_state["raised"]:
                ack_state["raised"] = True
                raise RuntimeError("synthetic image cancellation commit acknowledgement loss")

        event.listen(Session, "after_commit", lose_cancel_commit_ack)
        try:
            cancelled = admission_app_module._post(
                system, cancel_path, key=None, token=owner_token
            )
        finally:
            event.remove(Session, "after_commit", lose_cancel_commit_ack)
        assert ack_state["raised"]
        assert cancelled.status_code == 200, cancelled.text
        repeat = admission_app_module._post(
            system, cancel_path, key=None, token=owner_token
        )
        assert repeat.status_code == 200, repeat.text
        with Session(system.engine) as reader:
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
            assert task["status"] == "cancelled"
            assert unit["billing_status"] == "refunded"
            assert unit["refunded_amount"] == unit["debited_amount"] == 3
            assert len(refunds) == 1
    finally:
        system.engine.dispose()


def _send_app_request(app, method: str, path: str, token: str) -> httpx.Response:
    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://image-worker.test",
        ) as client:
            return await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token}"},
            )

    return asyncio.run(perform())
