"""Observable cloud scheduling and once-per-run reports."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = depends_on = None


def upgrade():
    op.add_column("lead_runs", sa.Column("reported", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table("lead_scheduler", sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("next_due", sa.DateTime(timezone=True), nullable=False),
        sa.Column("queued_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_tick", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_worker", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_table("lead_scheduler")
    op.drop_column("lead_runs", "reported")
