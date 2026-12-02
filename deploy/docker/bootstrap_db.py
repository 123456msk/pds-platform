"""Initialize an empty PDS database and create its first administrator."""

import argparse
import secrets

from sqlalchemy import inspect, select

from app.core.config import Settings
from app.core.database import create_database
from app.models import Base, User
from app.modules.accounts.doctors import new_doctor
from app.modules.accounts.schemas import DoctorInput


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="admin")
    parser.add_argument("--name", default="PDS 管理员")
    args = parser.parse_args()
    password = secrets.token_urlsafe(24)
    payload = DoctorInput(username=args.username, display_name=args.name, department="系统管理",
                          temporary_password=password)
    engine, sessions = create_database(Settings.from_env().database_url)
    try:
        existing = set(inspect(engine).get_table_names())
        expected = set(Base.metadata.tables)
        if existing and existing != expected:
            raise SystemExit("数据库已包含其他或不完整的表。请核对数据库，已有库应按迁移章节恢复。")
        if not existing:
            Base.metadata.create_all(engine)
        with sessions.begin() as db:
            if db.scalar(select(User.id).limit(1)) is not None:
                raise SystemExit("数据库已有账户，请使用原账户登录。")
            user = new_doctor(payload)
            user.roles = ["admin", "doctor"]
            db.add(user)
        print(f"初始账号：{user.username}\n临时密码：{password}\n首次登录后请修改密码。")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
