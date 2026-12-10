"""Remember source quota cooldowns and failed date checks across invocations."""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = depends_on = None


def upgrade():
    op.add_column('lead_sources', sa.Column('error_code', sa.String(50), nullable=True))
    op.add_column('lead_sources', sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('lead_sources', sa.Column('retry_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('lead_sources', 'retry_at')
    op.drop_column('lead_sources', 'checked_at')
    op.drop_column('lead_sources', 'error_code')
