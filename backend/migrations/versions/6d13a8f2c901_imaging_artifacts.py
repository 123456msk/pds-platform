"""Readable imaging archives and derived model inputs.

Revision ID: 6d13a8f2c901
Revises: 5f2c8a1e9d04
"""
from alembic import op
import sqlalchemy as sa

revision = "6d13a8f2c901"
down_revision = "5f2c8a1e9d04"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("imaging_series", sa.Column("nifti_path", sa.Text(), nullable=False, server_default=sa.text("('')")))
    op.add_column("imaging_series", sa.Column("conversion_status", sa.String(20), nullable=False, server_default="pending"))
    op.add_column("imaging_series", sa.Column("conversion_error", sa.String(500), nullable=False, server_default=""))
    op.add_column("imaging_files", sa.Column("archive_member", sa.String(255), nullable=False, server_default=""))
    op.alter_column("imaging_files", "file_size", existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=False)


def downgrade():
    op.alter_column("imaging_files", "file_size", existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=False)
    op.drop_column("imaging_files", "archive_member")
    for name in ("conversion_error", "conversion_status", "nifti_path"):
        op.drop_column("imaging_series", name)
