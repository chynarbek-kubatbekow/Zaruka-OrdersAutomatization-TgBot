"""Persistent cross-source identity, review queue and source candidates."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = depends_on = None


def upgrade():
    op.add_column("lead_candidates", sa.Column("record_id", sa.String(64), nullable=True))
    op.add_column("lead_candidates", sa.Column("reply_available", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_lead_candidates_record_id", "lead_candidates", ["record_id"])
    op.create_table("lead_records",
        sa.Column("id", sa.String(64), primary_key=True), sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False), sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column("contacts", sa.JSON(), nullable=False), sa.Column("first_published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("publication_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("owner_id", sa.String(64)), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for column in ("chat_id", "created_at"):
        op.create_index("ix_lead_records_" + column, "lead_records", [column])
    op.create_table("lead_aliases", sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("record_id", sa.String(64), sa.ForeignKey("lead_records.id"), nullable=False))
    op.create_index("ix_lead_aliases_record_id", "lead_aliases", ["record_id"])
    op.create_table("lead_sources",
        sa.Column("id", sa.String(64), primary_key=True), sa.Column("url", sa.Text(), nullable=False),
        sa.Column("domain", sa.String(253), nullable=False), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("access_method", sa.String(30), nullable=False), sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observations", sa.Integer(), nullable=False))
    op.create_index("ix_lead_sources_domain", "lead_sources", ["domain"])


def downgrade():
    for table in ("lead_sources", "lead_aliases", "lead_records"):
        op.drop_table(table)
    op.drop_index("ix_lead_candidates_record_id", table_name="lead_candidates")
    op.drop_column("lead_candidates", "record_id")
    op.drop_column("lead_candidates", "reply_available")
