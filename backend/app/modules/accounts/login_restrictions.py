"""Short account lockouts shared by login, password checks and administrator UI."""
from datetime import timedelta
from math import ceil

from sqlalchemy import delete, select

from app.core.security import utc
from app.models import LoginAttempt, now

LOCKOUT_SECONDS = 60
ACCOUNT_FAILURE_LIMIT = 5
IP_FAILURE_LIMIT = 30


def account_restriction(db, username: str, *, at=None) -> dict:
    at = utc(at or now())
    # The five failures can span one minute; their one-minute lock can extend
    # beyond that window. Looking back two windows preserves the full lock.
    attempts = list(db.scalars(select(LoginAttempt.created_at).where(
        LoginAttempt.username == username,
        LoginAttempt.created_at > at - timedelta(seconds=2 * LOCKOUT_SECONDS),
    ).order_by(LoginAttempt.created_at.desc(), LoginAttempt.id.desc()).limit(ACCOUNT_FAILURE_LIMIT)))
    times = [utc(value) for value in attempts]
    locked_until = None
    if len(times) == ACCOUNT_FAILURE_LIMIT and (times[0] - times[-1]).total_seconds() <= LOCKOUT_SECONDS:
        deadline = times[0] + timedelta(seconds=LOCKOUT_SECONDS)
        if deadline > at:
            locked_until = deadline
    return {
        'login_locked_until': locked_until,
        'login_retry_after': max(0, ceil((locked_until - at).total_seconds())) if locked_until else 0,
        'failed_login_attempts': sum(value > at - timedelta(seconds=LOCKOUT_SECONDS) for value in times),
    }


def ip_retry_after(db, ip: str, *, at=None) -> int:
    at = utc(at or now())
    times = list(db.scalars(select(LoginAttempt.created_at).where(
        LoginAttempt.ip_address == ip, LoginAttempt.created_at > at - timedelta(seconds=LOCKOUT_SECONDS),
    ).order_by(LoginAttempt.created_at.desc(), LoginAttempt.id.desc()).limit(IP_FAILURE_LIMIT)))
    return max(1, ceil((utc(times[-1]) + timedelta(seconds=LOCKOUT_SECONDS) - at).total_seconds())) if len(times) == IP_FAILURE_LIMIT else 0


def clear_account_failures(db, username: str) -> int:
    return db.execute(delete(LoginAttempt).where(LoginAttempt.username == username)).rowcount


def restriction_headers(seconds: int, code='account_locked') -> dict[str, str]:
    return {'Retry-After': str(seconds), 'X-Auth-Error': code}
