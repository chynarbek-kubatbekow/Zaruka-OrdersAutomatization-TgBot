"""Durable search queue and expiring Telegram cards."""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = depends_on = None


def upgrade():
    op.add_column("outbox", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("outbox", sa.Column("depends_on", sa.String(32), nullable=True))
    op.create_index("ix_outbox_expires_at", "outbox", ["expires_at"])
    op.create_table("lead_runtime", sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False))
    op.execute(sa.text("INSERT INTO lead_runtime (id) VALUES (1)"))
    op.create_table("lead_runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("slot", sa.Integer(), nullable=False, unique=True),
        sa.Column("criteria", sa.Text(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("lead_candidates",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("lead_runs.id"), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False), sa.Column("title", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("model_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for column in ("run_id", "expires_at", "status"):
        op.create_index("ix_lead_candidates_" + column, "lead_candidates", [column])
    op.create_table("lead_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("lead_runs.id"), nullable=False),
        sa.Column("task_key", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease", sa.String(32), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(50), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("run_id", "task_key"))
    for column in ("run_id", "status", "available_at"):
        op.create_index("ix_lead_jobs_" + column, "lead_jobs", [column])


def downgrade():
    for table in ("lead_jobs", "lead_candidates", "lead_runs", "lead_runtime"):
        op.drop_table(table)
    op.drop_index("ix_outbox_expires_at", table_name="outbox")
    op.drop_column("outbox", "expires_at")
    op.drop_column("outbox", "depends_on")
