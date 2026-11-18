import secrets
from datetime import timedelta
from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from fastapi import Response
from sqlalchemy import delete
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession
from app.models import LoginAttempt
from app.models import Session
from app.models import User
from app.models import now
from app.modules.accounts.schemas import LoginInput
from app.modules.accounts.schemas import PasswordInput
from app.modules.accounts.schemas import ProfileInput
from app.modules.accounts.schemas import UserOutput
from app.core.security import COOKIE
from app.core.security import DUMMY_HASH
from app.core.security import audit
from app.core.security import current_user
from app.core.security import db_session
from app.core.security import hash_password
from app.core.security import token_hash
from app.core.security import verify_password
from app.core.security import revoke_sessions
from .login_restrictions import account_restriction, clear_account_failures, ip_retry_after, restriction_headers

router = APIRouter(prefix="/auth", tags=["身份认证"])


def identity(request: Request, user: User, session: Session):
    return {"user": UserOutput.model_validate(user), "csrf_token": session.csrf_token, "expires_at": session.expires_at, "idle_minutes": request.app.state.settings.idle_minutes}


@router.post("/login")
def login(payload: LoginInput, request: Request, response: Response, db: DBSession = Depends(db_session)):
    ip = request.client.host if request.client else "unknown"
    restriction = account_restriction(db, payload.username)
    if restriction['login_retry_after']:
        seconds = restriction['login_retry_after']
        raise HTTPException(429, f'账号暂时锁定，请 {seconds} 秒后重试，或联系管理员解除限制', headers=restriction_headers(seconds))
    user = db.scalar(select(User).where(User.username == payload.username))
    valid = verify_password(payload.password, user.password_hash if user else DUMMY_HASH)
    if not user or not valid:
        # Shared hospital/NAT addresses must not reject a correct password for
        # an unlocked account merely because other accounts mistyped theirs.
        retry = ip_retry_after(db, ip)
        if retry:
            raise HTTPException(429, f'当前网络登录尝试过多，请 {retry} 秒后重试', headers=restriction_headers(retry, 'network_limited'))
        db.add(LoginAttempt(username=payload.username, ip_address=ip, created_at=now()))
        audit(db, request, None, "登录失败", payload.username, "账号或密码校验失败")
        db.commit()
        restriction = account_restriction(db, payload.username)
        if restriction['login_retry_after']:
            seconds = restriction['login_retry_after']
            raise HTTPException(429, f'连续校验失败，账号已锁定 {seconds} 秒，可联系管理员解除限制', headers=restriction_headers(seconds))
        raise HTTPException(401, '账号或密码错误，请核对账号和密码', headers={'X-Auth-Error': 'invalid_credentials'})
    if not user.active:
        raise HTTPException(403, '账号已停用，请联系管理员启用', headers={'X-Auth-Error': 'account_disabled'})
    # 同一账号的并发登录串行化；检查密码后再持锁，避免散列计算长期占锁。
    verified_hash = user.password_hash
    user = db.scalar(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True))
    if not user or not user.active or user.password_hash != verified_hash:
        raise HTTPException(401, "账号状态已变化，请重新登录")
    revoke_sessions(db, user.id)
    old_token = request.cookies.get(COOKIE)
    if old_token:
        db.execute(delete(Session).where(Session.token_hash == token_hash(old_token)))
    db.execute(delete(Session).where(Session.expires_at <= now()))
    clear_account_failures(db, payload.username)
    db.execute(delete(LoginAttempt).where(LoginAttempt.created_at < now() - timedelta(minutes=2)))
    token = secrets.token_urlsafe(48)
    settings = request.app.state.settings
    session = Session(token_hash=token_hash(token), user_id=user.id, csrf_token=secrets.token_hex(32), expires_at=now() + timedelta(hours=settings.absolute_hours))
    user.last_login_at = now()
    db.add(session)
    audit(db, request, user, "登录", user.username)
    db.commit()
    response.set_cookie(COOKIE, token, httponly=True, secure=settings.cookie_secure, samesite="strict", max_age=settings.absolute_hours * 3600, path="/api")
    return identity(request, user, session)


@router.get("/me")
def me(request: Request, user: User = Depends(current_user)):
    return identity(request, user, request.state.session)


@router.post("/activity", status_code=204)
def activity(_user: User = Depends(current_user)):
    """Real browser input refreshes the existing idle deadline, never absolute expiry."""
    return None


@router.patch("/profile", response_model=UserOutput)
def update_profile(payload: ProfileInput, request: Request, user: User = Depends(current_user), db: DBSession = Depends(db_session)):
    for key, value in payload.model_dump().items():
        setattr(user, key, value)
    audit(db, request, user, "修改账号资料", user.username, "更新姓名、科室和医疗机构")
    db.commit()
    return user


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, user: User = Depends(current_user), db: DBSession = Depends(db_session)):
    db.delete(request.state.session)
    audit(db, request, user, "退出登录", user.username)
    db.commit()
    response.delete_cookie(COOKIE, path="/api", secure=request.app.state.settings.cookie_secure, httponly=True, samesite="strict")


@router.post("/password", status_code=204)
def change_password(payload: PasswordInput, request: Request, response: Response, user: User = Depends(current_user), db: DBSession = Depends(db_session)):
    restriction = account_restriction(db, user.username)
    if restriction['login_retry_after']:
        seconds = restriction['login_retry_after']
        raise HTTPException(429, f'密码校验暂时锁定，请 {seconds} 秒后重试，或联系管理员解除限制', headers=restriction_headers(seconds))
    if not verify_password(payload.old_password, user.password_hash):
        db.add(LoginAttempt(username=user.username, ip_address=request.client.host if request.client else "unknown", created_at=now()))
        db.commit()
        restriction = account_restriction(db, user.username)
        if restriction['login_retry_after']:
            seconds = restriction['login_retry_after']
            raise HTTPException(429, f'密码校验失败次数过多，请 {seconds} 秒后重试', headers=restriction_headers(seconds))
        raise HTTPException(400, '当前密码不正确', headers={'X-Auth-Error': 'invalid_credentials'})
    if verify_password(payload.new_password, user.password_hash):
        raise HTTPException(400, "新密码不能与当前密码相同")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    clear_account_failures(db, user.username)
    revoke_sessions(db, user.id)
    audit(db, request, user, "修改密码", user.username, "已注销全部会话")
    db.commit()
    response.delete_cookie(COOKIE, path="/api", secure=request.app.state.settings.cookie_secure, httponly=True, samesite="strict")
