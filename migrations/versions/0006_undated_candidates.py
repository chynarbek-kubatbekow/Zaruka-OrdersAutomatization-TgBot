"""Allow unknown original publication dates without fabricating timestamps."""
from alembic import op
import sqlalchemy as sa

revision = '0006'
down_revision = '0005'
branch_labels = depends_on = None


def upgrade():
    with op.batch_alter_table('lead_candidates') as batch:
        batch.alter_column('published_at', existing_type=sa.DateTime(timezone=True), nullable=True)


def downgrade():
    if op.get_bind().scalar(sa.text('SELECT count(*) FROM lead_candidates WHERE published_at IS NULL')):
        raise RuntimeError('Undated candidates must be resolved before downgrading; no data removed')
    with op.batch_alter_table('lead_candidates') as batch:
        batch.alter_column('published_at', existing_type=sa.DateTime(timezone=True), nullable=False)
