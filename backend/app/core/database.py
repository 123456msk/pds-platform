from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def create_database(url: str):
    """只支持 MySQL：开发、测试、生产统一方言，避免本地与线上行为漂移。"""
    if not url.startswith("mysql"):
        raise RuntimeError("数据库必须使用 MySQL（mysql+pymysql://）")
    engine = create_engine(url, pool_pre_ping=True, pool_recycle=3600)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)
