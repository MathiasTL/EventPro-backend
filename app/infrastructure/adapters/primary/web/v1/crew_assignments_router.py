"""Asignación y retiro de elencos de un evento (RF-09, RF-10, RF-22)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Response

from app.application.dtos.crew_assignment_dto import AssignCrewInput
from app.application.use_cases.crew.assign_crew import (
    AssignCrewUseCase,
    RemoveCrewAssignmentUseCase,
)
from app.domain.exceptions.event_exceptions import (
    CrewScheduleOverlapError,
    InvalidEventStateError,
    TransitIntervalInsufficientError,
)
from app.domain.exceptions.resource_exceptions import (
    DuplicateResourceError,
    ResourceNotFoundError,
    ValidationError,
)
from app.domain.value_objects.role import Role
from app.infrastructure.adapters.primary.web.deps import AuthContext, require_role
from app.infrastructure.adapters.primary.web.problem import ProblemError
from app.infrastructure.adapters.primary.web.schemas.crew_schemas import (
    CrewAssignmentRequest,
    CrewAssignmentResponse,
)
from app.infrastructure.di import containers

router = APIRouter(prefix="/events", tags=["Eventos"])

_STAFF = (Role.ENCARGADO, Role.SUPERADMIN)


@router.post(
    "/{event_id}/crew-assignments",
    response_model=CrewAssignmentResponse,
    status_code=201,
    summary="Asignar un elenco al evento",
    description=(
        "Solo en AWAITING_SIGNATURE, SCHEDULED o AWAITING_BALANCE. El intervalo mínimo entre "
        "shows usa un traslado fijo (CREW_TRANSIT_MINUTES, 40) más el margen de descanso (30); "
        "no se consulta ningún mapa. El override acepta una holgura menor y queda auditado; "
        "nunca permite un solape."
    ),
    responses={
        401: {"description": "Autenticación requerida"},
        403: {"description": "Rol no permitido"},
        404: {"description": "Evento o elenco no encontrado"},
        409: {"description": "Estado, duplicado, solape o traslado insuficiente"},
        422: {"description": "Datos inválidos, elenco inactivo o categoría incompatible"},
    },
)
async def assign_crew(
    event_id: UUID,
    payload: Annotated[CrewAssignmentRequest, Body()],
    context: Annotated[AuthContext, Depends(require_role(*_STAFF))],
    use_case: Annotated[AssignCrewUseCase, Depends(containers.get_assign_crew_use_case)],
) -> CrewAssignmentResponse:
    try:
        result = await use_case.execute(
            AssignCrewInput(
                event_id,
                payload.crew_id,
                context.user_id,
                payload.transit_interval_override_minutes,
                payload.reason,
            )
        )
    except ValidationError as exc:
        raise ProblemError(422, "validation-error", "Error de validación", str(exc)) from exc
    except ResourceNotFoundError as exc:
        raise ProblemError(404, "not-found", "No encontrado", str(exc)) from exc
    except (InvalidEventStateError, DuplicateResourceError, CrewScheduleOverlapError) as exc:
        raise ProblemError(409, exc.code, "Conflicto", str(exc)) from exc
    except TransitIntervalInsufficientError as exc:
        raise ProblemError(
            409,
            exc.code,
            "Conflicto",
            str(exc),
            minimum_interval_minutes=exc.minimum_interval_minutes,
            available_interval_minutes=exc.available_interval_minutes,
        ) from exc
    assert result.transit_interval_minutes is not None
    return CrewAssignmentResponse(
        assignment_id=result.id,
        event_id=result.event_id,
        crew_id=result.crew_id,
        transit_interval_minutes=result.transit_interval_minutes,
        transit_interval_overridden=result.transit_interval_overridden,
    )


@router.delete(
    "/{event_id}/crew-assignments/{assignment_id}",
    status_code=204,
    summary="Quitar un elenco del evento",
    responses={
        401: {"description": "Autenticación requerida"},
        403: {"description": "Rol no permitido"},
        404: {"description": "Evento o asignación no encontrados"},
        409: {"description": "El evento ya empezó o finalizó"},
    },
)
async def remove_crew_assignment(
    event_id: UUID,
    assignment_id: UUID,
    context: Annotated[AuthContext, Depends(require_role(*_STAFF))],
    use_case: Annotated[
        RemoveCrewAssignmentUseCase, Depends(containers.get_remove_crew_assignment_use_case)
    ],
) -> Response:
    try:
        await use_case.execute(event_id, assignment_id)
    except ResourceNotFoundError as exc:
        raise ProblemError(404, "not-found", "No encontrado", str(exc)) from exc
    except InvalidEventStateError as exc:
        raise ProblemError(409, exc.code, "Conflicto", str(exc)) from exc
    return Response(status_code=204)
