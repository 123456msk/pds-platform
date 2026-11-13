from app.core.task_runtime import session
from app.models import ImportJob, Examination, Patient, now
from app.celery_app import celery
from . import importing, parsing

@celery.task(bind=True, name="pds.run_imaging_import")
def run_imaging_import(self, job_id: int):
    """后台解析已落盘暂存的影像文件，把结果写入数据库。

    upload 接口只负责落盘 + 建 job(queued) + 投递本任务，解析耗时在此异步完成，
    避免大文件上传时阻塞请求。幂等：终态 job 被重复投递时直接返回。
    """

    with session() as db:
        job = db.get(ImportJob, job_id)
        if job is None:
            return {"job_id": job_id, "status": "missing"}
        if job.status in {"ready", "failed"}:
            return {"job_id": job_id, "status": job.status, "skipped": True}

        exam = db.get(Examination, job.examination_id)
        patient = db.get(Patient, job.patient_id)
        if exam is None or patient is None:
            job.status, job.error, job.finished_at = "failed", "检查或患者不存在", now()
            db.commit()
            return {"job_id": job_id, "status": "failed"}

        # 重建暂存目录路径（与 upload 接口落盘时一致）
        from app.core import storage

        staging = storage.exam_dir("v01", patient.id, exam.id) / ".staging" / job.job_no
        if not staging.exists():
            job.status, job.error, job.finished_at = "failed", "暂存目录不存在", now()
            db.commit()
            return {"job_id": job_id, "status": "failed"}

        # 同时兼容旧版平铺暂存目录；新版为每个上传保留独立子目录及原始文件名。
        saved_paths = sorted([p for p in staging.iterdir() if p.is_file()] + [p for p in staging.glob("uploads/*/*") if p.is_file()])
        if not saved_paths:
            job.status, job.error, job.finished_at = "failed", "未收到有效文件", now()
            db.commit()
            return {"job_id": job_id, "status": "failed"}

        job.status = "parsing"
        job.total_files = len(saved_paths)
        db.commit()

        try:
            parsed = importing.parse_uploads(saved_paths, staging, job.modality, patient, exam, db)
            importing.complete_import(db, job, exam, parsed)
            # 清理暂存目录
            try:
                importing.cleanup_staging(staging)
            except Exception:
                pass
            return {"job_id": job_id, "status": job.status, "series_count": len(parsed)}
        except parsing.ParseError as error:
            db.rollback()
            job = db.get(ImportJob, job_id)
            job.status, job.error, job.finished_at = "failed", str(error), now()
            db.commit()
            return {"job_id": job_id, "status": "failed", "error": str(error)}
        except Exception as error:  # noqa: BLE001
            import traceback

            db.rollback()
            job = db.get(ImportJob, job_id)
            detail = f"解析失败：{type(error).__name__}: {error}"[:480]
            job.status, job.error, job.finished_at = "failed", detail, now()
            db.commit()
            traceback.print_exc()
            return {"job_id": job_id, "status": "failed", "error": detail}
        finally:
            importing.cleanup_staging(staging)


def dispatch_imaging_import(job_id: int):
    """投递影像解析任务到 analysis 队列。"""
    return run_imaging_import.apply_async(args=[job_id], queue="imaging")


