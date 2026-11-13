from datetime import datetime, timezone
from sqlalchemy.orm import DeclarativeBase

def now():
    """Naive UTC for the shared MySQL DATETIME columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

class Base(DeclarativeBase):
    pass
