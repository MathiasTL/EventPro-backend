"""Última consulta del cron en cada link de pago (revisión del PR #64, punto 2).

La consulta periódica tomaba siempre los 50 links que vencían primero: con más links vigentes, el
resto no se consultaba hasta que esos vencieran. Ahora recorre todos en páginas y ordena por
``last_polled_at`` (los nunca consultados primero), de modo que un ciclo sin tiempo para todos
sigue en el siguiente donde quedó. Los links existentes quedan en ``NULL``: van primero.

Revision ID: 0015_link_last_polled_at
Revises: 0014_single_verified_advance
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0015_link_last_polled_at"
down_revision: str | None = "0014_single_verified_advance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "quote_payment_links",
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("quote_payment_links", "last_polled_at")
