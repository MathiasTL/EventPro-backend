"""Contrato HTTP de asignación de elencos y listado de operadores."""

from collections.abc import Iterator
from datetime import time
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.application.dtos.catalog_dto import OperatorDTO
from app.application.use_cases.crew.manage_crews import ManageCrewsUseCase
from app.core.config import get_settings
from app.core.security import create_access_token
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.role import Role
from app.infrastructure.adapters.primary.web.v1 import crew_router
from app.infrastructure.di import containers
from app.main import create_app
from tests.auth_support import install, set_role
from tests.crew_assignment_support import (
    FakeCrewPlanning,
    RecordingAuditPort,
    assign_use_case,
    remove_use_case,
)
from tests.event_support import make_event

STAFF = (Role.ENCARGADO, Role.SUPERADMIN)


def auth(role: Role = Role.ENCARGADO) -> dict[str, str]:
    set_role(role)
    token = create_access_token(
        subject=str(uuid4()), role=role.value, secret_key=get_settings().secret_key
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def setup() -> Iterator[tuple]:
    event = make_event(status=EventStatus.SCHEDULED)  # 21:30 a 22:30
    repo, audit = FakeCrewPlanning(event), RecordingAuditPort()
    crew = repo.add_crew()
    crews = AsyncMock()
    app = create_app()
    install(app)
    app.dependency_overrides[containers.get_assign_crew_use_case] = lambda: assign_use_case(
        repo, audit
    )
    app.dependency_overrides[containers.get_remove_crew_assignment_use_case] = lambda: (
        remove_use_case(repo)
    )
    app.dependency_overrides[containers.get_manage_crews_use_case] = lambda: ManageCrewsUseCase(
        crews, AsyncMock()
    )
    yield app, event, repo, crew, crews
    app.dependency_overrides.clear()


async def call(app: FastAPI, method: str, path: str, **kwargs: object) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, f"/api/v1{path}", **kwargs)


def problem(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["type"].rsplit("/", 1)[-1]


@pytest.mark.parametrize("role", STAFF)
async def test_assign_and_remove(setup, role):
    app, event, repo, crew, _ = setup
    path = f"/events/{event.id}/crew-assignments"
    created = await call(app, "POST", path, headers=auth(role), json={"crew_id": str(crew.id)})
    assert created.status_code == 201, created.text
    [row] = repo.assignments.values()
    assert created.json() == {
        "assignment_id": str(row.id),
        "event_id": str(event.id),
        "crew_id": str(crew.id),
        "transit_interval_minutes": 70,
        "transit_interval_overridden": False,
    }
    removed = await call(app, "DELETE", f"{path}/{row.id}", headers=auth(role))
    assert removed.status_code == 204
    assert removed.content == b""
    again = await call(app, "DELETE", f"{path}/{row.id}", headers=auth(role))
    assert problem(again) == (404, "not-found")


@pytest.mark.parametrize("role", [Role.OPERADOR, None])
async def test_only_staff_can_manage_assignments(setup, role):
    app, event, repo, crew, crews = setup
    headers = auth(role) if role else None
    expected = 403 if role else 401
    path = f"/events/{event.id}/crew-assignments"
    for method, url, body in (
        ("POST", path, {"crew_id": str(crew.id)}),
        ("DELETE", f"{path}/{uuid4()}", None),
        ("GET", "/crews/operators", None),
    ):
        response = await call(app, method, url, headers=headers, json=body)
        assert response.status_code == expected
    assert repo.calls == []
    crews.list_operators.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        {"transit_interval_override_minutes": 45},
        {"reason": "Sin override"},
        {"transit_interval_override_minutes": 45, "reason": "   "},
        {"transit_interval_override_minutes": -1, "reason": "Negativo"},
        {"transit_interval_override_minutes": 1441, "reason": "Excesivo"},
        {"unexpected": 1},
    ],
)
async def test_invalid_bodies_are_422(setup, extra):
    app, event, repo, crew, _ = setup
    response = await call(
        app,
        "POST",
        f"/events/{event.id}/crew-assignments",
        headers=auth(),
        json={"crew_id": str(crew.id), **extra},
    )
    assert problem(response) == (422, "validation-error")
    assert repo.calls == []


async def test_domain_errors_map_to_problems(setup):
    app, event, repo, crew, _ = setup

    async def post(event_id, crew_id, **extra):
        return await call(
            app,
            "POST",
            f"/events/{event_id}/crew-assignments",
            headers=auth(),
            json={"crew_id": str(crew_id), **extra},
        )

    assert problem(await post(uuid4(), crew.id)) == (404, "not-found")
    assert problem(await post(event.id, uuid4())) == (404, "not-found")
    inactive = repo.add_crew(is_active=False)
    assert problem(await post(event.id, inactive.id)) == (422, "validation-error")

    repo.add_show(crew.id, start_time=time(19, 30), end_time=time(20, 30))
    tight = await post(event.id, crew.id)
    assert problem(tight) == (409, "transit-interval-insufficient")
    assert tight.json()["minimum_interval_minutes"] == 70
    assert tight.json()["available_interval_minutes"] == 60
    override = {"transit_interval_override_minutes": 60, "reason": "Cerca"}
    assert (await post(event.id, crew.id, **override)).status_code == 201
    assert problem(await post(event.id, crew.id)) == (409, "duplicate-resource")

    busy = repo.add_crew()
    repo.add_show(busy.id)
    assert problem(await post(event.id, busy.id)) == (409, "crew-schedule-overlap")

    started = make_event(status=EventStatus.IN_PROGRESS)
    repo.events[started.id] = started
    assert problem(await post(started.id, crew.id)) == (409, "invalid-event-state")
    removal = await call(
        app, "DELETE", f"/events/{started.id}/crew-assignments/{uuid4()}", headers=auth()
    )
    assert problem(removal) == (404, "not-found")
    row = await repo.add(started.id, busy.id, transit_interval_minutes=70, overridden=False)
    removal = await call(
        app, "DELETE", f"/events/{started.id}/crew-assignments/{row.id}", headers=auth()
    )
    assert problem(removal) == (409, "invalid-event-state")


@pytest.mark.parametrize("role", STAFF)
async def test_lists_operators_without_being_captured_by_crew_id(setup, role):
    app, _, _, crew, crews = setup
    linked = OperatorDTO(uuid4(), "Ana Ruiz", "ana@eventpro.pe", crew.id)
    free = OperatorDTO(uuid4(), "Beto Paz", "beto@eventpro.pe", None)
    crews.list_operators.return_value = (linked, free)
    response = await call(app, "GET", "/crews/operators", headers=auth(role))
    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "user_id": str(linked.user_id),
            "full_name": "Ana Ruiz",
            "email": "ana@eventpro.pe",
            "crew_id": str(crew.id),
        },
        {
            "user_id": str(free.user_id),
            "full_name": "Beto Paz",
            "email": "beto@eventpro.pe",
            "crew_id": None,
        },
    ]
    paths = [route.path for route in crew_router.router.routes]
    assert paths.index("/crews/operators") < paths.index("/crews/{crew_id}")


def test_dependencies_share_the_write_session_and_fixed_minimum():
    session = object()
    use_case = containers.get_assign_crew_use_case(session)
    assert use_case._assignments._session is use_case._events._session is session
    assert use_case._audit._port._session is session
    assert use_case._default_interval_minutes == 70
