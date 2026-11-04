"""Initial persistent bot state. Immutable schema snapshot."""
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = depends_on = None


def upgrade():
    op.create_table("users", sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
                    sa.Column("verified", sa.Boolean(), nullable=False), sa.Column("state", sa.String(30), nullable=False),
                    sa.Column("last_action_at", sa.DateTime(timezone=True)), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("bookings", sa.Column("id", sa.String(32), primary_key=True),
                    sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
                    sa.Column("details", sa.Text(), nullable=False), sa.Column("status", sa.String(30), nullable=False),
                    sa.Column("amount", sa.Integer(), nullable=False), sa.Column("currency", sa.String(3), nullable=False),
                    sa.Column("title", sa.String(32), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                    sa.CheckConstraint("amount > 0"), sa.CheckConstraint("status IN ('pending_review','awaiting_payment','paid','confirmed','rejected','cancelled')"))
    op.create_index("ix_bookings_user_id", "bookings", ["user_id"])
    op.create_index("ix_bookings_status", "bookings", ["status"])
    op.create_table("payments", sa.Column("charge_id", sa.String(256), primary_key=True),
                    sa.Column("booking_id", sa.String(32), sa.ForeignKey("bookings.id"), nullable=False, unique=True),
                    sa.Column("amount", sa.Integer(), nullable=False), sa.Column("currency", sa.String(3), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("inbox", sa.Column("update_id", sa.BigInteger(), primary_key=True, autoincrement=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("payment_issues", sa.Column("charge_id", sa.String(256), primary_key=True),
                    sa.Column("actor_id", sa.BigInteger(), nullable=False), sa.Column("invoice_payload", sa.String(128), nullable=False),
                    sa.Column("amount", sa.Integer(), nullable=False), sa.Column("currency", sa.String(3), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("outbox", sa.Column("id", sa.String(32), primary_key=True),
                    sa.Column("event_key", sa.String(160), unique=True, nullable=False),
                    sa.Column("method", sa.String(50), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
                    sa.Column("status", sa.String(20), nullable=False), sa.Column("attempts", sa.Integer(), nullable=False),
                    sa.Column("available_at", sa.DateTime(timezone=True), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_outbox_status", "outbox", ["status"])
    op.create_index("ix_outbox_available_at", "outbox", ["available_at"])
    op.create_table("audit", sa.Column("id", sa.String(32), primary_key=True), sa.Column("actor_id", sa.BigInteger(), nullable=False),
                    sa.Column("action", sa.String(50), nullable=False), sa.Column("object_id", sa.String(32), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))


def downgrade():
    for table in ("audit", "outbox", "payment_issues", "inbox", "payments", "bookings", "users"):
        op.drop_table(table)
