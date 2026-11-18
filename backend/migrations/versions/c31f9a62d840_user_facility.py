"""Add editable medical facility to user profiles."""
from alembic import op
import sqlalchemy as sa

revision = 'c31f9a62d840'
down_revision = 'a92e310b74d1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('facility', sa.String(150), nullable=False, server_default=''))


def downgrade():
    op.drop_column('users', 'facility')
