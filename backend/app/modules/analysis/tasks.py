"""Celery lifecycle, leases and persistence for the real analysis pipeline."""
import logging
import os
import shutil
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from celery.exceptions import SoftTimeLimitExceeded
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from app.celery_app import celery
from app.core import storage, task_runtime
from app.models import AnalysisJob, Examination, Report, now
from . import providers
from .artifacts import (
    artifact_index,
    write_json,
)
from .contracts import AnalysisCanceled, AnalysisError
from .pipeline import run_phase
from .service import input_readiness, materialize

logger = logging.getLogger(__name__)
TERMINAL = {'succeeded', 'failed', 'canceled', 'deleted'}


def _owned_job(db, job_id, token):
    job = db.scalar(select(AnalysisJob).where(AnalysisJob.id == job_id).with_for_update().execution_options(populate_existing=True))
    if job is None or job.status != 'running' or job.run_token != token:
        raise AnalysisCanceled('任务已取消或执行权已转移')
    return job


def _guard(job_id, token, timeout):
    started, last_check = time.monotonic(), [-1.0]

    def check():
        elapsed = time.monotonic() - started
        if elapsed > timeout:
            raise AnalysisError('分析任务超过时限')
        if elapsed - last_check[0] < 0.5:
            return
        with task_runtime.session() as db:
            job = _owned_job(db, job_id, token)
            job.lease_expires_at = now() + timedelta(seconds=90)
            db.commit()
        last_check[0] = elapsed
    return check


def _progress(job_id, token, stage, execution):
    with task_runtime.session() as db:
        job = _owned_job(db, job_id, token)
        job.progress = 0
        job.stage = stage
        job.result = {**(job.result or {}), 'execution': execution}
        job.lease_expires_at = now() + timedelta(seconds=90)
        db.commit()


def _publish(workspace: Path, destination: Path, checkpoint):
    """Publish a stage attempt from the temporary workspace, all at once."""
    if destination.exists():
        raise AnalysisError('分析输出目录已存在，拒绝覆盖历史产物')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.pending-', dir=destination.parent) as temporary:
        pending = Path(temporary) / 'attempt'
        shutil.copytree(workspace, pending, ignore=shutil.ignore_patterns('.*'))
        checkpoint()
        pending.rename(destination)


def _publish_inputs(job_root: Path, source: Path, checkpoint):
    """Move materialized run inputs from the workspace into the shared job input dir."""
    target = job_root / 'input'
    if not source.is_dir():
        return
    if not target.exists():
        checkpoint()
        source.rename(target)
    else:
        # A later phase: the exact bytes are already there, drop the duplicate.
        shutil.rmtree(source)


def _parent_result(parent, job_root):
    output = storage.absolute_path(parent.volume_id, parent.output_path)
    if output == job_root.resolve():
        return dict(parent.result)
    if not output.is_relative_to(job_root.resolve()):
        raise AnalysisError('上一步的结果目录与本次分析不一致，请重新执行上一步')
    prefix = output.relative_to(job_root.resolve()).as_posix()
    paths = {item['path'] for item in parent.result.get('artifacts', [])}

    def rebase(value):
        if isinstance(value, str):
            return f'{prefix}/{value}' if value in paths else value
        if isinstance(value, dict):
            return {key: rebase(item) for key, item in value.items()}
        if isinstance(value, list):
            return [rebase(item) for item in value]
        return value

    return rebase(parent.result)


def _run(job_id, celery_id):
    settings = task_runtime.settings()
    token = uuid4().hex
    with task_runtime.session() as db:
        job = db.scalar(select(AnalysisJob).where(AnalysisJob.id == job_id).with_for_update())
        if job is None:
            return {'job_id': job_id, 'status': 'missing'}
        if job.status in TERMINAL or job.status == 'running' and job.lease_expires_at and job.lease_expires_at > now():
            return {'job_id': job_id, 'status': job.status, 'skipped': True}
        exam = db.get(Examination, job.examination_id)
        if exam is None:
            raise AnalysisError('分析所属检查已不存在')
        phase = (job.input_snapshot or {}).get('phase')
        if phase not in ('segmentation', 'alignment', 'prediction'):
            raise AnalysisError('旧版分析任务不再执行，请使用分步分析重新提交')
        snapshot, identity = dict(job.input_snapshot), dict(job.provider_snapshot)
        volume_id = job.volume_id
        # 一次流程一个 JOB：run_dir 是磁盘共享目录名，由 workflow 分配并沿
        # parent 链继承。旧任务没有该字段时回退到自己的 job_no（各自 attempt 根）。
        run_dir = snapshot.get('run_dir') or job.job_no
        job_root = storage.exam_dir(job.volume_id, exam.patient_id, exam.id, exam.exam_date) / 'analysis' / run_dir
        stage_attempt = f'attempt-{job.attempts + 1}-{job.id}-{token[:8]}'
        staging = job_root / f'.input-staging-{token}'
        destination = job_root / phase / stage_attempt
        job.attempts += 1
        job.status, job.run_token, job.stage = 'running', token, '校验输入与算法版本'
        job.started_at = job.started_at or now()
        job.celery_task_id = celery_id or job.celery_task_id
        job.lease_expires_at = now() + timedelta(seconds=90)
        db.commit()
    checkpoint = _guard(job_id, token, settings.analysis_soft_time_limit)
    from .execution import ExecutionTrace
    trace = ExecutionTrace(phase)
    def progress(stage):
        _progress(job_id, token, stage, trace.update(stage))
    native_temp = os.getenv('PDS_NATIVE_TEMP') or None
    with tempfile.TemporaryDirectory(prefix='pds-analysis-', dir=native_temp) as directory:
        root = Path(directory)
        try:
            if not str(root).isascii():
                raise AnalysisError('PDS_NATIVE_TEMP 需配置为可写的英文目录')
            # Submission and execution are separate transactions. Recheck after
            # claiming the job, before reading/copying inputs or loading models.
            with task_runtime.session() as db:
                exam = db.scalar(select(Examination).where(Examination.id == job.examination_id).with_for_update())
                if exam is None:
                    raise AnalysisError('分析所属检查已不存在')
                readiness = input_readiness(db, exam.id)
                if not readiness['analysis_enabled']:
                    raise AnalysisError('；'.join(readiness['problems']))
                if snapshot.get('workflow_revision') != (exam.workflow or {}).get('revision', 0):
                    raise AnalysisError('影像核查状态已变化，请重新提交分析')
            previous = None
            progress('校验上一步结果与准备输入')
            if snapshot.get('parent_job_id'):
                with task_runtime.session() as db:
                    parent = db.get(AnalysisJob, snapshot['parent_job_id'])
                    if (parent is None or parent.examination_id != job.examination_id or parent.status != 'succeeded'
                            or (snapshot.get('parent_mask_revision') or '') != (parent.result.get('revision') or {}).get('id', '')):
                        raise AnalysisError('上一步结果未完成或版本已变更，请重新提交')
                    if parent.result.get('review_status') != 'confirmed':
                        from .confirmation import validate_for_confirmation
                        try:
                            validate_for_confirmation(parent)
                        except HTTPException as error:
                            raise AnalysisError(str(error.detail)) from error
                    previous = _parent_result(parent, job_root)
            # 该流程的共享输入先写入 JOB 根的暂存目录，成功后转为 input/。
            context = materialize(snapshot, root, job_root, settings.model_root, checkpoint, settings.analysis_soft_time_limit,
                                  input_staging=staging)
            context.progress = progress
            progress('校验模型版本')
            stages = [phase]
            if phase == 'segmentation':
                stages.insert(0, 'localization')
                if providers.CT_SEGMENTATION in identity:
                    stages.append(providers.CT_SEGMENTATION)
            resolved = providers.resolve_snapshot(settings, identity, stages)
            context.model_identity = identity.get(phase, {}).get('artifacts', {})
            if phase == 'alignment':
                context.request['alignment_provider_id'] = identity[phase]['id']
            # 单 JOB 模型：context.job_root 已设，产物相对路径以 JOB 根为基准。
            result = run_phase(context, resolved, phase, previous, stage_rel=f'{phase}/{stage_attempt}')
            if phase == 'segmentation':
                metadata = result['segmentation'].get('metadata', {})
                trace.device = metadata.get('device', 'pending')
                trace.device_name = metadata.get('device_name', '')
            checkpoint()
            progress('保存结果文件')
            _publish_inputs(job_root, staging, checkpoint)
            _publish(root, destination, checkpoint)
            result['execution'] = trace.snapshot(finished=True)
            with task_runtime.session() as db:
                job = _owned_job(db, job_id, token)
                report = None
                if 'prediction' in result:
                    probability = result['prediction']['malignant_probability'] * 100
                    report = db.scalar(select(Report).where(Report.job_id == job.id))
                    if report is None:
                        report = Report(job_id=job.id, patient_id=job.patient_id, examination_id=job.examination_id,
                            status='draft', risk_level='unknown', summary=f'模型估计恶性概率 {probability:.2f}%。',
                            findings=[], revision=(exam.workflow or {}).get('report_reset', {}).get('revision', 0), created_by=job.created_by)
                        db.add(report)
                        db.flush()
                job.status, job.progress, job.error = 'succeeded', 100, ''
                job.stage = '已完成'
                job.finished_at, job.lease_expires_at = now(), None
                job.result = result
                # output_path 指向 JOB 根：input/ 与三阶段产物共用一个基准目录。
                job.output_path = storage.relative_path(volume_id, job_root)
                report_id = report.id if report else None
                db.commit()
            try:
                write_json(job_root / 'manifest.json', result)
            except (OSError, ValueError):
                # The committed job result is the source of truth. A summary
                # export failure cannot invalidate an already published attempt.
                logger.warning('Could not update analysis manifest for job %s', job_id, exc_info=True)
            return {'job_id': job_id, 'status': 'succeeded', 'report_id': report_id}
        except AnalysisCanceled:
            storage.remove_tree(destination)
            return {'job_id': job_id, 'status': 'canceled'}
        except OperationalError:
            raise
        except (Exception, SoftTimeLimitExceeded) as error:
            logger.exception('Analysis job %s failed', job_id)
            failure = job_root / phase / (stage_attempt + '-failed')
            logs = (list(root.glob('results/*.log')) + list(root.glob('segmentation/t2w/*.log'))
                + list(root.glob('results/diagnostics.json')) + list(root.glob('alignment/diagnostics.json')))
            if logs:
                failure.mkdir(parents=True, exist_ok=False)
                for log in logs:
                    target = failure / log.relative_to(root)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(log, target)
            with task_runtime.session() as db:
                try:
                    job = _owned_job(db, job_id, token)
                except AnalysisCanceled:
                    return {'job_id': job_id, 'status': 'canceled'}
                job.status, job.stage, job.error = 'failed', '分析失败', str(error)[:480]
                job.finished_at, job.lease_expires_at = now(), None
                if logs:
                    job.output_path = storage.relative_path(volume_id, failure)
                    job.result = {'phase': phase, 'artifacts': artifact_index(failure)}
                job.result = {**(job.result or {}), 'execution': trace.snapshot(finished=True)}
                db.commit()
            return {'job_id': job_id, 'status': 'failed'}
        finally:
            storage.remove_tree(staging)


@celery.task(bind=True, name='pds.run_analysis')
def run_analysis(self, job_id: int):
    try:
        return _run(job_id, self.request.id)
    except OperationalError as error:
        # A redelivery after the lease expires can safely reclaim a crashed job.
        raise self.retry(exc=error, countdown=95, max_retries=task_runtime.settings().analysis_max_retries)


def dispatch(job_id: int):
    return run_analysis.apply_async(args=[job_id], queue='analysis')
