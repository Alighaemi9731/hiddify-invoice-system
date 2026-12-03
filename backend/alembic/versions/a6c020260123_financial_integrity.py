"""Durable payment recovery work and owner-approved financial corrections."""
import sqlalchemy as sa

from alembic import op

revision = "a6c020260123"
down_revision = "c9e5a3b7d012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("capacity_changes",
        sa.Column("reseller_id", sa.Integer(), sa.ForeignKey("resellers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(128), primary_key=True), sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("start_users", sa.Integer(), nullable=False), sa.Column("start_active", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False))
    op.create_table("owner_broadcast_runs",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("parse_mode", sa.String(16)),
        sa.Column("unregistered", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)))
    op.create_index("ix_owner_broadcast_runs_started_at", "owner_broadcast_runs", ["started_at"])
    op.create_table("owner_broadcast_recipients",
        sa.Column("run_id", sa.String(32), sa.ForeignKey("owner_broadcast_runs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False), sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False))
    op.create_index("ix_owner_broadcast_recipients_status", "owner_broadcast_recipients", ["status"])
    op.add_column("invoices", sa.Column("content_version", sa.Integer(), server_default="1", nullable=False))
    op.add_column("invoices", sa.Column("delivered_version", sa.Integer(), nullable=True))
    op.add_column("invoices", sa.Column("latest_delivery_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("invoices", sa.Column("delivery_attempt_version", sa.Integer(), nullable=True))
    op.add_column("delivery_log", sa.Column("invoice_version", sa.Integer(), nullable=True))
    op.create_table("payment_restore_requests",
        sa.Column("reseller_id", sa.Integer(), sa.ForeignKey("resellers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False))


    op.create_table("financial_corrections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("invoice_id", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False), sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False), sa.Column("after", sa.JSON(), nullable=False),
        sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_financial_corrections_invoice_id", "financial_corrections", ["invoice_id"])


def downgrade() -> None:
    op.drop_table("owner_broadcast_recipients")
    op.drop_table("owner_broadcast_runs")
    op.drop_table("capacity_changes")
    op.drop_column("delivery_log", "invoice_version")
    for column in ("delivery_attempt_version", "latest_delivery_at", "delivered_version", "content_version"):
        op.drop_column("invoices", column)
    op.drop_table("financial_corrections")
    op.drop_table("payment_restore_requests")
