"""Disk-backed, owner-scoped case transfers. Existing records are never overwritten.

Native bundles preserve image bytes and historical results. Imported results need
local image review and a new execution before they can enter the current chain.
"""
from concurrent.futures import ThreadPoolExecutor
import csv
import gzip
from datetime import date, datetime
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import threading
from uuid import uuid4
import zipfile

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.routing import APIRoute
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import storage
from app.core.security import audit, db_session, require_roles
from app.core.uploads import ImagingMultipartParser, MultiPartException, UploadTooLarge
from app.models import AnalysisJob, AuditLog, Examination, ImagingFile, ImagingSeries, ImagingStudy, ImportJob, Patient, Report, User, now
from .schemas import ExaminationInput, PatientInput


class TransferUploadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        async def receive(request):
            if request.method != 'POST' or not request.url.path.endswith('/case-transfers/preview') or not request.headers.get('content-type', '').lower().startswith('multipart/form-data'):
                return await handler(request)
            try:
                form = await ImagingMultipartParser(request.headers, request.stream()).parse()
            except UploadTooLarge as error:
                raise HTTPException(413, error.message) from error
            except MultiPartException as error:
                raise HTTPException(400, error.message) from error
            request._form = form
            try:
                return await handler(request)
            finally:
                await form.close()
        return receive


router = APIRouter(prefix='/case-transfers', tags=['病例批量导入导出'], route_class=TransferUploadRoute)
clinical = require_roles('doctor', 'admin')
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='case-transfer')
_guard = threading.Lock()
_live = set()
FORMAT = 'pds-case-bundle'
MANIFEST = 'case-manifest.json'
CSV_FIELDS = ['patient_number', 'name', 'age', 'sex', 'exam_number', 'exam_date', 'modality', 'path', 'phone', 'notes']
MAX_MANIFEST = 16 * 1024 * 1024


def _root():
    root = storage.resolve_volume('v01').resolve() / '.case-transfers'
    root.mkdir(parents=True, exist_ok=True)
    return root


def _directory(task_id):
    if not re.fullmatch(r'[a-f0-9]{32}', task_id):
        raise HTTPException(404, '批量任务不存在')
    return _root() / task_id


def _write(task_id, value):
    target = _directory(task_id) / 'task.json'
    temporary = target.with_name(f'task-{uuid4().hex}.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, default=str), encoding='utf-8')
    temporary.replace(target)


def _read(task_id):
    try:
        return json.loads((_directory(task_id) / 'task.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise HTTPException(404, '批量任务不存在或已清理') from None


def _update(task_id, **changes):
    with _guard:
        task = _read(task_id)
        task.update(changes)
        _write(task_id, task)
        return task


def _process_alive(pid):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION only
        if not handle:
            return ctypes.get_last_error() != 87  # Unknown/access denied is conservatively alive.
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


def _owned(task_id, user):
    task = _read(task_id)
    if task['owner_id'] != user.id:
        raise HTTPException(404, '批量任务不存在')
    if task['status'] in {'queued', 'validating', 'running'} and task.get('worker_pid'):
        interrupted = task['worker_pid'] == os.getpid() and task_id not in _live
        if task['worker_pid'] != os.getpid():
            interrupted = not _process_alive(task['worker_pid'])
        if interrupted:
            task = _update(task_id, status='failed', error='后台进程已中断，可重试未完成的项目')
    return task


def _create(user, kind):
    task_id = uuid4().hex
    _directory(task_id).mkdir(exist_ok=False)
    value = dict(id=task_id, owner_id=user.id, kind=kind, status='uploading', progress=0,
        message='正在接收文件', created_at=now().isoformat(), rows=[], results=[], error='')
    _write(task_id, value)
    return value


def _public(task):
    return {key: task.get(key) for key in ('id', 'kind', 'status', 'progress', 'message', 'created_at', 'rows', 'results', 'error')}


def _submit(task_id, function, *args):
    with _guard:
        if task_id in _live:
            raise HTTPException(409, '任务正在执行，请稍候')
        _live.add(task_id)
        value = _read(task_id)
        value['worker_pid'] = os.getpid()
        value['status'] = 'queued'
        _write(task_id, value)
    def run():
        try:
            function(task_id, *args)
        except Exception as error:
            _update(task_id, status='failed', error=str(error)[:500], message='任务失败，可重试')
        finally:
            with _guard:
                _live.discard(task_id)
    try:
        _pool.submit(run)
    except Exception:
        with _guard:
            _live.discard(task_id)
        raise


def _member(name):
    # ZIP paths are data, never shell input or filesystem destinations verbatim.
    path = PurePosixPath(name)
    if '\\' in name or '\x00' in name or ':' in name or path.is_absolute() or any(part in {'', '.', '..'} for part in name.split('/')):
        raise ValueError('归档包含不安全路径')
    for part in path.parts:
        if re.search(r'[<>"|?*]', part) or part.endswith((' ', '.')) or re.match(r'(?i)^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', part):
            raise ValueError('归档包含本机不支持的文件名')
    return path


def _inventory(archive):
    members = archive.infolist()
    if len(members) > storage.MAX_ARCHIVE_MEMBERS:
        raise ValueError('归档文件数量超过上限')
    size, names, folded = 0, set(), set()
    for entry in members:
        if entry.is_dir():
            continue
        _member(entry.filename)
        if entry.filename.casefold() in folded or entry.flag_bits & 1 or (entry.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError('归档包含重复、加密或链接文件')
        names.add(entry.filename)
        folded.add(entry.filename.casefold())
        size += entry.file_size
        if size > storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise ValueError('归档展开大小超过上限')
        if entry.file_size > max(1024 * 1024, entry.compress_size * storage.MAX_ARCHIVE_COMPRESSION_RATIO):
            raise ValueError('归档压缩比超过上限')
    return names


def _json_member(archive, name):
    if archive.getinfo(name).file_size > MAX_MANIFEST:
        raise ValueError('病例清单过大')
    return json.loads(archive.read(name).decode('utf-8-sig'))


def _sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _row(model):
    return {column.name: getattr(model, column.name) for column in model.__table__.columns}


def _valid_patient(values):
    fields = {key: values.get(key, '') for key in ('patient_number', 'name', 'sex', 'phone', 'notes')}
    fields['sex'] = fields['sex'] or 'unknown'
    age = values.get('age')
    if isinstance(age, str):
        age = int(age) if age.strip() else None
    fields['age'] = age
    return PatientInput(**fields).model_dump()


def _native_plan(manifest, names):
    if manifest.get('format') != FORMAT or manifest.get('version') != 1 or not isinstance(manifest.get('patients'), list):
        raise ValueError('不支持的病例包版本')
    if not manifest['patients'] or len(manifest['patients']) > 1000:
        raise ValueError('每批需包含 1–1000 位患者')
    rows, used = [], set()
    for index, group in enumerate(manifest['patients']):
        error = ''
        try:
            patient = _valid_patient(group['patient'])
            number = patient['patient_number']
            if not number or number in used:
                raise ValueError('患者编号为空或在清单中重复')
            used.add(number)
            for exam in group.get('examinations', []):
                ExaminationInput(exam_date=exam['examination']['exam_date'], modalities=exam['examination'].get('modalities', []), notes=exam['examination'].get('notes', ''))
                registered = set()
                for asset in exam.get('assets', []):
                    if asset['member'] not in names or not re.fullmatch(r'[a-f0-9]{64}', asset.get('sha256', '')):
                        raise ValueError('影像文件缺失或校验清单不完整')
                    _member(asset['relative_path'])
                    _member(asset['member'])
                    identity = (asset['volume_id'], asset['relative_path'])
                    if identity in registered: raise ValueError('病例清单包含重复文件')
                    registered.add(identity)
                for source in exam.get('series', []):
                    for field in ('relative_path', 'nifti_path'):
                        if source.get(field) and (source.get('volume_id', 'v01'), source[field]) not in registered:
                            raise ValueError('原始影像或模型输入缺少文件，无法完整导入')
                for job in exam.get('jobs', []):
                    for artifact in (job.get('result') or {}).get('artifacts', []):
                        relative = f"{job.get('output_path', '').rstrip('/')}/{artifact['path']}"
                        if (job.get('volume_id', 'v01'), relative) not in registered:
                            raise ValueError('分析产物缺少文件，无法完整导入')
        except (ValueError, KeyError, TypeError) as exc:
            error = str(exc)[:300]
        values = group.get('patient') or {}
        rows.append(dict(index=index, patient_number=str(values.get('patient_number', '')), name=str(values.get('name', '')),
            examinations=len(group.get('examinations', [])), files=sum(len(e.get('assets', [])) for e in group.get('examinations', [])), error=error))
    return rows


def _csv_plan(content, names):
    reader = csv.DictReader(io.StringIO(content.lstrip('\ufeff')))
    if not {'patient_number', 'name', 'exam_number', 'exam_date'}.issubset(reader.fieldnames or []):
        raise ValueError('CSV 缺少必填列，请下载模板')
    groups, rows = {}, []
    for line, values in enumerate(reader, 2):
        if line > 10001:
            raise ValueError('每批清单最多 10000 行')
        number = values.get('patient_number', '').strip().upper()
        group = groups.setdefault(number, dict(patient=values, examinations={}, errors=[]))
        try:
            patient = _valid_patient(values)
            if not patient['patient_number']:
                raise ValueError('必须填写患者编号')
            for key in ('name', 'age', 'sex', 'phone'):
                if str(group['patient'].get(key, '')).strip() != str(values.get(key, '')).strip():
                    raise ValueError('同一患者的基本资料不一致')
            exam_no = values.get('exam_number', '').strip()
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,39}', exam_no):
                raise ValueError('检查编号需为 1–40 位字母、数字、点、下划线或短横线')
            exam_date = date.fromisoformat(values['exam_date'])
            exam = group['examinations'].setdefault(exam_no, dict(exam_number=exam_no, exam_date=exam_date.isoformat(), inputs=[]))
            if exam['exam_date'] != exam_date.isoformat():
                raise ValueError('同一检查编号的日期不一致')
            prefix, modality = values.get('path', '').strip().rstrip('/'), values.get('modality', '').strip().upper()
            if prefix:
                _member(prefix)
                if modality not in {'MRI', 'CT', 'PET'}:
                    raise ValueError('有影像时 modality 必须为 MRI、CT 或 PET')
                matched = sorted(name for name in names if name == prefix or name.startswith(prefix + '/'))
                if not matched:
                    raise ValueError(f'ZIP 中不存在路径 {prefix}')
                exam['inputs'].append(dict(modality=modality, members=matched))
        except (ValueError, KeyError, TypeError) as exc:
            group['errors'].append(f'第 {line} 行：{str(exc)[:180]}')
    result = []
    if not groups or len(groups) > 1000:
        raise ValueError('每批需包含 1–1000 位患者')
    for index, group in enumerate(groups.values()):
        group['examinations'] = list(group['examinations'].values())
        result.append(group)
        values = group['patient']
        rows.append(dict(index=index, patient_number=values.get('patient_number', '').strip().upper(), name=values.get('name', ''),
            examinations=len(group['examinations']), files=sum(len(i['members']) for e in group['examinations'] for i in e['inputs']), error='；'.join(group['errors'])[:400]))
    return result, rows


def _scan_csv_inputs(groups, rows, archive):
    """Inspect bounded headers and filter junk/wrong modalities before approval."""
    import pydicom
    from app.modules.imaging.parsing import classify_nifti_name
    for group, row in zip(groups, rows):
        skipped, seen = 0, set()
        if row['error']:
            continue
        for exam in group['examinations']:
            for source in exam['inputs']:
                valid = []
                for name in source['members']:
                    if name in seen:
                        row['error'] = '同一文件被多个清单路径重复匹配，请调整路径'
                        continue
                    seen.add(name)
                    try:
                        with archive.open(name) as handle:
                            if name.lower().endswith(('.nii', '.nii.gz')):
                                header = gzip.GzipFile(fileobj=handle).read(540) if name.lower().endswith('.gz') else handle.read(540)
                                if len(header) < 348: raise ValueError('无效 NIfTI')
                                sizes = (struct.unpack('<i', header[:4])[0], struct.unpack('>i', header[:4])[0])
                                if 348 not in sizes and 540 not in sizes: raise ValueError('无效 NIfTI')
                                detected, _ = classify_nifti_name(name, source['modality'])
                                tokens = set(re.split(r'[^a-z0-9]+', PurePosixPath(name).name.lower()))
                                if 'psma' in tokens: detected = 'PET'
                                elif tokens & {'mri', 'mr'}: detected = 'MRI'
                            else:
                                dataset = pydicom.dcmread(io.BytesIO(handle.read(256 * 1024)), stop_before_pixels=True, force=True)
                                if not dataset.get('SeriesInstanceUID') or not dataset.get('Rows') or not dataset.get('Columns'):
                                    raise ValueError('非 DICOM 影像')
                                detected = {'MR': 'MRI', 'CT': 'CT', 'PT': 'PET'}.get(str(dataset.get('Modality', '')), '')
                            if detected != source['modality']: raise ValueError('模态不符')
                        valid.append(name)
                    except Exception:
                        skipped += 1
                source['members'] = valid
                if not valid:
                    row['error'] = '某个清单路径内没有匹配模态的有效影像'
        row['files'] = sum(len(i['members']) for e in group['examinations'] for i in e['inputs'])
        row['notice'] = f'已过滤 {skipped} 个其他模态或无效文件' if skipped else ''


def _prepare(task_id, factory):
    task = _update(task_id, status='validating', message='正在核查清单、影像路径及重复编号', progress=5)
    directory = _directory(task_id)
    archive_path = directory / 'input.zip'
    with zipfile.ZipFile(archive_path) if archive_path.exists() else _EmptyArchive() as archive:
        names = _inventory(archive)
        if MANIFEST in names:
            plan = _json_member(archive, MANIFEST)
            rows = _native_plan(plan, names)
            kind = 'native'
        else:
            csv_path = directory / 'input.csv'
            if not csv_path.exists():
                raise ValueError('请选择 CSV 清单，或上传系统导出的完整病例包')
            plan, rows = _csv_plan(csv_path.read_text(encoding='utf-8-sig'), names)
            _scan_csv_inputs(plan, rows, archive)
            kind = 'csv'
        with factory() as db:
            existing = set(db.scalars(select(Patient.patient_number).where(Patient.patient_number.in_([r['patient_number'] for r in rows]))))
            for row in rows:
                if row['patient_number'] in existing:
                    row['error'] = '患者编号已存在；不会覆盖已有病例'
            groups = plan['patients'] if kind == 'native' else plan
            numbers = [e['examination']['exam_number'] if kind == 'native' else e['exam_number'] for g in groups for e in g.get('examinations', [])]
            existing_exams = set(db.scalars(select(Examination.exam_number).where(Examination.exam_number.in_(numbers))))
            for group, row in zip(groups, rows):
                group_numbers = [e['examination']['exam_number'] if kind == 'native' else e['exam_number'] for e in group.get('examinations', [])]
                if any(number in existing_exams for number in group_numbers):
                    row['error'] = '检查编号已存在；不会覆盖已有检查'
        (directory / 'plan.json').write_text(json.dumps(dict(kind=kind, data=plan), ensure_ascii=False, default=str), encoding='utf-8')
        _update(task_id, rows=rows, status='preview', progress=100, message='预检完成，请选择可导入的病例', error='')


class _EmptyArchive:
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def infolist(self): return []


def _extract_asset(archive, asset, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(asset['member']) as source, target.open('xb') as handle:
        shutil.copyfileobj(source, handle, 1024 * 1024)
    if _sha(target) != asset['sha256']:
        raise ValueError('影像文件校验失败，未导入该患者')


def _copy_fields(model, values, excluded=()):
    allowed = {column.name for column in model.__table__.columns} - set(excluded)
    result = {key: value for key, value in values.items() if key in allowed}
    for column in model.__table__.columns:
        value = result.get(column.name)
        if value and isinstance(value, str):
            if str(column.type).startswith('DATETIME'):
                result[column.name] = datetime.fromisoformat(value)
            elif str(column.type) == 'DATE':
                result[column.name] = date.fromisoformat(value)
    return result


def _remap_series_references(value, series):
    """Rebind operational series IDs; keep source IDs only as import provenance.

    A metadata-only bundle may intentionally omit its image series. Such IDs
    become None rather than accidentally referring to another local series.
    """
    if isinstance(value, list):
        return [_remap_series_references(item, series) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _remap_series_references(item, series) for key, item in value.items()}
    for key, old_id in value.items():
        if (key == 'series_id' or key.endswith('_series_id')) and not key.startswith('imported_from_') and old_id is not None:
            target = series.get(old_id) if type(old_id) is int else None
            result[f'imported_from_{key}'] = old_id
            result[key] = target.id if target else None
    return result


def _native_patient(db, group, archive, user_id, directories):
    patient = Patient(**_valid_patient(group['patient']), created_by=user_id)
    db.add(patient); db.flush()
    for record in group.get('examinations', []):
        values = record['examination']
        exam = Examination(**_copy_fields(Examination, values, ('id', 'patient_id', 'workflow', 'created_by', 'legacy_case_id')),
            patient_id=patient.id, workflow={'revision': 0, 'imported_history': True}, created_by=user_id)
        # Examination numbers are globally unique; collision is reported instead of overwriting.
        db.add(exam); db.flush()
        base = storage.exam_dir('v01', patient.id, exam.id, exam.exam_date)
        if base.exists():
            raise ValueError('目标检查目录已存在，未覆盖')
        base.mkdir(parents=True); directories.append(base)
        studies, series, jobs = {}, {}, {}
        for row in record.get('studies', []):
            value = ImagingStudy(**_copy_fields(ImagingStudy, row, ('id', 'patient_id', 'examination_id', 'volume_id')),
                patient_id=patient.id, examination_id=exam.id, volume_id='v01')
            db.add(value); db.flush(); studies[row['id']] = value.id
        for row in record.get('series', []):
            value = ImagingSeries(**_copy_fields(ImagingSeries, row, ('id', 'study_id', 'volume_id', 'review_status')),
                study_id=studies[row['study_id']], volume_id='v01', review_status='pending')
            db.add(value); db.flush(); series[row['id']] = value
        for row in record.get('jobs', []):
            snapshot = _remap_series_references(row.get('input_snapshot') or {}, series)
            snapshot['workflow_revision'] = -1
            snapshot['imported_from_job_id'] = row['id']
            snapshot['imported_from_job_no'] = row.get('job_no', '')
            snapshot['parent_job_id'] = None
            result = _remap_series_references(row.get('result') or {}, series)
            result.update(review_status='pending', imported_history=True)
            for key in ('confirmed_by', 'confirmed_at', 'edited_from_job_id', 'analysis_run_id'):
                result.pop(key, None)
            job = AnalysisJob(job_no=f'JOB-{now():%Y%m%d}-{uuid4().hex[:12].upper()}', patient_id=patient.id,
                examination_id=exam.id, model_version_id=None, created_by=user_id, input_snapshot=snapshot,
                result=result, provider_snapshot=row.get('provider_snapshot') or {}, modality=row.get('modality') or 'MRI',
                status='succeeded' if row.get('status') == 'succeeded' else 'failed', progress=100,
                stage='导入的历史结果，需本地重新核查', volume_id='v01',
                **{key: value for key, value in _copy_fields(AnalysisJob, row).items()
                   if key in {'created_at', 'started_at', 'finished_at', 'error', 'attempts'}})
            db.add(job); db.flush(); jobs[row['id']] = job
        mappings = {}
        for row in record.get('jobs', []):
            job = jobs[row['id']]
            incoming = row.get('result') or {}
            if incoming.get('edited_from_job_id') in jobs:
                job.result = {**job.result, 'edited_from_job_id': jobs[incoming['edited_from_job_id']].id}
            if incoming.get('analysis_run_id') in jobs:
                job.result = {**job.result, 'analysis_run_id': jobs[incoming['analysis_run_id']].id}
            if (row.get('input_snapshot') or {}).get('parent_job_id') in jobs:
                job.input_snapshot = {**job.input_snapshot, 'parent_job_id': jobs[row['input_snapshot']['parent_job_id']].id}
            if row.get('output_path'):
                destination = base / 'analysis' / job.job_no / 'revision-1'
                job.output_path = storage.relative_path('v01', destination)
                mappings[(row.get('volume_id', 'v01'), row['output_path'].rstrip('/') + '/')] = destination
        def destination(volume, relative):
            if not relative:
                return ''
            _member(relative)
            for (source_volume, prefix), target in mappings.items():
                if source_volume == volume and relative.startswith(prefix):
                    return storage.relative_path('v01', target / relative[len(prefix):])
            return storage.relative_path('v01', base / 'imported' / storage._component(volume) / relative)
        for asset in record.get('assets', []):
            relative = destination(asset['volume_id'], asset['relative_path'])
            target = storage.absolute_path('v01', relative)
            if not target.is_relative_to(base.resolve()):
                raise ValueError('导入路径超出检查目录')
            _extract_asset(archive, asset, target)
        for row in record.get('series', []):
            value = series[row['id']]
            value.relative_path = destination(row.get('volume_id', 'v01'), row.get('relative_path', ''))
            value.nifti_path = destination(row.get('volume_id', 'v01'), row.get('nifti_path', ''))
            if not value.nifti_path or not storage.absolute_path('v01', value.nifti_path).is_file():
                value.nifti_path, value.conversion_status = '', 'pending'
        for row in record.get('files', []):
            db.add(ImagingFile(**_copy_fields(ImagingFile, row, ('id', 'study_id', 'series_id', 'volume_id', 'relative_path')),
                study_id=studies[row['study_id']], series_id=series[row['series_id']].id, volume_id='v01',
                relative_path=destination(row.get('volume_id', 'v01'), row.get('relative_path', ''))))
        for row in record.get('reports', []):
            if row.get('job_id') is None or row.get('job_id') in jobs:
                from app.modules.reports.editor import Document
                imported_document = {key: value for key, value in (row.get('document') or {}).items() if key in Document.model_fields}
                db.add(Report(**_copy_fields(Report, row, ('id', 'job_id', 'patient_id', 'examination_id', 'model_version_id', 'created_by', 'status', 'document')),
                    job_id=jobs[row['job_id']].id if row.get('job_id') is not None else None, patient_id=patient.id, examination_id=exam.id,
                    document=imported_document, model_version_id=None, created_by=user_id, status='draft'))
    return patient


def _csv_patient(db, group, archive, user_id, directories, task_directory):
    from app.modules.imaging.importing import parse_uploads
    patient = Patient(**_valid_patient(group['patient']), created_by=user_id)
    db.add(patient); db.flush()
    for row in group['examinations']:
        exam = Examination(patient_id=patient.id, exam_number=row['exam_number'], exam_date=date.fromisoformat(row['exam_date']),
            modalities=list(dict.fromkeys(i['modality'] for i in row['inputs'])), doctor='', notes='', created_by=user_id, workflow={})
        db.add(exam); db.flush()
        base = storage.exam_dir('v01', patient.id, exam.id, exam.exam_date)
        if base.exists(): raise ValueError('目标检查目录已存在，未覆盖')
        base.mkdir(parents=True); directories.append(base)
        for index, source in enumerate(row['inputs']):
            staging = task_directory / 'staging' / uuid4().hex
            staging.mkdir(parents=True)
            paths = []
            try:
                for member_index, name in enumerate(source['members']):
                    target = staging / str(member_index) / _member(name).name
                    target.parent.mkdir(parents=True)
                    with archive.open(name) as incoming, target.open('xb') as output:
                        shutil.copyfileobj(incoming, output, 1024 * 1024)
                    paths.append(target)
                parse_uploads(paths, staging, source['modality'], patient, exam, db)
            finally:
                shutil.rmtree(staging)
    return patient


def _run_import(task_id, factory, selected):
    task = _update(task_id, status='running', progress=0, message='正在导入病例', error='')
    directory = _directory(task_id)
    plan = json.loads((directory / 'plan.json').read_text(encoding='utf-8'))
    groups = plan['data']['patients'] if plan['kind'] == 'native' else plan['data']
    completed = {r['index']: r for r in task.get('results', []) if r['status'] == 'succeeded'}
    results = dict(completed)
    archive_path = directory / 'input.zip'
    with zipfile.ZipFile(archive_path) if archive_path.exists() else _EmptyArchive() as archive:
        for count, index in enumerate(selected):
            if index in completed:
                continue
            row = task['rows'][index]
            created = []
            with factory() as db:
                try:
                    existing = db.scalar(select(Patient).where(Patient.patient_number == row['patient_number']))
                    if existing:
                        # A process can stop after COMMIT but before its disk progress write.
                        # The audit marker commits with the patient and makes retry idempotent.
                        markers = db.scalars(select(AuditLog).where(AuditLog.action == '批量导入病例成功', AuditLog.target == task_id,
                            AuditLog.actor_id == task['owner_id']))
                        imported = any(json.loads(marker.detail).get('patient_id') == existing.id for marker in markers)
                        if not imported: raise ValueError('患者编号已存在，未覆盖')
                        results[index] = dict(index=index, patient_number=row['patient_number'], status='succeeded', patient_id=existing.id, error='')
                        _update(task_id, results=list(results.values()))
                        continue
                    group = groups[index]
                    if plan['kind'] == 'native':
                        patient = _native_patient(db, group, archive, task['owner_id'], created)
                    else:
                        patient = _csv_patient(db, group, archive, task['owner_id'], created, directory)
                    actor = db.get(User, task['owner_id'])
                    db.add(AuditLog(actor_id=task['owner_id'], actor_name=actor.display_name if actor else '导入任务',
                        action='批量导入病例成功', target=task_id, detail=json.dumps({'patient_id': patient.id, 'patient_number': patient.patient_number}),
                        ip_address='background'))
                    db.commit()
                    results[index] = dict(index=index, patient_number=row['patient_number'], status='succeeded', patient_id=patient.id, error='')
                except Exception as error:
                    db.rollback()
                    for path in reversed(created):
                        resolved = path.resolve()
                        if resolved.is_relative_to(storage.resolve_volume('v01').resolve()) and resolved != storage.resolve_volume('v01').resolve():
                            shutil.rmtree(resolved, ignore_errors=True)
                    message = '患者或检查编号已存在，未覆盖' if isinstance(error, IntegrityError) else str(error)[:400]
                    results[index] = dict(index=index, patient_number=row['patient_number'], status='failed', error=message)
            _update(task_id, progress=round(100 * (count + 1) / max(1, len(selected))), results=list(results.values()), message=f'已处理 {count + 1}/{len(selected)} 位患者')
    failed = sum(row['status'] == 'failed' for row in results.values())
    _update(task_id, status='completed', progress=100, results=list(results.values()), message=f'导入完成，成功 {len(results) - failed} 位，失败 {failed} 位')


def _collect_exam(db, exam, include_files):
    studies = list(db.scalars(select(ImagingStudy).where(ImagingStudy.examination_id == exam.id)))
    series = list(db.scalars(select(ImagingSeries).where(ImagingSeries.study_id.in_([s.id for s in studies]))))
    files = list(db.scalars(select(ImagingFile).where(ImagingFile.study_id.in_([s.id for s in studies]))))
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id, AnalysisJob.status != 'deleted').order_by(AnalysisJob.id)))
    reports = list(db.scalars(select(Report).where(Report.examination_id == exam.id)))
    if any(job.status in {'queued', 'running', 'retrying'} for job in jobs) or db.scalar(select(ImportJob.id).where(ImportJob.examination_id == exam.id, ImportJob.status.in_(['uploading', 'queued', 'parsing'])).limit(1)):
        raise ValueError(f'检查 {exam.exam_number} 仍有任务执行，请结束后重试')
    paths = {}
    def add(volume, relative):
        if relative:
            path = storage.absolute_path(volume, relative)
            if not path.is_file(): raise ValueError(f'检查 {exam.exam_number} 文件缺失：{path.name}')
            paths[(volume, relative)] = path
    if include_files:
        for row in files:
            add(row.volume_id, row.relative_path)
        for row in series:
            add(row.volume_id, row.relative_path)
            add(row.volume_id, row.nifti_path)
            if row.nifti_path:
                from app.modules.imaging.storage import model_input_metadata_path
                sidecar = model_input_metadata_path(storage.absolute_path(row.volume_id, row.nifti_path))
                if sidecar.is_file(): add(row.volume_id, storage.relative_path(row.volume_id, sidecar))
        for row in jobs:
            if not row.output_path: continue
            output = storage.absolute_path(row.volume_id, row.output_path)
            for item in (row.result or {}).get('artifacts', []):
                relative = item.get('path', '')
                _member(relative)
                path = (output / relative).resolve()
                if not path.is_relative_to(output.resolve()): raise ValueError('分析产物路径无效')
                add(row.volume_id, storage.relative_path(row.volume_id, path))
            if (output / 'manifest.json').is_file(): add(row.volume_id, storage.relative_path(row.volume_id, output / 'manifest.json'))
    record = dict(examination=_row(exam), studies=[_row(s) for s in studies], series=[_row(s) for s in series],
        files=[_row(s) for s in files], jobs=[_row(s) for s in jobs], reports=[_row(s) for s in reports], assets=[])
    if not include_files:
        record.update(studies=[], series=[], files=[])
        for job in record['jobs']:
            job['output_path'] = ''
            job['result'] = {key: value for key, value in (job.get('result') or {}).items()
                if key in {'phase', 'review_status', 'prediction', 'edited_at', 'edited_from_job_id', 'analysis_run_id'}}
            job['result']['artifacts'] = []
    return record, paths


def _run_export(task_id, factory, payload):
    task = _update(task_id, status='running', message='正在整理病例文件', progress=0, error='')
    directory = _directory(task_id)
    target = directory / 'cases.zip'
    pending = directory / 'cases.pending'
    manifest = dict(format=FORMAT, version=1, created_at=now().isoformat(), include_files=payload['include_files'], patients=[])
    paths, results = {}, []
    with factory() as db:
        patients = list(db.scalars(select(Patient).where(Patient.id.in_(payload['patient_ids'])).order_by(Patient.id)))
        if len(patients) != len(payload['patient_ids']): raise ValueError('部分患者已删除，请刷新后重新选择')
        for count, patient in enumerate(patients):
            group = dict(patient=_row(patient), examinations=[])
            statement = select(Examination).where(Examination.patient_id == patient.id).with_for_update()
            if payload.get('examination_ids'): statement = statement.where(Examination.id.in_(payload['examination_ids']))
            exams = list(db.scalars(statement.order_by(Examination.id)))
            for exam in exams:
                record, assets = _collect_exam(db, exam, payload['include_files'])
                for (volume, relative), path in assets.items():
                    member = f'files/{volume}/{relative}'
                    record['assets'].append(dict(member=member, volume_id=volume, relative_path=relative, sha256=_sha(path)))
                    paths[member] = path
                group['examinations'].append(record)
            manifest['patients'].append(group)
            results.append(dict(index=count, patient_number=patient.patient_number, status='succeeded', error=''))
            _update(task_id, progress=round(40 * (count + 1) / len(patients)), message=f'已整理 {count + 1}/{len(patients)} 位患者')
        raw = json.dumps(manifest, ensure_ascii=False, default=str).encode('utf-8')
        if len(raw) > MAX_MANIFEST: raise ValueError('病例清单超过上限，请减少单次导出数量')
        if len(paths) + 1 > storage.MAX_ARCHIVE_MEMBERS or sum(path.stat().st_size for path in paths.values()) + len(raw) > storage.MAX_UPLOAD_BYTES:
            raise ValueError('完整病例包超过单次文件数或大小上限，请减少所选病例后重试')
        with zipfile.ZipFile(pending, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            archive.writestr(MANIFEST, raw)
            for count, (member, path) in enumerate(paths.items()):
                archive.write(path, member)
                _update(task_id, progress=40 + round(60 * (count + 1) / max(1, len(paths))), message=f'正在打包 {count + 1}/{len(paths)} 个文件')
    pending.replace(target)
    _update(task_id, status='completed', progress=100, message='病例包已生成，可以下载', results=results)


class ExportInput(BaseModel):
    patient_ids: list[int] = Field(min_length=1, max_length=1000)
    examination_ids: list[int] = Field(default_factory=list, max_length=5000)
    include_files: bool = True


class ImportInput(BaseModel):
    indices: list[int] = Field(min_length=1, max_length=1000)


@router.get('/template', dependencies=[Depends(clinical)])
def template():
    out = io.StringIO(newline='')
    writer = csv.writer(out); writer.writerow(CSV_FIELDS)
    writer.writerow(['PT-DEMO-001', '示例患者', '65', 'male', 'EX-DEMO-001', '2026-01-01', 'MRI', 'PT-DEMO-001/EX-DEMO-001/MRI', '', ''])
    return Response('\ufeff' + out.getvalue(), media_type='text/csv; charset=utf-8', headers={'Content-Disposition': 'attachment; filename="case-import-template.csv"'})


@router.post('/preview', status_code=202)
async def preview(request: Request, archive: UploadFile | None = None, manifest: UploadFile | None = None, user=Depends(clinical)):
    if archive is None and manifest is None: raise HTTPException(422, '请选择病例 ZIP 或 CSV 清单')
    task = _create(user, 'import')
    total = 0
    try:
        for upload, name, limit in ((archive, 'input.zip', storage.MAX_UPLOAD_BYTES), (manifest, 'input.csv', 4 * 1024 * 1024)):
            if upload is None: continue
            size = 0
            with (_directory(task['id']) / name).open('xb') as target:
                while block := await upload.read(1024 * 1024):
                    size += len(block); total += len(block)
                    if size > limit or total > storage.MAX_UPLOAD_BYTES: raise HTTPException(413, '上传大小超过上限')
                    target.write(block)
        _submit(task['id'], _prepare, request.app.state.db)
        return _public(_read(task['id']))
    except Exception:
        _update(task['id'], status='failed', error='上传失败，请重新选择文件')
        raise
    finally:
        for upload in (archive, manifest):
            if upload is not None: await upload.close()


@router.post('/export', status_code=202)
def export_cases(payload: ExportInput, request: Request, user=Depends(clinical), db: Session=Depends(db_session)):
    task = _create(user, 'export')
    values = payload.model_dump(); values['patient_ids'] = sorted(set(values['patient_ids']))
    _update(task['id'], export=values, status='queued', message='导出任务已提交')
    audit(db, request, user, '批量导出病例', task['id'], f"患者 {len(values['patient_ids'])} 位；包含影像 {payload.include_files}")
    db.commit()
    _submit(task['id'], _run_export, request.app.state.db, values)
    return _public(_read(task['id']))


@router.get('/{task_id}')
def status(task_id: str, user=Depends(clinical)):
    return _public(_owned(task_id, user))


@router.post('/{task_id}/start', status_code=202)
def start_import(task_id: str, payload: ImportInput, request: Request, user=Depends(clinical), db: Session=Depends(db_session)):
    task = _owned(task_id, user)
    if task['kind'] != 'import' or task['status'] not in {'preview', 'completed', 'failed'}: raise HTTPException(409, '请先完成导入预检')
    selected = sorted(set(payload.indices))
    if any(index < 0 or index >= len(task['rows']) or task['rows'][index]['error'] for index in selected):
        raise HTTPException(422, '所选病例存在预检错误，请修正清单后重新上传')
    audit(db, request, user, '批量导入病例', task_id, f'选择 {len(selected)} 位患者；不覆盖已有病例')
    db.commit()
    _update(task_id, selected=selected, status='queued')
    _submit(task_id, _run_import, request.app.state.db, selected)
    return _public(_read(task_id))


@router.post('/{task_id}/retry', status_code=202)
def retry(task_id: str, request: Request, user=Depends(clinical)):
    task = _owned(task_id, user)
    if task['status'] not in {'failed', 'completed'}: raise HTTPException(409, '任务仍在处理中')
    if task['kind'] == 'export':
        _submit(task_id, _run_export, request.app.state.db, task['export'])
    elif not (_directory(task_id) / 'plan.json').exists():
        _submit(task_id, _prepare, request.app.state.db)
    else:
        selected = [r['index'] for r in task.get('results', []) if r['status'] == 'failed'] or task.get('selected', [])
        if not selected: raise HTTPException(409, '没有需要重试的病例')
        _submit(task_id, _run_import, request.app.state.db, selected)
    return _public(_read(task_id))


@router.get('/{task_id}/download')
def download(task_id: str, user=Depends(clinical)):
    task = _owned(task_id, user)
    path = _directory(task_id) / 'cases.zip'
    if task['kind'] != 'export' or task['status'] != 'completed' or not path.is_file(): raise HTTPException(409, '导出尚未完成')
    return FileResponse(path, filename=f'pds-cases-{task_id[:8]}.zip', media_type='application/zip')


@router.delete('/{task_id}')
def discard(task_id: str, user=Depends(clinical)):
    task = _owned(task_id, user)
    if task_id in _live or task['status'] in {'queued', 'uploading', 'validating', 'running'}:
        raise HTTPException(409, '任务仍在运行，暂不能清理')
    directory = _directory(task_id).resolve()
    if directory.parent != _root().resolve(): raise HTTPException(409, '暂存路径无效')
    shutil.rmtree(directory)
    return {'ok': True}
