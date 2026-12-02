import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"
DEFAULT_MODEL_ROOT = BACKEND_ROOT / "artifacts" / "models"
DEFAULT_IDLE_MINUTES = 240
DEFAULT_ABSOLUTE_HOURS = 24
CENTROID_ALIGNMENT_PROVIDER = "prostate_centroid_v1"


def _load_config():
    path = Path(os.getenv("PDS_CONFIG_FILE", "application.yml"))
    if not path.is_absolute():
        path = BACKEND_ROOT / path
    path = path.resolve()
    if not path.exists() and "PDS_CONFIG_FILE" not in os.environ:
        return path, {}
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行）" if mark else ""
        raise RuntimeError(f"配置文件 YAML 格式错误{location}，请检查 {path}") from None
    except (OSError, UnicodeError):
        raise RuntimeError(f"无法读取配置文件 {path}") from None
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise RuntimeError(f"配置文件顶层必须是键值配置，请检查 {path}")
    return path, document


CONFIG_PATH, _CONFIG = _load_config()


def _section(name):
    value = _CONFIG.get(name, {})
    if not isinstance(value, dict):
        raise RuntimeError(f"配置项 {name} 必须是键值配置")
    return value


def _value(section, key, environment, default):
    return os.getenv(environment, _section(section).get(key, default))


def _boolean(section, key, environment, default):
    value = _value(section, key, environment, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise RuntimeError(f"配置项 {section}.{key} 必须是 true 或 false")


def _number(section, key, environment, default, convert=int, minimum=1):
    value = _value(section, key, environment, default)
    try:
        if isinstance(value, bool) or (convert is int and isinstance(value, float)):
            raise ValueError
        number = convert(value)
        if not math.isfinite(number) or number < minimum or (convert is float and number == 0):
            raise ValueError
        return number
    except (TypeError, ValueError, OverflowError):
        requirement = f"大于等于 {minimum} 的整数" if convert is int else "正数"
        raise RuntimeError(f"配置项 {section}.{key} 必须是{requirement}") from None


def _path(section, key, environment, default):
    value = _value(section, key, environment, default)
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise RuntimeError(f"配置项 {section}.{key} 必须是有效路径")
    path = Path(value)
    if environment not in os.environ and not path.is_absolute():
        path = CONFIG_PATH.parent / path
    return path.resolve()


def _database_url():
    database = _section("database")
    value = os.getenv("PDS_DATABASE_URL", database.get("url"))
    if value is not None:
        try:
            parsed = make_url(value)
            if parsed.drivername != "mysql+pymysql" or not parsed.host or not parsed.database:
                raise ValueError
            if parsed.port is not None and not 1 <= parsed.port <= 65535:
                raise ValueError
        except (ArgumentError, TypeError, ValueError):
            raise RuntimeError("数据库连接配置无效，请使用 mysql+pymysql 连接串") from None
        return value
    required = ("host", "name", "username", "password")
    if any(key not in database for key in required):
        raise RuntimeError("请在 backend/application.yml 填写数据库配置，或设置 PDS_DATABASE_URL；配置格式见 README.md")
    if any(not isinstance(database[key], str) or (key != "password" and not database[key].strip()) for key in required):
        raise RuntimeError("database.host、name、username 和 password 必须是文本；密码请用引号括起")
    port = _number("database", "port", "PDS_DATABASE_PORT", 3306)
    if port > 65535:
        raise RuntimeError("配置项 database.port 必须在 1–65535 之间")
    charset = database.get("charset", "utf8mb4")
    if not isinstance(charset, str) or not charset:
        raise RuntimeError("配置项 database.charset 必须是文本")
    return URL.create("mysql+pymysql", username=database["username"], password=database["password"],
                      host=database["host"], port=port, database=database["name"],
                      query={"charset": charset}).render_as_string(hide_password=False)


# Module-level limits are shared by uploads, parsers and storage in every process.
IMAGING_ROOT = _path("storage", "imaging_root", "PDS_IMAGING_ROOT", BACKEND_ROOT / "data" / "imaging")
MAX_UPLOAD_BYTES = _number("uploads", "max_bytes", "PDS_MAX_UPLOAD_BYTES", 20 * 1024**3)
MAX_ARCHIVE_MEMBERS = _number("uploads", "max_archive_members", "PDS_MAX_ARCHIVE_MEMBERS", 10_000)
MAX_ARCHIVE_UNCOMPRESSED_BYTES = _number("uploads", "max_uncompressed_bytes", "PDS_MAX_ARCHIVE_UNCOMPRESSED_BYTES", 80 * 1024**3)
MAX_ARCHIVE_COMPRESSION_RATIO = _number("uploads", "max_compression_ratio", "PDS_MAX_ARCHIVE_COMPRESSION_RATIO", 200, float, minimum=0)


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default="", repr=False)
    demo_mode: bool = False
    production: bool = False
    cookie_secure: bool = False
    idle_minutes: int = DEFAULT_IDLE_MINUTES
    absolute_hours: int = DEFAULT_ABSOLUTE_HOURS
    redis_url: str = field(default=DEFAULT_REDIS_URL, repr=False)
    analysis_soft_time_limit: int = 14400
    analysis_max_retries: int = 2
    model_root: Path = DEFAULT_MODEL_ROOT
    localization_provider: str = "manual_slice_range_v1"
    segmentation_provider: str = "nnunet_prostate_zones_v1"
    alignment_provider: str = CENTROID_ALIGNMENT_PROVIDER
    prediction_provider: str = "pet_radiomics_gbdt_v1"

    @classmethod
    def from_env(cls):
        environment = _value("app", "environment", "PDS_ENV", "development")
        if not isinstance(environment, str) or environment not in {"development", "production"}:
            raise RuntimeError("配置项 app.environment 必须是 development 或 production")
        production = environment == "production"
        settings = cls(
            database_url=_database_url(),
            demo_mode=_boolean("app", "demo_mode", "PDS_DEMO_MODE", False),
            production=production,
            cookie_secure=_boolean("session", "cookie_secure", "PDS_COOKIE_SECURE", production),
            idle_minutes=_number("session", "idle_minutes", "PDS_IDLE_MINUTES", DEFAULT_IDLE_MINUTES),
            absolute_hours=_number("session", "absolute_hours", "PDS_ABSOLUTE_HOURS", DEFAULT_ABSOLUTE_HOURS),
            redis_url=_value("redis", "url", "PDS_REDIS_URL", DEFAULT_REDIS_URL),
            analysis_soft_time_limit=_number("analysis", "soft_time_limit", "PDS_ANALYSIS_SOFT_TIME_LIMIT", 14400),
            analysis_max_retries=_number("analysis", "max_retries", "PDS_ANALYSIS_MAX_RETRIES", 2, minimum=0),
            model_root=_path("models", "root", "PDS_MODEL_ROOT", DEFAULT_MODEL_ROOT),
            localization_provider=_value("analysis", "localization_provider", "PDS_LOCALIZATION_PROVIDER", "manual_slice_range_v1"),
            segmentation_provider=_value("analysis", "segmentation_provider", "PDS_SEGMENTATION_PROVIDER", "nnunet_prostate_zones_v1"),
            alignment_provider=_value("analysis", "alignment_provider", "PDS_ALIGNMENT_PROVIDER", CENTROID_ALIGNMENT_PROVIDER),
            prediction_provider=_value("analysis", "prediction_provider", "PDS_PREDICTION_PROVIDER", "pet_radiomics_gbdt_v1"),
        )
        if production and not settings.cookie_secure:
            raise RuntimeError("生产环境必须启用 Secure Cookie")
        if production and not settings.database_url.startswith("mysql+pymysql://"):
            raise RuntimeError("生产环境请配置 MySQL 数据库")
        if not isinstance(settings.redis_url, str) or not settings.redis_url.startswith(("redis://", "rediss://")):
            raise RuntimeError("Redis 地址必须以 redis:// 或 rediss:// 开头")
        return settings
