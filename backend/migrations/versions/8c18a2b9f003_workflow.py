"""Persist reviewed inputs and workflow confirmation."""
from alembic import op
import sqlalchemy as sa
revision = '8c18a2b9f003'
down_revision = '7e42b19c5a06'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('examinations', sa.Column('workflow', sa.JSON(), nullable=True))
    op.execute(sa.text("UPDATE examinations SET workflow = JSON_OBJECT() WHERE workflow IS NULL"))
    op.alter_column('examinations', 'workflow', existing_type=sa.JSON(), nullable=False)

def downgrade():
    op.drop_column('examinations', 'workflow')
