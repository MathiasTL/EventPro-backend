from uuid import uuid4

import httpx
import pytest

from app.application.use_cases.event.collect_event_balance import CollectEventBalanceUseCase
from app.application.use_cases.event.get_event_schedule import GetEventScheduleUseCase
from app.application.use_cases.event.register_event_extension import RegisterEventExtensionUseCase
from app.application.use_cases.event.settle_event import SettleEventUseCase
from app.application.use_cases.event.start_event import StartEventUseCase
from app.core.config import get_settings
from app.core.security import create_access_token
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.role import Role
from app.infrastructure.adapters.primary.web.deps import get_auth_context
from app.infrastructure.adapters.secondary.external_services.fake_schedule_adapters import (
    FakeCrewScheduleReadAdapter,
    FakeQuoteScheduleReadAdapter,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_pre_show_payment_verification import (  # noqa: E501
    SqlAlchemyPreShowPaymentVerification,
)
from app.infrastructure.adapters.secondary.storage.local_evidence_storage import (
    LocalEvidenceStorage,
)
from app.infrastructure.di import containers
from app.main import create_app
from tests.auth_support import install, set_role
from tests.balance_support import FakeBalanceRepository, RepositoryPayments
from tests.event_support import make_event
from tests.extension_support import PNG_BYTES
from tests.start_event_support import FixedClock

USER_ID = uuid4()
FORM = {"amount": "980.50", "payment_method": "YAPE"}


def auth(role=Role.ENCARGADO, expires=60):
    set_role(role)
    token = create_access_token(
        subject=str(USER_ID),
        role=role.value,
        secret_key=get_settings().secret_key,
        expires_minutes=expires,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def setup(tmp_path):
    event = make_event(status=EventStatus.SCHEDULED)
    repo = FakeBalanceRepository((event,))
    storage = LocalEvidenceStorage(tmp_path, allowed_mime={"image/jpeg", "image/png", "image/webp"})
    crews = FakeCrewScheduleReadAdapter(assigned_events_by_user={USER_ID: frozenset({event.id})})
    app = create_app()
    install(app)
    app.dependency_overrides[containers.get_collect_event_balance_use_case] = lambda: (
        CollectEventBalanceUseCase(repo, RepositoryPayments(repo), storage, crews, FixedClock())
    )
    app.dependency_overrides[containers.get_settle_event_use_case] = lambda: SettleEventUseCase(
        repo, crews, FixedClock()
    )
    yield app, event, repo, storage
    app.dependency_overrides.clear()


def evidence_files(tmp_path):
    return [path for path in tmp_path.rglob("*") if path.is_file()]


async def collect(app, event_id, *, headers=None, data=None, evidence=PNG_BYTES, mime="image/png"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            f"/api/v1/events/{event_id}/check-in-and-collect",
            headers=headers,
            data=FORM if data is None else data,
            files={"evidence_file": ("photo.png", evidence, mime)}
            if evidence is not None
            else None,
        )


@pytest.mark.parametrize("role", list(Role))
async def test_contract_second_submit_and_settlement(setup, role, tmp_path):
    app, event, repo, storage = setup
    response = await collect(app, event.id, headers=auth(role))
    assert response.status_code == 201, response.text
    [payment] = repo.payments
    assert response.json() == {
        "event_id": str(event.id),
        "status": "IN_PROGRESS",
        "show_started_at": "2026-10-15T21:35:00Z",
        "payment": {
            "payment_id": str(payment.id),
            "concept": "BALANCE",
            "amount": 980.5,
            "validation_status": "VERIFIED",
            "audit_status": "UNREVIEWED",
        },
    }
    assert await storage.open(payment.evidence_path) == PNG_BYTES
    repeated = await collect(app, event.id, headers=auth(role))
    assert repeated.status_code == 409
    assert repeated.json()["type"].endswith("/invalid-event-state")
    assert len(repo.payments) == len(evidence_files(tmp_path)) == 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        closed = await client.post(f"/api/v1/events/{event.id}/settle", headers=auth(role))
    assert closed.status_code == 200, closed.text


@pytest.mark.parametrize("headers", [None, {"Authorization": "Bearer bad"}, auth(expires=-1)])
async def test_authentication_required(setup, headers):
    app, event, repo, _ = setup
    assert (await collect(app, event.id, headers=headers)).status_code == 401
    assert repo.loads == []


async def test_disallowed_role_is_forbidden(setup):
    from types import SimpleNamespace

    app, event, repo, _ = setup
    app.dependency_overrides[get_auth_context] = lambda: SimpleNamespace(
        user_id=USER_ID, role="CLIENTE"
    )
    assert (await collect(app, event.id)).status_code == 403
    assert repo.loads == []


async def test_missing_and_out_of_scope_events_are_404(setup):
    app, event, repo, _ = setup
    assert (await collect(app, uuid4(), headers=auth())).status_code == 404
    assert (await collect(app, uuid4(), headers=auth(Role.OPERADOR))).status_code == 404
    assert (await collect(app, "invalid", headers=auth())).status_code == 422
    assert repo.payments == []


@pytest.mark.parametrize("amount", ["980.49", "980.51"])
async def test_amount_mismatch_is_400_without_side_effects(setup, amount, tmp_path):
    app, event, repo, _ = setup
    response = await collect(app, event.id, headers=auth(), data={**FORM, "amount": amount})
    assert response.status_code == 400
    assert response.json()["type"].endswith("/balance-amount-mismatch")
    assert repo.payments == evidence_files(tmp_path) == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount", "0"),
        ("amount", "-980.50"),
        ("amount", "980.505"),
        ("amount", "NaN"),
        ("payment_method", "UNKNOWN"),
        ("payment_method", "UNSPECIFIED"),
        ("transaction_reference", "   "),
        ("transaction_reference", "x" * 61),
        ("notes", "Cobrado"),
    ],
)
async def test_invalid_forms_are_422(setup, field, value, tmp_path):
    app, event, repo, _ = setup
    response = await collect(app, event.id, headers=auth(), data={**FORM, field: value})
    assert response.status_code == 422
    assert response.json()["type"].endswith("/validation-error")
    assert repo.payments == evidence_files(tmp_path) == []


@pytest.mark.parametrize(
    "evidence",
    [None, b"", b"plain text", b"%PDF-1.4\n1234", PNG_BYTES + b"0" * (5 * 1024 * 1024)],
    ids=["missing", "empty", "text", "pdf", "oversize"],
)
async def test_evidence_is_required_image_and_bounded(setup, evidence):
    app, event, repo, _ = setup
    response = await collect(app, event.id, headers=auth(), evidence=evidence)
    assert response.status_code == 422
    if evidence is not None:
        assert response.json()["type"].endswith("/invalid-file")
    assert repo.payments == []


def test_openapi_documents_multipart_and_responses(setup):
    app, _, _, _ = setup
    operation = app.openapi()["paths"]["/api/v1/events/{event_id}/check-in-and-collect"]["post"]
    assert "multipart/form-data" in operation["requestBody"]["content"]
    assert {"201", "400", "401", "403", "404", "409", "422"} <= set(operation["responses"])


def test_dependencies_read_payments_through_the_request_session():
    session = object()
    payments = containers.get_pre_show_payment_verification_port(session)
    use_case = containers.get_collect_event_balance_use_case(
        session, payments, None, None, FixedClock()
    )
    assert isinstance(payments, SqlAlchemyPreShowPaymentVerification)
    assert payments._session is use_case._events._session is session


async def test_unassigned_operator_gets_empty_agenda_but_cannot_operate(setup, tmp_path):
    app, event, repo, storage = setup
    crews = FakeCrewScheduleReadAdapter()
    clock = FixedClock()
    payments = RepositoryPayments(repo)
    app.dependency_overrides.update(
        {
            containers.get_event_schedule_use_case: lambda: GetEventScheduleUseCase(
                repo, FakeQuoteScheduleReadAdapter(), crews
            ),
            containers.get_start_event_use_case: lambda: StartEventUseCase(
                repo, payments, crews, clock
            ),
            containers.get_collect_event_balance_use_case: lambda: CollectEventBalanceUseCase(
                repo, payments, storage, crews, clock
            ),
            containers.get_register_event_extension_use_case: lambda: RegisterEventExtensionUseCase(
                repo, storage, crews, clock
            ),
            containers.get_settle_event_use_case: lambda: SettleEventUseCase(repo, crews, clock),
        }
    )
    headers = auth(Role.OPERADOR)
    base = f"/api/v1/events/{event.id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        agenda = await client.get("/api/v1/events/schedule", headers=headers)
        assert (agenda.status_code, agenda.json()) == (200, [])
        assert (await client.post(f"{base}/start", headers=headers)).status_code == 403
        assert (await client.post(f"{base}/settle", headers=headers)).status_code == 404
        extension = await client.post(
            f"{base}/extensions",
            headers=headers,
            data={"extra_minutes": "30", "agreed_rate": "100", "payment_method": "YAPE"},
            files={"evidence_file": ("photo.png", PNG_BYTES, "image/png")},
        )
        assert extension.status_code == 404
    assert (await collect(app, event.id, headers=headers)).status_code == 404
    assert repo.loads == repo.payments == evidence_files(tmp_path) == []
