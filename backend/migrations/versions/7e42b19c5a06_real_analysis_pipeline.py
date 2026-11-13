"""Persist analysis inputs, algorithm identities and output artifacts."""
from alembic import op
import sqlalchemy as sa

revision = '7e42b19c5a06'
down_revision = '6d13a8f2c901'
branch_labels = None
depends_on = None


def upgrade():
    for name in ['input_snapshot', 'provider_snapshot', 'result']:
        op.add_column('analysis_jobs', sa.Column(name, sa.JSON(), nullable=True))
        op.execute(sa.text(f"UPDATE analysis_jobs SET {name} = JSON_OBJECT() WHERE {name} IS NULL"))
        op.alter_column('analysis_jobs', name, existing_type=sa.JSON(), nullable=False)
    op.add_column('analysis_jobs', sa.Column('volume_id', sa.String(20), nullable=False, server_default='v01'))
    op.add_column('analysis_jobs', sa.Column('output_path', sa.Text(), nullable=True))
    op.execute(sa.text("UPDATE analysis_jobs SET output_path = '' WHERE output_path IS NULL"))
    op.alter_column('analysis_jobs', 'output_path', existing_type=sa.Text(), nullable=False)
    op.alter_column('analysis_jobs', 'volume_id', existing_type=sa.String(20), server_default=None)
    op.add_column('analysis_jobs', sa.Column('run_token', sa.String(64), nullable=False, server_default=''))
    op.alter_column('analysis_jobs', 'run_token', existing_type=sa.String(64), server_default=None)
    op.add_column('analysis_jobs', sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    for name in ['lease_expires_at', 'run_token', 'output_path', 'volume_id', 'result', 'provider_snapshot', 'input_snapshot']:
        op.drop_column('analysis_jobs', name)
