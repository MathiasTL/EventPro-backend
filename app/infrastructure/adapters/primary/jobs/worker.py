"""WorkerSettings de arq: adaptador primario de tareas programadas (ADR-08).

Proceso aparte (servicio ``worker`` de Docker Compose). No contiene lógica de negocio: cada
tarea invoca un caso de uso. Despacha la cola ``outbox_messages``, procesa los eventos que
entrega el webhook del gateway y los pagos que notifica Mercado Pago, y consulta cada intervalo
los pagos de los links vigentes por si se perdió una notificación.
"""

import asyncio
import dataclasses
from datetime import UTC, datetime
from typing import Any

from arq import Retry, cron, func
from arq.connections import RedisSettings

from app.application.dtos.gateway_event_dto import GatewayEventOutcome
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.domain.exceptions.messaging_exceptions import MessagingUnavailableError
from app.infrastructure.adapters.secondary.persistence.database import get_sessionmaker
from app.infrastructure.adapters.secondary.queue.arq_gateway_event_queue import (
    PROCESS_GATEWAY_EVENT_JOB,
)
from app.infrastructure.adapters.secondary.queue.arq_payment_notification_queue import (
    PROCESS_MERCADO_PAGO_PAYMENT_JOB,
)
from app.infrastructure.di.containers import (
    get_dispatch_due_messages_use_case,
    get_expire_due_quotes_use_case,
    get_payment_notifier,
    get_poll_lock,
    get_poll_mercado_pago_payments_use_case,
    get_process_gateway_event_use_case,
    get_process_mercado_pago_payment_use_case,
    shutdown_infrastructure,
)

# Un ciclo cada 5 segundos. ``unique=True`` evita que dos workers ejecuten el mismo ciclo; el
# cerrojo del contexto evita que un ciclo lento se solape con el siguiente en el mismo worker.
DISPATCH_SECONDS = set(range(0, 60, 5))
# Menor que OUTBOX_LEASE_SECONDS (60 por defecto): si un ciclo se cancela, sus reservas vencen
# después y no antes de que termine, de modo que el lote no se reenvía a mitad de ciclo.
CYCLE_TIMEOUT_SECONDS = 55
# Eventos del gateway: cinco intentos con espera 5, 10, 20 y 40 s (unos 75 s en total) bastan para
# que un aviso que llegó antes de confirmarse SENT encuentre su mensaje; después se da por perdido.
GATEWAY_EVENT_MAX_TRIES = 5
# Un turno del bot con Mercado Pago: hasta 20 s de modelo (TURN_BUDGET_SECONDS), más la herramienta
# que quede en curso (por ejemplo "ya pagué": buscar, consultar y vencer links, 6 s cada llamada
# a Mercado Pago) y la base de datos con el contrato. 60 s lo cubren con margen; el cerrojo del
# turno del bot dura lo mismo (LOCK_TTL_SECONDS).
GATEWAY_EVENT_TIMEOUT_SECONDS = 60
GATEWAY_EVENT_RETRY_BASE_SECONDS = 5
# Pagos de Mercado Pago: si la API no responde, cuatro reintentos con espera 10, 20, 40 y 80 s.
# Después el trabajo termina; la consulta periódica (fase 6) es el respaldo.
MERCADO_PAGO_PAYMENT_MAX_TRIES = 5
MERCADO_PAGO_PAYMENT_TIMEOUT_SECONDS = 60
MERCADO_PAGO_PAYMENT_RETRY_BASE_SECONDS = 10
# Consulta periódica: un ciclo lento no debe solaparse con el siguiente ni en este worker (cerrojo
# del contexto) ni en otro (cerrojo de Redis). El tope deja terminar un lote con Mercado Pago lento.
# El ciclo se detiene solo antes (DEFAULT_TIME_BUDGET, 240 s) y el siguiente sigue donde quedó.
POLL_TIMEOUT_SECONDS = 300
POLL_LOCK_KEY = "eventpro:mercadopago:poll"


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    ctx["dispatch_lock"] = asyncio.Lock()
    ctx["dispatch_due_messages"] = get_dispatch_due_messages_use_case()
    ctx["process_gateway_event"] = get_process_gateway_event_use_case()
    ctx["process_mercado_pago_payment"] = get_process_mercado_pago_payment_use_case()
    ctx["payment_notifier"] = get_payment_notifier()
    ctx["poll_lock"] = asyncio.Lock()
    ctx["poll_shared_lock"] = get_poll_lock()
    ctx["poll_mercado_pago_payments"] = get_poll_mercado_pago_payments_use_case()
    if not settings.chatwoot_enabled:
        get_logger("worker").warning(
            "worker_using_fake_messaging",
            detail="Los mensajes se marcan SENT sin llegar a WhatsApp: falta CHATWOOT_BASE_URL.",
        )


async def shutdown(ctx: dict[str, Any]) -> None:
    await shutdown_infrastructure()


async def dispatch_outbox(ctx: dict[str, Any]) -> dict[str, int] | None:
    """Un ciclo de ``DispatchDueMessages``.

    Un error de base de datos aborta el ciclo y el siguiente lo reintenta.
    """

    lock: asyncio.Lock = ctx["dispatch_lock"]
    if lock.locked():
        get_logger("worker").warning("outbox_cycle_skipped_overlap")
        return None
    async with lock:
        summary = await ctx["dispatch_due_messages"].execute()
    if summary.claimed:
        get_logger("worker").info("outbox_cycle_done", **dataclasses.asdict(summary))
    return dataclasses.asdict(summary)


def _retry_delay_seconds(job_try: int) -> int:
    # Duplica la espera en cada intento: 5, 10, 20, 40 segundos.
    return GATEWAY_EVENT_RETRY_BASE_SECONDS << (job_try - 1)


async def process_gateway_event(
    ctx: dict[str, Any], raw_body: bytes, received_at_epoch: int
) -> str:
    """Procesa un evento firmado del gateway; reintenta de forma acotada.

    Se reintenta cuando el mensaje del aviso aún no existe (el despachador no confirmó SENT) o
    cuando el gateway no responde. En el último intento el trabajo termina sin error: arq no
    guarda resultados de este trabajo y reintentar más no ayudaría a un mensaje ajeno.
    """

    job_try = int(ctx.get("job_try", 1))
    last_attempt = job_try >= GATEWAY_EVENT_MAX_TRIES
    try:
        outcome: GatewayEventOutcome = await ctx["process_gateway_event"].execute(
            raw_body=raw_body,
            received_at=datetime.fromtimestamp(received_at_epoch, UTC),
            last_attempt=last_attempt,
        )
    except MessagingUnavailableError:
        if last_attempt:
            get_logger("worker").error("delivery_notice_lookup_failed", job_try=job_try)
            return "GATEWAY_UNAVAILABLE"
        raise Retry(defer=_retry_delay_seconds(job_try)) from None
    if outcome is GatewayEventOutcome.UNKNOWN_MESSAGE and not last_attempt:
        raise Retry(defer=_retry_delay_seconds(job_try))
    return outcome.value


async def process_mercado_pago_payment(ctx: dict[str, Any], mp_payment_id: str) -> str:
    """Procesa un pago notificado por Mercado Pago (spec 10, 4.1).

    Solo se reintenta cuando Mercado Pago no respondió; cualquier otro resultado es definitivo
    porque ``ProcessMercadoPagoPayment`` es idempotente y ya registró lo que correspondía.
    """

    job_try = int(ctx.get("job_try", 1))
    outcome = await ctx["process_mercado_pago_payment"].execute(mp_payment_id)
    # Solo avisa si este procesamiento registró el pago (no en ALREADY_PROCESSED): sin duplicados.
    await ctx["payment_notifier"].notify_outcome(outcome)
    if outcome.retryable:
        if job_try >= MERCADO_PAGO_PAYMENT_MAX_TRIES:
            get_logger("worker").error(
                "mercado_pago_payment_retries_exhausted",
                mp_payment_id=mp_payment_id,
                job_try=job_try,
            )
        else:
            raise Retry(defer=MERCADO_PAGO_PAYMENT_RETRY_BASE_SECONDS << (job_try - 1))
    return str(outcome.status.value)


async def poll_mercado_pago_payments(ctx: dict[str, Any]) -> dict[str, int | bool] | None:
    """Un ciclo de ``PollMercadoPagoPayments``; sin credenciales no consulta nada."""

    lock: asyncio.Lock = ctx["poll_lock"]
    if lock.locked():
        get_logger("worker").warning("mercado_pago_poll_skipped_overlap")
        return None
    async with lock:
        shared = ctx.get("poll_shared_lock")
        if shared is not None and not await shared.acquire(
            POLL_LOCK_KEY, ttl_seconds=POLL_TIMEOUT_SECONDS, wait_seconds=0
        ):
            get_logger("worker").info("mercado_pago_poll_skipped_other_worker")
            return None
        try:
            summary = await ctx["poll_mercado_pago_payments"].execute()
        finally:
            if shared is not None:
                await shared.release(POLL_LOCK_KEY)
    return dataclasses.asdict(summary)


def poll_schedule(interval_seconds: int) -> dict[str, set[int] | int]:
    """Segundos de cada minuto (intervalo menor a 60) o minutos de cada hora del cron."""

    if interval_seconds < 60:
        return {"second": set(range(0, 60, interval_seconds))}
    return {"second": 0, "minute": set(range(0, 60, interval_seconds // 60))}


async def expire_due_quotes(ctx: dict[str, Any]) -> int:
    """RN-09: un minuto; la transacción y el commit pertenecen al adaptador primario."""
    async with get_sessionmaker()() as session, session.begin():
        count = await get_expire_due_quotes_use_case(session).execute()
    if count:
        get_logger("worker").info("quotes_expired", count=count)
    return count


def _redis_settings() -> RedisSettings:
    settings = get_settings()
    return RedisSettings(
        host=settings.redis_host,
        port=settings.redis_port,
        database=settings.redis_db,
        password=settings.redis_password or None,
    )


class WorkerSettings:
    functions: list[Any] = [
        func(
            process_gateway_event,
            name=PROCESS_GATEWAY_EVENT_JOB,
            max_tries=GATEWAY_EVENT_MAX_TRIES,
            keep_result=0,
            timeout=GATEWAY_EVENT_TIMEOUT_SECONDS,
        ),
        func(
            process_mercado_pago_payment,
            name=PROCESS_MERCADO_PAGO_PAYMENT_JOB,
            max_tries=MERCADO_PAGO_PAYMENT_MAX_TRIES,
            # Sin resultado guardado: una notificación posterior del mismo pago puede encolarse.
            keep_result=0,
            timeout=MERCADO_PAGO_PAYMENT_TIMEOUT_SECONDS,
        ),
    ]
    cron_jobs = [
        cron(expire_due_quotes, name="expire_due_quotes", second=0, unique=True, max_tries=1),
        cron(
            dispatch_outbox,
            name="dispatch_outbox",
            second=DISPATCH_SECONDS,
            run_at_startup=True,
            unique=True,
            timeout=CYCLE_TIMEOUT_SECONDS,
            max_tries=1,
        ),
        cron(
            poll_mercado_pago_payments,
            name="poll_mercado_pago_payments",
            unique=True,
            timeout=POLL_TIMEOUT_SECONDS,
            max_tries=1,
            **poll_schedule(get_settings().mercadopago_poll_interval_seconds),  # type: ignore[arg-type]
        ),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = _redis_settings()
