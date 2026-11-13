"""imaging tables

Revision ID: 5f2c8a1e9d04
Revises: b1f4a7c93e02
Create Date: 2026-11-10

新增影像四张表：imaging_studies / imaging_series / imaging_files / import_jobs。
所有列与 models.py 的 nullable 定义保持一致（仅 import_jobs.created_by 与 finished_at 可空）。
"""

from alembic import op
import sqlalchemy as sa


revision = "5f2c8a1e9d04"
down_revision = "b1f4a7c93e02"
branch_labels = None
depends_on = None


def _studies_cols():
    return [
        sa.Column("id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("examination_id", sa.Integer(), sa.ForeignKey("examinations.id"), nullable=False, index=True),
        sa.Column("patient_id", sa.Integer(), sa.ForeignKey("patients.id"), nullable=False, index=True),
        sa.Column("study_uid", sa.String(80), nullable=False, index=True),
        sa.Column("study_date", sa.String(12), nullable=False, server_default=""),
        sa.Column("study_description", sa.String(200), nullable=False, server_default=""),
        sa.Column("modality", sa.String(20), nullable=False, index=True),
        sa.Column("volume_id", sa.String(20), nullable=False, server_default="v01"),
        sa.Column("source", sa.String(20), nullable=False, server_default="dicom"),
        sa.Column("patient_identity_mismatch", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def _series_cols():
    return [
        sa.Column("id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("study_id", sa.Integer(), sa.ForeignKey("imaging_studies.id"), nullable=False, index=True),
        sa.Column("series_uid", sa.String(80), nullable=False, index=True),
        sa.Column("modality", sa.String(20), nullable=False, index=True),
        sa.Column("series_type", sa.String(40), nullable=False, server_default="other", index=True),
        sa.Column("series_description", sa.String(200), nullable=False, server_default=""),
        sa.Column("protocol_name", sa.String(120), nullable=False, server_default=""),
        sa.Column("file_format", sa.String(20), nullable=False, server_default="dicom"),
        sa.Column("slice_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("width", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("height", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pixel_spacing", sa.String(120), nullable=False, server_default=""),
        sa.Column("slice_thickness", sa.String(40), nullable=False, server_default=""),
        sa.Column("position", sa.JSON(), nullable=False),
        sa.Column("orientation", sa.JSON(), nullable=False),
        sa.Column("volume_id", sa.String(20), nullable=False, server_default="v01"),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("parse_status", sa.String(20), nullable=False, server_default="parsing", index=True),
        sa.Column("review_status", sa.String(20), nullable=False, server_default="pending", index=True),
        sa.Column("auto_classified", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("error", sa.String(500), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def _files_cols():
    return [
        sa.Column("id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("series_id", sa.Integer(), sa.ForeignKey("imaging_series.id"), nullable=False, index=True),
        sa.Column("study_id", sa.Integer(), sa.ForeignKey("imaging_studies.id"), nullable=False, index=True),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("file_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("file_hash", sa.String(64), nullable=False, server_default="", index=True),
        sa.Column("file_format", sa.String(20), nullable=False, server_default="dicom"),
        sa.Column("volume_id", sa.String(20), nullable=False, server_default="v01"),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("instance_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sop_instance_uid", sa.String(80), nullable=False, server_default=""),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def _jobs_cols():
    return [
        sa.Column("id", sa.Integer(), nullable=False, primary_key=True),
        sa.Column("job_no", sa.String(32), nullable=False, unique=True, index=True),
        sa.Column("examination_id", sa.Integer(), sa.ForeignKey("examinations.id"), nullable=False, index=True),
        sa.Column("patient_id", sa.Integer(), sa.ForeignKey("patients.id"), nullable=False, index=True),
        sa.Column("modality", sa.String(20), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="uploading", index=True),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_files", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("parsed_files", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.String(500), nullable=False, server_default=""),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now(), index=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table("imaging_studies", *_studies_cols())
    op.create_table("imaging_series", *_series_cols())
    op.create_table("imaging_files", *_files_cols())
    op.create_table("import_jobs", *_jobs_cols())


def downgrade() -> None:
    op.drop_table("import_jobs")
    op.drop_table("imaging_files")
    op.drop_table("imaging_series")
    op.drop_table("imaging_studies")
