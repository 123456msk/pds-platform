from datetime import date, datetime
from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.core.model_base import Base, now

class ImagingStudy(Base):
    """一次影像采集（对应 DICOM Study），一个平台检查可关联多次采集。"""
    __tablename__ = "imaging_studies"
    id: Mapped[int] = mapped_column(primary_key=True)
    examination_id: Mapped[int] = mapped_column(ForeignKey("examinations.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    study_uid: Mapped[str] = mapped_column(String(80), index=True)
    study_date: Mapped[str] = mapped_column(String(12), default="")
    study_description: Mapped[str] = mapped_column(String(200), default="")
    modality: Mapped[str] = mapped_column(String(20), index=True)
    volume_id: Mapped[str] = mapped_column(String(20), default="v01")
    source: Mapped[str] = mapped_column(String(20), default="dicom")  # dicom / nifti
    patient_identity_mismatch: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    series: Mapped[list["ImagingSeries"]] = relationship(back_populates="study", cascade="all, delete-orphan")


class ImagingSeries(Base):
    """影像序列（对应 DICOM Series）。保留原始描述，人工分类不覆盖元数据。"""
    __tablename__ = "imaging_series"
    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("imaging_studies.id"), index=True)
    series_uid: Mapped[str] = mapped_column(String(80), index=True)
    modality: Mapped[str] = mapped_column(String(20), index=True)
    series_type: Mapped[str] = mapped_column(String(40), default="other", index=True)  # T2WI/DWI/ADC/CT/PET/other
    series_description: Mapped[str] = mapped_column(String(200), default="")
    protocol_name: Mapped[str] = mapped_column(String(120), default="")
    file_format: Mapped[str] = mapped_column(String(20), default="dicom")
    slice_count: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    pixel_spacing: Mapped[str] = mapped_column(String(120), default="")
    slice_thickness: Mapped[str] = mapped_column(String(40), default="")
    position: Mapped[list] = mapped_column(JSON, default=list)
    orientation: Mapped[list] = mapped_column(JSON, default=list)
    volume_id: Mapped[str] = mapped_column(String(20), default="v01")
    relative_path: Mapped[str] = mapped_column(Text, default="")
    nifti_path: Mapped[str] = mapped_column(Text, default="")
    conversion_status: Mapped[str] = mapped_column(String(20), default="pending")
    conversion_error: Mapped[str] = mapped_column(String(500), default="")
    parse_status: Mapped[str] = mapped_column(String(20), default="parsing", index=True)  # parsing/ready/failed
    review_status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending/confirmed/needs_review
    auto_classified: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    study: Mapped["ImagingStudy"] = relationship(back_populates="series")


class ImagingFile(Base):
    """影像文件索引。只存相对路径与哈希，不存绝对路径。"""
    __tablename__ = "imaging_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("imaging_series.id"), index=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("imaging_studies.id"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    file_size: Mapped[int] = mapped_column(BigInteger, default=0)
    file_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    file_format: Mapped[str] = mapped_column(String(20), default="dicom")
    volume_id: Mapped[str] = mapped_column(String(20), default="v01")
    relative_path: Mapped[str] = mapped_column(Text, default="")
    archive_member: Mapped[str] = mapped_column(String(255), default="")
    instance_number: Mapped[int] = mapped_column(Integer, default=0)
    sop_instance_uid: Mapped[str] = mapped_column(String(80), default="")
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ImportJob(Base):
    """一次导入任务，记录上传/解析进度与结果。"""
    __tablename__ = "import_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_no: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    examination_id: Mapped[int] = mapped_column(ForeignKey("examinations.id"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    modality: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(20), default="uploading", index=True)  # uploading/parsing/ready/failed
    progress: Mapped[int] = mapped_column(Integer, default=0)
    total_files: Mapped[int] = mapped_column(Integer, default=0)
    parsed_files: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(String(500), default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


