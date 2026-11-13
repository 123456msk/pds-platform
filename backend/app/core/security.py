import hashlib
import secrets
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Request
from sqlalchemy import delete, update
from sqlalchemy.orm import Session as DBSession
from app.models import AuditLog, Session, User, now

COOKIE = "pds_session"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1).hex()
    return f"scrypt${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, expected = stored.split("$")
        digest = hashlib.scrypt(password.encode(), salt=salt.encode(), n=16384, r=8, p=1).hex()
        return secrets.compare_digest(digest, expected)
    except (ValueError, TypeError):
        return False


DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def token_hash(token: str):
    return hashlib.sha256(token.encode()).hexdigest()


def utc(value: datetime):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def db_session(request: Request):
    with request.app.state.db() as db:
        yield db


def audit(db: DBSession, request: Request, user: User | None, action: str, target: str, detail: str = ""):
    db.add(AuditLog(actor_id=user.id if user else None, actor_name=user.display_name if user else "未登录用户", action=action, target=target, detail=detail, ip_address=request.client.host if request.client else "unknown"))


def revoke_sessions(db: DBSession, user_id: int):
    db.execute(delete(Session).where(Session.user_id == user_id))


def current_user(request: Request, db: DBSession = Depends(db_session)):
    token = request.cookies.get(COOKIE, "")
    session = db.get(Session, token_hash(token)) if token else None
    user = db.get(User, session.user_id) if session else None
    settings = request.app.state.settings
    expired = session and (utc(session.expires_at) <= utc(now()) or (utc(now()) - utc(session.last_seen_at)).total_seconds() >= settings.idle_minutes * 60)
    if not session or not user or not user.active or expired:
        if session:
            db.delete(session)
            db.commit()
        raise HTTPException(401, "会话已过期，请重新登录" if expired else "登录状态已失效，账号可能已在其他位置登录，请重新登录",
            headers={"X-Session-Reason": "expired" if expired else "invalidated"})
    # Cookie 由浏览器标签页共享；防止旧标签页用新账号 Cookie 发起业务操作。
    client_session = request.headers.get("X-CSRF-Token", "")
    if client_session and not secrets.compare_digest(client_session, session.csrf_token):
        raise HTTPException(401, "登录账号或会话已在其他标签页变更，请刷新页面", headers={"X-Session-Reason": "changed"})
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session.csrf_token):
            raise HTTPException(403, "请求校验失败，请刷新页面后重试")
    # Polling user identity does not keep an otherwise idle session alive.
    if request.url.path != "/api/auth/me":
        updated = db.execute(update(Session).where(Session.token_hash == session.token_hash).values(last_seen_at=now()))
        if not updated.rowcount:
            db.rollback()
            raise HTTPException(401, "登录状态已失效，请重新登录", headers={"X-Session-Reason": "invalidated"})
        db.commit()
    request.state.session = session
    if user.must_change_password and request.url.path not in {"/api/auth/me", "/api/auth/activity", "/api/auth/password", "/api/auth/logout"}:
        raise HTTPException(403, "请先修改初始密码")
    return user


def require_roles(*roles: str):
    def dependency(user: User = Depends(current_user)):
        if not set(user.roles).intersection(roles):
            raise HTTPException(403, "当前账号无权执行此操作")
        return user
    return dependency
