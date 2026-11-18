"""One serialized, isolated nnU-Net process per analysis worker.

Only the child changes cwd or imports CUDA. Each request keeps its own files;
cancellation/timeout discards the child, so the next request starts cleanly.
"""
import atexit
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from app.modules.analysis.contracts import AnalysisError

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


def infer(context, model_input: Path, weights: Path, directory: Path):
    global _process, _identity
    with _lock:
        # The worker has just verified these SHA256 values against actual bytes.
        # Include them so a same-size/same-mtime replacement cannot reuse a net.
        identity = (weight_identity(weights), tuple(sorted(context.model_identity.items())))
        reused = _process is not None and _process.poll() is None and _identity == identity
        if not reused:
            shutdown()
            _process = subprocess.Popen(
                [sys.executable, '-B', '-m', 'app.modules.analysis.algorithms.segmentation.runner', '--serve'],
                cwd=Path(__file__).resolve().parents[5],
                env={**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', start_new_session=os.name != 'nt',
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            _identity = identity
        response = context.root / '.segmentation-response.json'
        progress_file = context.root / '.segmentation-progress.json'
        request = {'input': str(model_input), 'weights': str(weights), 'output': str(directory),
                   'workspace': str(context.root / '.nnunet-workspace'), 'response': str(response),
                   'progress': str(progress_file), 'reused': reused}
        try:
            context.progress('分割模型已就绪' if reused else '加载分割运行环境与模型')
            _process.stdin.write(json.dumps(request) + '\n')
            _process.stdin.flush()
            started, last_stage = time.monotonic(), None
            while not response.exists():
                context.checkpoint()
                if _process.poll() is not None:
                    raise AnalysisError('分割进程意外退出，下一次任务将重新加载模型')
                if time.monotonic() - started > context.timeout_seconds:
                    raise AnalysisError('分割推理超过任务时限')
                try:
                    value = json.loads(progress_file.read_text(encoding='utf-8'))
                    if value.get('stage') != last_stage:
                        last_stage = value['stage']
                        context.progress(last_stage)
                except (FileNotFoundError, json.JSONDecodeError, PermissionError):
                    pass
                time.sleep(.15)
            value = json.loads(response.read_text(encoding='utf-8'))
            if not value.get('ok'):
                raise AnalysisError(value.get('error') or '分割推理失败，详情见 inference.log')
        except BaseException:
            shutdown()
            raise
        return reused
