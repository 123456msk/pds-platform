"""Structured clinical reports with review snapshots and optimistic revisions."""
from alembic import op
import sqlalchemy as sa

revision = 'a92e310b74d1'
down_revision = '8c18a2b9f003'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('reports') as batch:
        batch.alter_column('job_id', existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column('document', sa.JSON(), nullable=True))
        batch.add_column(sa.Column('history', sa.JSON(), nullable=True))
        batch.add_column(sa.Column('revision', sa.Integer(), nullable=False, server_default='0'))


def downgrade():
    # Manual reports have no AI job; retain them rather than silently deleting records.
    if op.get_bind().scalar(sa.text('SELECT COUNT(*) FROM reports WHERE job_id IS NULL')):
        raise RuntimeError('存在人工报告，不能降级为仅支持 AI 报告的结构')
    with op.batch_alter_table('reports') as batch:
        batch.drop_column('revision')
        batch.drop_column('history')
        batch.drop_column('document')
        batch.alter_column('job_id', existing_type=sa.Integer(), nullable=False)
