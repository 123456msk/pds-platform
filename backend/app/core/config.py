import os
from dataclasses import dataclass
from pathlib import Path

# 影像文件存储根目录（默认在 backend/data/imaging 下，可用环境变量覆盖以指向任意磁盘）。
IMAGING_ROOT = Path(os.getenv("PDS_IMAGING_ROOT", Path(__file__).resolve().parents[2] / "data" / "imaging")).resolve()

# 上传与解压安全上限（宽松但可防磁盘/内存/解压炸弹）。
MAX_UPLOAD_BYTES = int(os.getenv("PDS_MAX_UPLOAD_BYTES", 20 * 1024**3))
MAX_ARCHIVE_MEMBERS = int(os.getenv("PDS_MAX_ARCHIVE_MEMBERS", 10_000))
MAX_ARCHIVE_UNCOMPRESSED_BYTES = int(os.getenv("PDS_MAX_ARCHIVE_UNCOMPRESSED_BYTES", 80 * 1024**3))
MAX_ARCHIVE_COMPRESSION_RATIO = float(os.getenv("PDS_MAX_ARCHIVE_COMPRESSION_RATIO", "200"))

# 本机安装的 MySQL 8 实例默认连接串。
# 生产/内网部署一律通过 PDS_DATABASE_URL 覆盖，不要依赖这里的默认值。
DEFAULT_DATABASE_URL = "mysql+pymysql://root:123456@127.0.0.1:3306/pds?charset=utf8mb4"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEFAULT_MODEL_ROOT = Path(__file__).resolve().parents[2] / "artifacts" / "models"


@dataclass(frozen=True)
class Settings:
    database_url: str = DEFAULT_DATABASE_URL
    demo_mode: bool = False
    production: bool = False
    cookie_secure: bool = False
    idle_minutes: int = 30
    absolute_hours: int = 8
    redis_url: str = DEFAULT_REDIS_URL
    analysis_soft_time_limit: int = 14400
    analysis_max_retries: int = 2
    model_root: Path = DEFAULT_MODEL_ROOT
    localization_provider: str = "manual_slice_range_v1"
    segmentation_provider: str = "nnunet_prostate_zones_v1"
    alignment_provider: str = "landmarks_and_mr_rigid_v1"
    prediction_provider: str = "pet_radiomics_gbdt_v1"

    @classmethod
    def from_env(cls):
        production = os.getenv("PDS_ENV", "development") == "production"
        settings = cls(
            database_url=os.getenv("PDS_DATABASE_URL", DEFAULT_DATABASE_URL),
            demo_mode=os.getenv("PDS_DEMO_MODE", "false").lower() == "true",
            production=production,
            cookie_secure=os.getenv("PDS_COOKIE_SECURE", str(production)).lower() == "true",
            idle_minutes=int(os.getenv("PDS_IDLE_MINUTES", "30")),
            absolute_hours=int(os.getenv("PDS_ABSOLUTE_HOURS", "8")),
            redis_url=os.getenv("PDS_REDIS_URL", DEFAULT_REDIS_URL),
            analysis_soft_time_limit=int(os.getenv("PDS_ANALYSIS_SOFT_TIME_LIMIT", "14400")),
            analysis_max_retries=int(os.getenv("PDS_ANALYSIS_MAX_RETRIES", "2")),
            model_root=Path(os.getenv("PDS_MODEL_ROOT", DEFAULT_MODEL_ROOT)).resolve(),
            localization_provider=os.getenv("PDS_LOCALIZATION_PROVIDER", "manual_slice_range_v1"),
            segmentation_provider=os.getenv("PDS_SEGMENTATION_PROVIDER", "nnunet_prostate_zones_v1"),
            alignment_provider=os.getenv("PDS_ALIGNMENT_PROVIDER", "landmarks_and_mr_rigid_v1"),
            prediction_provider=os.getenv("PDS_PREDICTION_PROVIDER", "pet_radiomics_gbdt_v1"),
        )
        if production and not settings.cookie_secure:
            raise RuntimeError("生产环境必须启用 Secure Cookie")
        if production and not settings.database_url.startswith("mysql+pymysql://"):
            raise RuntimeError("生产环境请配置 MySQL 数据库")
        if not settings.redis_url.startswith(("redis://", "rediss://")):
            raise RuntimeError("Redis 地址必须以 redis:// 或 rediss:// 开头")
        if settings.idle_minutes <= 0 or settings.absolute_hours <= 0:
            raise RuntimeError("会话期限必须为正数")
        if settings.analysis_soft_time_limit <= 0 or settings.analysis_max_retries < 0:
            raise RuntimeError("分析任务超时必须为正数，重试次数不能为负")
        return settings
