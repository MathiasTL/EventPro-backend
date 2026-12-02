"""Link de pago con Mercado Pago (spec 10): medio MERCADO_PAGO, datos del pago y links.

- ``payments``: medio ``MERCADO_PAGO`` (se conserva ``UNSPECIFIED`` de 0011), ``evidence_path``
  nulo solo para ese medio, ``mp_payment_id`` único (idempotencia, 4.9), ``mp_date_approved`` y
  ``manual_review_reason``.
- ``quote_payment_links``: la preferencia de Checkout Pro de cada cotización.
"""

import sqlalchemy as sa

from alembic import op

revision = "0012_mercado_pago_link"
down_revision = "0011_payment_receipt"
branch_labels = None
depends_on = None

_PAYMENT_METHOD_CHECK = "ck_payments_payment_method"
_METHODS = "'YAPE', 'PLIN', 'BANK_TRANSFER', 'CASH', 'UNSPECIFIED'"
_REASONS = "'OVERBOOKED', 'CONFLICT', 'MISMATCH', 'LATE_APPROVAL', 'DUPLICATE'"


def _replace_method_check(condition: str) -> None:
    op.drop_constraint(_PAYMENT_METHOD_CHECK, "payments", type_="check")
    op.create_check_constraint(_PAYMENT_METHOD_CHECK, "payments", condition)


def upgrade() -> None:
    _replace_method_check(f"payment_method IN ({_METHODS}, 'MERCADO_PAGO')")
    op.add_column("payments", sa.Column("mp_payment_id", sa.String(length=32), nullable=True))
    op.add_column(
        "payments", sa.Column("mp_date_approved", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "payments", sa.Column("manual_review_reason", sa.String(length=20), nullable=True)
    )
    op.alter_column("payments", "evidence_path", existing_type=sa.String(length=255), nullable=True)
    op.create_index("uq_payments_mp_payment_id", "payments", ["mp_payment_id"], unique=True)
    op.create_check_constraint(
        "ck_payments_evidence_by_method",
        "payments",
        "(payment_method = 'MERCADO_PAGO') = (evidence_path IS NULL)",
    )
    op.create_check_constraint(
        "ck_payments_mp_payment_id_by_method",
        "payments",
        "(payment_method = 'MERCADO_PAGO') = (mp_payment_id IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_payments_mercado_pago_advance",
        "payments",
        "payment_method <> 'MERCADO_PAGO' OR "
        "(concept = 'ADVANCE' AND mp_date_approved IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_payments_manual_review_reason",
        "payments",
        f"manual_review_reason IS NULL OR (concept = 'ADVANCE' AND manual_review_reason IN "
        f"({_REASONS}))",
    )

    op.create_table(
        "quote_payment_links",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("quote_id", sa.Uuid(), nullable=False),
        sa.Column("preference_id", sa.String(length=64), nullable=False),
        sa.Column("checkout_url", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status", sa.String(length=10), nullable=False, server_default=sa.text("'ACTIVE'")
        ),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.CheckConstraint("status IN ('ACTIVE', 'VOIDED')", name="ck_quote_payment_links_status"),
        sa.CheckConstraint(
            "(status = 'VOIDED') = (voided_at IS NOT NULL)",
            name="ck_quote_payment_links_voided_at",
        ),
        sa.ForeignKeyConstraint(["quote_id"], ["quotes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("quote_id"),
        sa.UniqueConstraint("preference_id"),
    )
    op.create_index(
        "ix_quote_payment_links_status_expires_at",
        "quote_payment_links",
        ["status", "expires_at"],
    )


def downgrade() -> None:
    # Un cobro de Mercado Pago no tiene imagen ni otro medio al que reasignarse sin inventar datos.
    existing = op.get_bind().execute(
        sa.text("SELECT 1 FROM payments WHERE payment_method = 'MERCADO_PAGO' LIMIT 1")
    )
    if existing.first() is not None:
        raise RuntimeError("Hay pagos con método MERCADO_PAGO: resuélvelos antes de revertir 0012.")
    op.drop_index("ix_quote_payment_links_status_expires_at", table_name="quote_payment_links")
    op.drop_table("quote_payment_links")
    op.drop_constraint("ck_payments_manual_review_reason", "payments", type_="check")
    op.drop_constraint("ck_payments_mercado_pago_advance", "payments", type_="check")
    op.drop_constraint("ck_payments_mp_payment_id_by_method", "payments", type_="check")
    op.drop_constraint("ck_payments_evidence_by_method", "payments", type_="check")
    op.drop_index("uq_payments_mp_payment_id", table_name="payments")
    op.alter_column(
        "payments", "evidence_path", existing_type=sa.String(length=255), nullable=False
    )
    op.drop_column("payments", "manual_review_reason")
    op.drop_column("payments", "mp_date_approved")
    op.drop_column("payments", "mp_payment_id")
    _replace_method_check(f"payment_method IN ({_METHODS})")
