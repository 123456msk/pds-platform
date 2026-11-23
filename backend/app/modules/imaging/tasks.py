from time import perf_counter, time

from celery.utils.log import get_task_logger

from app.core.task_runtime import session
from app.models import ImportJob, Examination, Patient, now
from app.celery_app import celery
from . import importing, parsing

logger = get_task_logger(__name__)

@celery.task(bind=True, name="pds.run_imaging_import")
def run_imaging_import(self, job_id: int):
    """后台解析已落盘暂存的影像文件，把结果写入数据库。

    upload 接口只负责落盘 + 建 job(queued) + 投递本任务，解析耗时在此异步完成，
    避免大文件上传时阻塞请求。幂等：终态 job 被重复投递时直接返回。
    """

    worker_entered = time()
    timing = importing.ImportTiming()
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

        modality = job.modality
        status = "failed"
        series_count = 0
        try:
            parsed = importing.parse_uploads(saved_paths, staging, modality, patient, exam, db, timing=timing)
            importing.complete_import(db, job, exam, parsed, timing=timing)
            status, series_count = job.status, len(parsed)
            return {"job_id": job_id, "status": status, "series_count": series_count}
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
            try:
                with timing.measure("staging_cleanup"):
                    importing.cleanup_staging(staging)
            except Exception as error:
                logger.warning("imaging_import_cleanup_failed error_type=%s", type(error).__name__)
            queued_at = (self.request.headers or {}).get("pds_queued_at")
            queue_seconds = round(max(0.0, worker_entered - queued_at), 3) if isinstance(queued_at, (int, float)) else None
            logger.info(
                "imaging_import_timing modality=%s status=%s uploads=%d dicom_files=%d series=%d "
                "zip_uncompressed_bytes=%d queue_seconds=%s worker_seconds=%.3f stage_seconds=%s",
                modality, status, len(saved_paths), timing.dicom_files, series_count,
                timing.zip_uncompressed_bytes, queue_seconds, perf_counter() - timing.started, timing.stage_seconds(),
            )


def dispatch_imaging_import(job_id: int):
    """投递影像解析任务到 imaging 队列。"""
    return run_imaging_import.apply_async(args=[job_id], queue="imaging", headers={"pds_queued_at": time()})


