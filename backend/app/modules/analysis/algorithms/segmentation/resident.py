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
_process = None
_identity = None


def shutdown():
    global _process, _identity
    process, _process, _identity = _process, None, None
    if process is not None:
        from .provider import stop_process
        stop_process(process)


atexit.register(shutdown)


def weight_identity(weights):
    paths = sorted(path for path in weights.rglob('*') if path.is_file()
                   and path.name in {'checkpoint_final.pth', 'plans.json', 'dataset.json'})
    return (str(weights.resolve()), tuple((str(p), p.stat().st_size, p.stat().st_mtime_ns,
                                          p.stat().st_ctime_ns) for p in paths))


def _ensure_process(weights, model_identity):
    global _process, _identity
    # A file replaced with the same path and size must not reuse old weights.
    identity = (weight_identity(weights), tuple(sorted(model_identity.items())))
    if _process is not None and _process.poll() is None and _identity == identity:
        return True
    shutdown()
    _process = subprocess.Popen(
        [sys.executable, '-B', '-m', 'app.modules.analysis.algorithms.segmentation.runner', '--serve'],
        cwd=Path(__file__).resolve().parents[5],
        env={**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        text=True, encoding='utf-8', start_new_session=os.name != 'nt',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    _identity = identity
    return False


def _exchange(weights, directory, root, *, input_path=None, timeout, checkpoint, progress):
    response = root / '.segmentation-response.json'
    progress_file = root / '.segmentation-progress.json'
    request = {'weights': str(weights), 'output': str(directory),
               'workspace': str(root / '.nnunet-workspace'), 'response': str(response),
               'progress': str(progress_file)}
    if input_path is None:
        request['warmup'] = True
    else:
        request['input'] = str(input_path)
    process = _process
    try:
        process.stdin.write(json.dumps(request) + '\n')
        process.stdin.flush()
        started, last_stage = time.monotonic(), None
        while not response.exists():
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
    try:
        from app.modules.analysis import providers
        spec = providers.configured(settings)['segmentation']
        problems = providers.availability(settings, spec)
        if problems:
            logger.warning('分割模型预热跳过：%s', '；'.join(problems))
            return
        identity = providers.snapshot(settings, stages=['segmentation'])['segmentation']['artifacts']
        weights = settings.model_root / 'segmentation'
        with _lock, tempfile.TemporaryDirectory(prefix='pds-seg-warm-', dir=os.getenv('PDS_NATIVE_TEMP') or None) as temporary:
            root = Path(temporary)
            if _ensure_process(weights, identity):
                return
            result = _exchange(weights, root / 'logs', root, timeout=120,
                               checkpoint=lambda: None, progress=lambda stage: logger.info('分割预热：%s', stage))
            logger.info('分割模型预热完成（%s）', result.get('device', 'unknown'))
    except Exception:
        logger.warning('分割模型预热失败，首个分割任务将尝试按需加载', exc_info=True)


def infer(context, model_input: Path, weights: Path, directory: Path):
    while not _lock.acquire(timeout=.15):
        context.checkpoint()
    try:
        context.checkpoint()
        reused = _ensure_process(weights, context.model_identity)
        context.progress('分割模型已就绪' if reused else '加载分割运行环境与模型')
        result = _exchange(weights, directory, context.root, input_path=model_input, timeout=context.timeout_seconds,
                           checkpoint=context.checkpoint, progress=context.progress)
        return {**result['runtime'], 'resident_reused': reused}
    finally:
        _lock.release()
