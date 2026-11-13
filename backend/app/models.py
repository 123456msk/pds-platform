"""Register all feature models with the shared SQLAlchemy metadata."""
from app.core.model_base import Base, now
from app.modules.accounts.models import AppSetting, User, Session, LoginAttempt, AuditLog
from app.modules.patients.models import Case, Patient, Examination
from app.modules.imaging.models import ImagingStudy, ImagingSeries, ImagingFile, ImportJob
from app.modules.analysis.models import AnalysisJob
from app.modules.reports.models import Report
from app.modules.model_registry.models import ModelVersion
