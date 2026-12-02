"""One serialized, isolated nnU-Net process per analysis worker.

Only the child changes cwd or imports CUDA. Each request keeps its own files;
cancellation/timeout discards the child, so the next request starts cleanly.
"""
import atexit
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from app.modules.analysis.contracts import AnalysisError

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_worker_stopping = threading.Event()
_process = None
_identities = {}


def shutdown():
    global _process
    process, _process = _process, None
    _identities.clear()
    if process is not None:
        from .provider import stop_process
        stop_process(process)


def stop_worker():
    _worker_stopping.set()
    with _lock:
        shutdown()


atexit.register(stop_worker)


def weight_identity(weights):
    paths = sorted(path for path in weights.rglob('*') if path.is_file()
                   and path.name in {'checkpoint_final.pth', 'plans.json', 'dataset.json'})
    from app.modules.analysis.artifacts import file_version
    return (str(weights.resolve()), tuple((str(p), file_version(p)) for p in paths))


def _ensure_process(weights, model_identity, modality='mri'):
    global _process
    # A file replaced with the same path and size must not reuse old weights.
    identity = (weight_identity(weights), tuple(sorted(model_identity.items())))
    if _process is not None and _process.poll() is None:
        if _identities.get(modality) == identity:
            return True
        if modality not in _identities:
            _identities[modality] = identity
            return False
    shutdown()
    _process = subprocess.Popen(
        [sys.executable, '-B', '-m', 'app.modules.analysis.algorithms.segmentation.runner', '--serve'],
        cwd=Path(__file__).resolve().parents[5],
        env={**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', start_new_session=os.name != 'nt',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    _identities[modality] = identity
    return False


def _exchange(weights, directory, root, *, modality='mri', input_path=None, ct_input=None, timeout, checkpoint, progress):
    response = root / '.segmentation-response.json'
    progress_file = root / '.segmentation-progress.json'
    request = {'modality': modality, 'weights': str(weights), 'output': str(directory),
               'workspace': str(root / '.nnunet-workspace' if modality == 'mri' else root), 'response': str(response),
               'progress': str(progress_file)}
    if ct_input is not None:
        request['ct_input'] = ct_input
    elif input_path is None:
        request['warmup'] = True
    else:
        request['input'] = str(input_path)
    process = _process
    try:
        process.stdin.write(json.dumps(request) + '\n')
        process.stdin.flush()
        started, last_stage = time.monotonic(), None
        while not response.exists():
            if _worker_stopping.is_set():
                raise AnalysisError('分割工作进程正在关闭')
            checkpoint()
            if process.poll() is not None:
                raise AnalysisError('分割进程意外退出，下一次任务将重新加载模型')
            if time.monotonic() - started > timeout:
                raise AnalysisError('分割模型处理超过任务时限')
            try:
                stage = json.loads(progress_file.read_text(encoding='utf-8')).get('stage')
                if stage and stage != last_stage:
                    last_stage = stage
                    progress(stage)
            except (FileNotFoundError, json.JSONDecodeError, PermissionError):
                pass
            time.sleep(.15)
        value = json.loads(response.read_text(encoding='utf-8'))
        if not value.get('ok'):
            raise AnalysisError(value.get('error') or '分割处理失败，详情见 inference.log')
        return value
    except BaseException:
        shutdown()
        raise


def warm_models(settings):
    """Best-effort preload in the inference child before the first case."""
    from app.modules.analysis import providers
    from .ct_provider import CT701_MODEL_DIR
    for modality, stage, directory in [('mri', 'segmentation', 'segmentation'), ('ct', providers.CT_SEGMENTATION, CT701_MODEL_DIR)]:
        try:
            problems = providers.availability(settings, providers.configured(settings)[stage])
            if problems:
                logger.warning('%s 分割模型预热跳过：%s', modality.upper(), '；'.join(problems))
                continue
            identity = providers.snapshot(settings, stages=[stage])[stage]['artifacts'] if modality == 'mri' else {}
            weights = settings.model_root / directory
            with _lock, tempfile.TemporaryDirectory(prefix='pds-seg-warm-', dir=os.getenv('PDS_NATIVE_TEMP') or None) as temporary:
                root = Path(temporary)
                if _worker_stopping.is_set():
                    return
                if _ensure_process(weights, identity, modality):
                    continue
                result = _exchange(weights, root / 'logs', root, modality=modality, timeout=120,
                                   checkpoint=lambda: None, progress=lambda stage: logger.info('分割预热：%s', stage))
                logger.info('%s 分割模型预热完成（%s）', modality.upper(), result['device'])
        except Exception:
            logger.warning('%s 分割模型预热失败，首个分割任务将尝试按需加载', modality.upper(), exc_info=True)


def infer(context, model_input: Path, weights: Path, directory: Path):
    return _infer(context, 'mri', weights, context.root, directory, input_path=model_input)


def infer_ct(context, request: dict, workspace: Path, directory: Path):
    return _infer(context, 'ct', Path(request['weights']), workspace, directory, ct_input=request)


def _infer(context, modality, weights, workspace, directory, **inputs):
    while not _lock.acquire(timeout=.15):
        context.checkpoint()
    try:
        context.checkpoint()
        identity = context.model_identity if modality == 'mri' else {}
        reused = _ensure_process(weights, identity, modality)
        try:
            if modality == 'ct':
                context.progress('CT 全腺：模型已就绪' if reused else 'CT 全腺：加载模型')
            else:
                context.progress('MRI 分割：模型已就绪' if reused else 'MRI 分割：加载运行环境与模型')
        except BaseException:
            # A cancellation here precedes the first request to the child.
            shutdown()
            raise
        result = _exchange(weights, directory, workspace, modality=modality, timeout=context.timeout_seconds,
                           checkpoint=context.checkpoint, progress=context.progress, **inputs)
        context.checkpoint()
        return {**result['runtime'], 'resident_reused': reused}
    finally:
        _lock.release()
