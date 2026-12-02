"""US-12: verificar, rechazar o marcar revisión manual del adelanto.

Una cotización tiene a lo sumo un adelanto ``VERIFIED``: si ya hay otro, verificar falla con
``AdvanceAlreadyVerifiedError`` (409) y el encargado marca este como ``DUPLICATE`` (pasa a
``REFUND_PENDING`` para devolverlo) o lo rechaza con motivo.

Al rechazar (§4.3.6) se encola al cliente, en la misma transacción, el motivo y el link de pago si
sigue vigente; sin conversación vinculada solo queda en el log. Luego la sesión del bot vuelve a
un paso donde puede pagar o enviar otro comprobante (de mejor esfuerzo: la sesión vive en Redis).
"""

from datetime import UTC, datetime
from uuid import UUID

from app.application.dtos.payment_dto import VerifyPaymentDTO, VerifyPaymentInput
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.contract_port import IContractIssuer
from app.application.ports.output.payment_link_repository_port import IPaymentLinkRepositoryPort
from app.application.ports.output.payment_notifier_port import IPaymentNotifierPort
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.ports.output.quote_client_messages_port import IQuoteClientMessagesPort
from app.application.ports.output.quote_event_port import IQuoteEventProvisioner
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.payment.review_reasons import review_reason_for
from app.application.use_cases.payment.single_verified_advance import (
    ensure_no_other_verified_advance,
)
from app.core.logging import get_logger
from app.domain.entities.payment import PaymentConcept, PaymentValidationStatus
from app.domain.exceptions.payment_exceptions import InvalidPaymentStateError
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError, ValidationError


class VerifyPaymentUseCase:
    def __init__(
        self,
        payments: IPaymentRepositoryPort,
        contracts: IContractIssuer | None = None,
        events: IQuoteEventProvisioner | None = None,
        *,
        client_messages: IQuoteClientMessagesPort | None = None,
        payment_links: IPaymentLinkRepositoryPort | None = None,
        notifier: IPaymentNotifierPort | None = None,
        clock: IClockPort | None = None,
    ) -> None:
        self._payments = payments
        self._contracts = contracts
        self._events = events
        # Aviso del rechazo al cliente (§4.3.6), en la transacción del rechazo.
        self._client_messages = client_messages
        self._payment_links = payment_links
        self._notifier = notifier
        self._clock = clock

    async def execute(self, dto: VerifyPaymentInput) -> VerifyPaymentDTO:
        payment = await self._payments.get_by_id(dto.payment_id)
        if payment is None:
            raise ResourceNotFoundError("Pago no encontrado")
        action = dto.action.upper()
        if action == "VERIFIED":
            event_id = dto.event_id
            if self._contracts is not None:
                events = self._events
                if (
                    event_id is None
                    and events is not None
                    and payment.concept is PaymentConcept.ADVANCE
                ):
                    if (
                        payment.validation_status
                        is not PaymentValidationStatus.PENDING_VERIFICATION
                    ):
                        raise InvalidPaymentStateError(
                            "El adelanto no está pendiente de verificación."
                        )
                    created = await events.ensure_event(payment.quote_id)
                    event_id = created.event_id
                    if event_id is None:
                        # RN-04: sin cupo el adelanto queda para aprobación manual; el motivo
                        # decide si al aprobar hay que revalidar el cupo (C6).
                        payment.require_manual_approval(review_reason_for(created.availability))
                        await self._payments.save(payment)
                        return VerifyPaymentDTO(
                            payment_id=payment.id,
                            validation_status=payment.validation_status,
                            rejection_reason=None,
                            event_id=None,
                        )
                if event_id is None:
                    raise ValidationError("event_id es obligatorio para emitir el contrato")
                # Tras ensure_event: con el candado de la cotización se ve el adelanto ganador.
                await ensure_no_other_verified_advance(self._payments, payment)
                await self._contracts.prepare_payment_event(event_id, payment.quote_id)
            else:
                await ensure_no_other_verified_advance(self._payments, payment)
            payment.verify(
                verified_by_user_id=dto.verified_by_user_id,
                event_id=event_id,
                verified_at=datetime.now(UTC),
            )
        elif action == "REJECTED":
            if not dto.rejection_reason or not dto.rejection_reason.strip():
                raise ValidationError("rejection_reason es obligatorio al rechazar")
            payment.reject(reason=dto.rejection_reason, rejected_at=datetime.now(UTC))
            await self._payments.save(payment)
            await self._tell_rejection(payment.quote_id, payment.id, dto.rejection_reason)
            return VerifyPaymentDTO(
                payment_id=payment.id,
                validation_status=payment.validation_status,
                rejection_reason=payment.rejection_reason,
                event_id=payment.event_id,
            )
        elif action == "DUPLICATE":
            verified = await self._payments.find_verified_advance(payment.quote_id)
            if verified is None or verified.id == payment.id:
                raise InvalidPaymentStateError(
                    "La cotización no tiene otro adelanto verificado: no es un duplicado."
                )
            payment.mark_duplicate(decided_by_user_id=dto.verified_by_user_id)
        else:
            raise ValidationError("action debe ser VERIFIED, REJECTED o DUPLICATE")
        await self._payments.save(payment)
        if action == "VERIFIED" and self._contracts is not None and payment.event_id is not None:
            await self._contracts.issue_for_event(payment.event_id, dto.verified_by_user_id)
        return VerifyPaymentDTO(
            payment_id=payment.id,
            validation_status=payment.validation_status,
            rejection_reason=payment.rejection_reason,
            event_id=payment.event_id,
        )

    async def _tell_rejection(self, quote_id: UUID, payment_id: UUID, reason: str) -> None:
        """§4.3.6: motivo y, si sigue vigente, el link; luego la sesión vuelve a esperar el pago."""

        log = get_logger("payments").bind(quote_id=str(quote_id), payment_id=str(payment_id))
        if self._client_messages is None:
            return
        link = await self._payment_links.get_by_quote_id(quote_id) if self._payment_links else None
        now = self._clock.utcnow() if self._clock else datetime.now(UTC)
        active = link if link is not None and link.is_active_at(now) else None
        text = texts.receipt_rejected(
            reason,
            checkout_url=active.checkout_url if active else None,
            expires_at=active.expires_at if active else None,
        )
        # Misma sesión que el rechazo: el mensaje se guarda o se descarta con él.
        conversation_id = await self._client_messages.send(quote_id, text)
        if conversation_id is None:
            log.info("payment_rejection_not_notified", reason="no_conversation")
            return
        log.info("payment_rejection_notified", conversation_id=conversation_id)
        if self._notifier is not None:
            await self._notifier.notify_receipt_rejected(
                quote_id, link_active=active is not None, note=text
            )
