"""Acción de auditoría MP_PAYMENT_VERIFIED: el sistema verifica un pago de Mercado Pago (spec 10).

Revision ID: 0013_mp_payment_audit_action
Revises: 0012_mercado_pago_link
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013_mp_payment_audit_action"
down_revision: str | None = "0012_mercado_pago_link"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_ACTIONS = (
    "OVERRIDE_MOBILITY",
    "OVERRIDE_TRANSIT_INTERVAL",
    "APPROVE_OVERBOOKED_PAYMENT",
    "REJECT_OVERBOOKED_PAYMENT",
    "AUDIT_PAYMENT",
    "MANUAL_CONTRACT",
    "CONTRACT_SIGNED",
    "SEND_CONVERSATION_MESSAGE",
    "OVERRIDE_CONVERSATION_ASSIGNMENT",
    "CONTRACT_ISSUED",
    "CONTRACT_LINK_RESENT",
    "CONTRACT_REGENERATED",
    "CONTRACT_VOIDED",
)
NEW_ACTIONS = ("MP_PAYMENT_VERIFIED",)


def upgrade() -> None:
    op.drop_constraint("ck_audit_logs_action", "audit_logs", type_="check")
    op.create_check_constraint(
        "ck_audit_logs_action", "audit_logs", f"action IN {OLD_ACTIONS + NEW_ACTIONS}"
    )


def downgrade() -> None:
    # La bitácora es evidencia: no se borra para poder revertir.
    used = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM audit_logs WHERE action = 'MP_PAYMENT_VERIFIED'")
    )
    if used:
        raise RuntimeError("Hay auditoría MP_PAYMENT_VERIFIED: no se puede revertir 0013.")
    op.drop_constraint("ck_audit_logs_action", "audit_logs", type_="check")
    op.create_check_constraint("ck_audit_logs_action", "audit_logs", f"action IN {OLD_ACTIONS}")
