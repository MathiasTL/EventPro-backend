"""A lo sumo un adelanto VERIFIED por cotización (revisión del PR #64).

Un comprobante manual y un pago con el link de Mercado Pago pueden llegar para la misma cotización.
La aplicación impide verificar el segundo; este índice único parcial lo garantiza también cuando
dos verificaciones corren a la vez sin el candado de la cotización.

Revision ID: 0014_single_verified_advance
Revises: 0013_mp_payment_audit_action
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0014_single_verified_advance"
down_revision: str | None = "0013_mp_payment_audit_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_payments_verified_advance"
VERIFIED_ADVANCE = "concept = 'ADVANCE' AND validation_status = 'VERIFIED'"


def upgrade() -> None:
    # Se revisa antes para que el error nombre las cotizaciones, no solo la clave duplicada.
    duplicated = (
        op.get_bind()
        .scalars(
            sa.text(
                f"SELECT quote_id FROM payments WHERE {VERIFIED_ADVANCE} "
                "GROUP BY quote_id HAVING count(*) > 1 ORDER BY quote_id"
            )
        )
        .all()
    )
    if duplicated:
        quotes = ", ".join(str(quote_id) for quote_id in duplicated)
        raise RuntimeError(
            f"Cotizaciones con más de un adelanto VERIFIED: {quotes}. Resuelve los duplicados "
            "(REFUND_PENDING o REJECTED) antes de aplicar 0014."
        )
    op.create_index(
        INDEX,
        "payments",
        ["quote_id"],
        unique=True,
        postgresql_where=sa.text(VERIFIED_ADVANCE),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="payments")
