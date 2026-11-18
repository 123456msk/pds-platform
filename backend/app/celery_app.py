"""Celery 应用：Redis 作为 broker，任务状态以数据库为唯一事实来源。"""
from celery import Celery
from .core.config import Settings

settings = Settings.from_env()

celery = Celery("pds", broker=settings.redis_url, include=["app.modules.analysis.tasks", "app.modules.imaging.tasks", "app.modules.analysis.hotspots"])
celery.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # 进度与结果都落库，broker 里不保存返回值，避免 Redis 无限增长。
    task_ignore_result=True,
    # Worker 崩溃时任务回到队列，而不是静默丢失。
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=200,
    broker_connection_retry_on_startup=True,
    broker_transport_options={"visibility_timeout": settings.analysis_soft_time_limit + 120},
    task_soft_time_limit=settings.analysis_soft_time_limit,
    task_time_limit=settings.analysis_soft_time_limit + 60,
    task_default_queue="analysis",
    task_routes={"pds.run_imaging_import": {"queue": "imaging"}, "pds.run_analysis": {"queue": "analysis"}},
)


def configure(settings: Settings):
    """让 Web 进程与 Worker 使用同一套连接参数（测试时也走这里）。"""
    celery.conf.broker_url = settings.redis_url
    celery.conf.task_soft_time_limit = settings.analysis_soft_time_limit
    celery.conf.task_time_limit = settings.analysis_soft_time_limit + 60
    celery.conf.broker_transport_options = {"visibility_timeout": settings.analysis_soft_time_limit + 120}
