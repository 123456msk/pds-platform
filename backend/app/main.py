from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from .modules.accounts import api as auth, doctors
from .modules.patients import api as patients
from .modules.imaging import api as imaging
from .modules.analysis import api as analysis
from .modules.reports import api as reports
from .modules.reports import editor as report_editor
from .modules.model_registry import api as model_registry
from .modules.storage import api as storage
from .celery_app import configure as configure_celery
from .core.config import Settings
from .core.database import create_database
from .core import task_runtime


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    configure_celery(settings)
    task_runtime.configure(settings)
    engine, factory = create_database(settings.database_url)

    @asynccontextmanager
    async def lifespan(app):
        # The database schema and accounts come from the operator's SQL import.
        yield
        engine.dispose()

    app = FastAPI(title="PDS 多模态影像诊断平台", lifespan=lifespan, docs_url=None if settings.production else "/docs", redoc_url=None)
    app.state.settings = settings
    app.state.db = factory
    app.state.engine = engine

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and urlsplit(origin).netloc != request.headers.get("host")):
                return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc):
        messages = [str(error["msg"]).removeprefix("Value error, ") for error in exc.errors()]
        return JSONResponse({"detail": "；".join(messages)}, status_code=422)

    @app.get("/api/config")
    def config():
        return {"demo": settings.demo_mode, "idle_minutes": settings.idle_minutes}

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    app.include_router(auth.router, prefix="/api")
    app.include_router(patients.router, prefix="/api")
    from .modules.patients import dashboard, transfer
    app.include_router(dashboard.router, prefix="/api")
    app.include_router(transfer.router, prefix="/api")
    app.include_router(doctors.router, prefix="/api")
    app.include_router(storage.router, prefix="/api")
    app.include_router(analysis.router, prefix="/api")
    from .modules.analysis import workflow, preview, hotspots
    app.include_router(workflow.router, prefix="/api")
    app.include_router(preview.router, prefix="/api")
    app.include_router(hotspots.router, prefix="/api")
    from .modules.reading import api as reading
    app.include_router(reading.router, prefix="/api")
    app.include_router(reports.router, prefix="/api")
    app.include_router(report_editor.router, prefix="/api")
    app.include_router(model_registry.router, prefix="/api")
    app.include_router(imaging.router, prefix="/api")
    return app


app = create_app()


def run():
    import os
    import signal
    import subprocess
    import sys
    import uvicorn
    from .core.processes import stop_process

    # 直接运行本文件时，自动拉起 Celery Worker 子进程，后端只需这一条命令。
    # 用 `python -m uvicorn app.main:app` 启动时不会拉起，Worker 仍需单独运行。
    workers = []
    try:
        if os.getenv("PDS_SKIP_WORKER", "").lower() not in {"1", "true"}:
            for queue in ["imaging", "analysis"]:
                args = [sys.executable, "-B", "-m", "celery", "-A", "app.celery_app", "worker", "--loglevel=info", f"--queues={queue}", f"--hostname={queue}@%h", "--concurrency=1"]
                if os.name == "nt":
                    args += ["--pool=solo"]
                worker = subprocess.Popen(args, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    start_new_session=os.name != 'nt')
                workers.append(worker)
                print(f"[启动] {queue} Worker PID {worker.pid}，与 API 使用同一 Python 环境。")
        uvicorn.run(app, host="127.0.0.1", port=8200, reload=False)
    except KeyboardInterrupt:
        pass
    finally:
        # A second Ctrl+C must not interrupt cleanup between the two workers.
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        failed = []
        try:
            for worker in reversed(workers):
                try:
                    stop_process(worker)
                    print(f"[停止] Worker PID {worker.pid} 及其子进程已结束。")
                except Exception as error:
                    failed.append(worker.pid)
                    print(f"[停止失败] Worker PID {worker.pid}：{error}", file=sys.stderr)
        finally:
            signal.signal(signal.SIGINT, previous)
        if failed:
            raise RuntimeError(f"部分后台进程未能停止，PID：{failed}")


if __name__ == "__main__":
    run()


