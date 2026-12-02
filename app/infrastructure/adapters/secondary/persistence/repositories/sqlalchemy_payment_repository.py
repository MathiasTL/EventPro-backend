"""Repositorio de pagos con SQLAlchemy sobre PostgreSQL."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, exists, func, inspect, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dtos.payment_dto import (
    ATTENTION_STATUSES,
    PaymentFilters,
    QuoteApprovalFacts,
)
from app.domain.entities.payment import (
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.quote import QuoteStatus
from app.domain.exceptions.payment_exceptions import AdvanceAlreadyVerifiedError
from app.infrastructure.adapters.secondary.persistence.mappers.payment_mapper import (
    payment_to_domain,
    payment_to_model,
)
from app.infrastructure.adapters.secondary.persistence.models.contract_model import (
    ContractModel,
)
from app.infrastructure.adapters.secondary.persistence.models.event_model import EventModel
from app.infrastructure.adapters.secondary.persistence.models.payment_model import PaymentModel
from app.infrastructure.adapters.secondary.persistence.models.quote_model import QuoteModel

VERIFIED_ADVANCE_INDEX = "uq_payments_verified_advance"
# Un contrato en estos estados ya se emitió y envió (``issue_for_event`` lo devuelve tal cual).
_ISSUED_CONTRACT_STATUSES = ("ISSUED", "SIGNED")


def _awaiting_contract(event_id: Any) -> ColumnElement[bool]:
    """El evento espera la firma y aún no tiene un contrato emitido."""

    issued = exists().where(
        ContractModel.event_id == EventModel.id,
        ContractModel.status.in_(_ISSUED_CONTRACT_STATUSES),
    )
    return exists().where(
        EventModel.id == event_id,
        EventModel.status == "AWAITING_SIGNATURE",
        ~issued,
    )


class SqlAlchemyPaymentRepository:
    def __init__(self, session: AsyncSession, *, commit_on_save: bool = True) -> None:
        self._session = session
        self._commit_on_save = commit_on_save

    async def save(self, payment: Payment) -> Payment:
        existing = await self._session.get(PaymentModel, payment.id)
        if existing is None:
            self._session.add(payment_to_model(payment))
        else:
            existing.quote_id = payment.quote_id
            existing.event_id = payment.event_id
            existing.concept = payment.concept.value
            existing.payment_method = payment.payment_method.value
            existing.amount = payment.amount.amount
            existing.evidence_path = payment.evidence_path
            existing.transaction_reference = payment.transaction_reference
            existing.validation_status = payment.validation_status.value
            existing.rejection_reason = payment.rejection_reason
            existing.verified_by_user_id = payment.verified_by_user_id
            existing.verified_at = payment.verified_at
            existing.registered_by_user_id = payment.registered_by_user_id
            existing.audit_status = payment.audit_status.value if payment.audit_status else None
            existing.audited_by_user_id = payment.audited_by_user_id
            existing.audited_at = payment.audited_at
            existing.audit_notes = payment.audit_notes
            existing.mp_payment_id = payment.mp_payment_id
            existing.mp_date_approved = payment.mp_date_approved
            existing.manual_review_reason = (
                payment.manual_review_reason.value if payment.manual_review_reason else None
            )
        try:
            if self._commit_on_save:
                await self._session.commit()
            else:
                await self._session.flush()
        except IntegrityError as exc:
            # Dos verificaciones concurrentes sin el candado de la cotización: gana una.
            if VERIFIED_ADVANCE_INDEX in str(exc.orig):
                raise AdvanceAlreadyVerifiedError() from exc
            raise
        return payment

    async def get_by_id(self, payment_id: UUID) -> Payment | None:
        query = select(PaymentModel).where(PaymentModel.id == payment_id)
        if not self._commit_on_save:
            query = query.with_for_update()
        row = await self._session.scalar(query.execution_options(populate_existing=True))
        return payment_to_domain(row) if row is not None else None

    def _apply_filters(self, stmt: Select[Any], filters: PaymentFilters) -> Select[Any]:
        if filters.validation_status is not None:
            stmt = stmt.where(PaymentModel.validation_status == filters.validation_status.value)
        if filters.concept is not None:
            stmt = stmt.where(PaymentModel.concept == filters.concept.value)
        if filters.audit_status is not None:
            stmt = stmt.where(PaymentModel.audit_status == filters.audit_status.value)
        if filters.quote_id is not None:
            stmt = stmt.where(PaymentModel.quote_id == filters.quote_id)
        if filters.event_id is not None:
            stmt = stmt.where(PaymentModel.event_id == filters.event_id)
        if filters.from_date is not None:
            stmt = stmt.where(PaymentModel.created_at >= filters.from_date)
        if filters.to_date is not None:
            stmt = stmt.where(PaymentModel.created_at <= filters.to_date)
        if filters.attention:
            stmt = stmt.where(
                PaymentModel.validation_status.in_([status.value for status in ATTENTION_STATUSES])
            )
        return stmt

    async def list_for_payment(self, filters: PaymentFilters) -> Sequence[Payment]:
        stmt = select(PaymentModel).order_by(PaymentModel.created_at.desc())
        stmt = self._apply_filters(stmt, filters)
        page_size = max(1, min(filters.page_size, 100))
        stmt = stmt.offset((max(1, filters.page) - 1) * page_size).limit(page_size)
        result = await self._session.execute(stmt)
        return tuple(payment_to_domain(row) for row in result.scalars().all())

    async def count_for_payment(self, filters: PaymentFilters) -> int:
        stmt = select(func.count()).select_from(PaymentModel)
        stmt = self._apply_filters(stmt, filters)
        result = await self._session.execute(stmt)
        return int(result.scalar_one())

    async def find_active_advance(self, quote_id: UUID) -> Payment | None:
        stmt = (
            select(PaymentModel)
            .where(
                PaymentModel.quote_id == quote_id,
                PaymentModel.concept == PaymentConcept.ADVANCE.value,
                PaymentModel.validation_status.in_(
                    [
                        PaymentValidationStatus.PENDING_VERIFICATION.value,
                        PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL.value,
                        PaymentValidationStatus.REFUND_PENDING.value,
                    ]
                ),
            )
            .order_by(PaymentModel.created_at.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        return payment_to_domain(row) if row is not None else None

    async def find_verified_advance(self, quote_id: UUID) -> Payment | None:
        stmt = (
            select(PaymentModel)
            .where(
                PaymentModel.quote_id == quote_id,
                PaymentModel.concept == PaymentConcept.ADVANCE.value,
                PaymentModel.validation_status == PaymentValidationStatus.VERIFIED.value,
            )
            .order_by(PaymentModel.created_at)
            .limit(1)
        )
        row = await self._session.scalar(stmt)
        return payment_to_domain(row) if row is not None else None

    async def get_by_mp_payment_id(self, mp_payment_id: str) -> Payment | None:
        stmt = select(PaymentModel).where(PaymentModel.mp_payment_id == mp_payment_id)
        row = await self._session.scalar(stmt.execution_options(populate_existing=True))
        return payment_to_domain(row) if row is not None else None

    async def quote_approval_facts(
        self, quote_ids: Iterable[UUID]
    ) -> Mapping[UUID, QuoteApprovalFacts]:
        ids = sorted(set(quote_ids))
        if not ids:
            return {}
        has_event = exists().where(EventModel.quote_id == QuoteModel.id)
        verified = (
            select(PaymentModel.id)
            .where(
                PaymentModel.quote_id == QuoteModel.id,
                PaymentModel.concept == PaymentConcept.ADVANCE.value,
                PaymentModel.validation_status == PaymentValidationStatus.VERIFIED.value,
            )
            .limit(1)
            .scalar_subquery()
        )
        rows = await self._session.execute(
            select(QuoteModel.id, QuoteModel.status, has_event, verified).where(
                QuoteModel.id.in_(ids)
            )
        )
        return {
            row[0]: QuoteApprovalFacts(QuoteStatus(row[1]), bool(row[2]), row[3]) for row in rows
        }

    async def lacks_contract(self, event_id: UUID) -> bool:
        return bool(await self._session.scalar(select(_awaiting_contract(event_id))))

    async def list_verified_mercado_pago_without_contract(
        self, *, since: datetime, limit: int
    ) -> Sequence[Payment]:
        stmt = (
            select(PaymentModel)
            .where(
                PaymentModel.payment_method == PaymentMethod.MERCADO_PAGO.value,
                PaymentModel.validation_status == PaymentValidationStatus.VERIFIED.value,
                PaymentModel.verified_at >= since,
                _awaiting_contract(PaymentModel.event_id),
            )
            .order_by(PaymentModel.verified_at, PaymentModel.id)
            .limit(limit)
        )
        rows = await self._session.scalars(stmt)
        return tuple(payment_to_domain(row) for row in rows)

    async def insert_if_absent(self, payment: Payment) -> bool:
        if payment.mp_payment_id is None:
            raise ValueError("insert_if_absent solo aplica a pagos con mp_payment_id")
        model = payment_to_model(payment)
        values = {
            attr.columns[0].key: getattr(model, attr.key)
            for attr in inspect(PaymentModel).column_attrs
            if getattr(model, attr.key) is not None
        }
        stmt = (
            insert(PaymentModel)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[PaymentModel.mp_payment_id])
            .returning(PaymentModel.id)
        )
        inserted = await self._session.scalar(stmt)
        if self._commit_on_save:
            await self._session.commit()
        return inserted is not None
