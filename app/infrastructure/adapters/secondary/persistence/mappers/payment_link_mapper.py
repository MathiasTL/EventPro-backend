"""Conversión explícita entre PaymentLinkModel y la entidad PaymentLink."""

from app.domain.entities.payment_link import PaymentLink, PaymentLinkStatus
from app.infrastructure.adapters.secondary.persistence.models.payment_link_model import (
    PaymentLinkModel,
)


def payment_link_to_domain(row: PaymentLinkModel) -> PaymentLink:
    return PaymentLink(
        id=row.id,
        quote_id=row.quote_id,
        preference_id=row.preference_id,
        checkout_url=row.checkout_url,
        expires_at=row.expires_at,
        status=PaymentLinkStatus(row.status),
        voided_at=row.voided_at,
        created_at=row.created_at,
    )


def payment_link_to_model(link: PaymentLink) -> PaymentLinkModel:
    return PaymentLinkModel(
        id=link.id,
        quote_id=link.quote_id,
        preference_id=link.preference_id,
        checkout_url=link.checkout_url,
        expires_at=link.expires_at,
        status=link.status.value,
        voided_at=link.voided_at,
        created_at=link.created_at,
    )
