"""Database sessions owned by background workers, never by HTTP requests."""
from app.core.config import Settings
from app.core.database import create_database

_settings: Settings | None = None
_engines: dict[str, tuple] = {}


def configure(settings: Settings):
    global _settings
    _settings = settings


def settings() -> Settings:
    return _settings or Settings.from_env()


def session():
    url = settings().database_url
    if url not in _engines:
        _engines[url] = create_database(url)
    return _engines[url][1]()


def dispose():
    for engine, _ in _engines.values():
        engine.dispose()
    _engines.clear()
