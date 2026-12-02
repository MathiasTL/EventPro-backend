"""Tabla quote_payment_links (0012_mercado_pago_link): un link de Mercado Pago por cotización.

``last_polled_at`` (0015_link_last_polled_at) ordena la consulta periódica.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.adapters.secondary.persistence.models.base import Base


class PaymentLinkModel(Base):
    __tablename__ = "quote_payment_links"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'VOIDED')", name="ck_quote_payment_links_status"),
        CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_quote_payment_links_voided_at",
        ),
        # La consulta periódica recorre los links activos por vencimiento (spec 10, 4.2).
        Index("ix_quote_payment_links_status_expires_at", "status", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    quote_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("quotes.id"), nullable=False, unique=True
    )
    preference_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    checkout_url: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, server_default=text("'ACTIVE'"))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Última consulta del cron; ``None`` si nunca se consultó (va primero).
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
