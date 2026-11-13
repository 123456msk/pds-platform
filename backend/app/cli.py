"""Explicit account provisioning; passwords are read interactively."""
import argparse
import getpass
import re
from datetime import timedelta
from sqlalchemy import select
from .core.config import Settings
from .core.database import create_database
from app.models import AppSetting, Base, Case, ModelVersion, User, now
from app.modules.accounts.schemas import password_policy
from .core.security import hash_password

def main():
    parser = argparse.ArgumentParser(description="PDS 账号初始化")
    parser.add_argument("command", choices=["create-user"])
    parser.add_argument("--username")
    parser.add_argument("--name")
    parser.add_argument("--role", choices=["doctor", "admin"], default="doctor")
    parser.add_argument("--if-empty", action="store_true", help="数据库已有账号时跳过初始化，不视为错误")
    args = parser.parse_args()
    settings = Settings.from_env()
    engine, factory = create_database(settings.database_url)
    if not settings.production:
        Base.metadata.create_all(engine)
    with factory() as db:
        if not args.username or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{2,31}", args.username):
            parser.error("请指定 --username，3–32 位，以字母开头")
        if not args.name or not args.name.strip() or len(args.name) > 50:
            parser.error("请指定 --name，1–50 字")
        password = getpass.getpass("初始密码：")
        password_policy(password)
        if password != getpass.getpass("确认初始密码："):
            parser.error("两次密码不一致")
        username = args.username.lower()
        if db.scalar(select(User).where(User.username == username)):
            parser.error("账号已存在")
        db.add(User(username=username, display_name=args.name.strip(), department="泌尿外科", roles=[args.role], password_hash=hash_password(password), must_change_password=True))
        db.commit()
        print("账号已创建，首次登录必须修改初始密码。")
    engine.dispose()


if __name__ == "__main__":
    main()
