"""Measured task phases; never estimates progress from elapsed time."""
from time import monotonic, time


class ExecutionTrace:
    def __init__(self, phase, clock=monotonic):
        self.clock = clock
        self.started = self.changed = clock()
        self.stage = ''
        self.events = []
        self.device = 'pending' if phase == 'segmentation' else 'cpu'
        self.device_name = '' if phase == 'segmentation' else 'CPU'

    def update(self, stage):
        at = self.clock()
        if self.stage and stage != self.stage:
            self.events.append({'stage': self.stage, 'seconds': round(at - self.changed, 3)})
        if stage != self.stage:
            self.stage, self.changed = stage, at
        if 'CUDA' in stage:
            self.device = 'cuda'
        elif 'CPU' in stage:
            self.device = 'cpu'
        return self.snapshot()

    def snapshot(self, finished=False):
        at = self.clock()
        events = [*self.events]
        if finished and self.stage:
            events.append({'stage': self.stage, 'seconds': round(at - self.changed, 3)})
        return {'version': 1, 'device': self.device, 'device_name': self.device_name,
                'measured_at': time(),
                'stage': self.stage, 'stage_seconds': round(at - self.changed, 3),
                'elapsed_seconds': round(at - self.started, 3), 'stages': events,
                'progress_kind': 'complete' if finished else 'indeterminate'}


def public_execution(job):
    from datetime import timezone
    from app.models import now
    def utc(value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value
    result = dict((job.result or {}).get('execution', {}))
    if not result.get('device'):
        phase = (job.input_snapshot or {}).get('phase')
        if phase == 'segmentation':
            metadata = (job.result or {}).get('segmentation', {}).get('metadata', {})
            result.update({key: metadata[key] for key in ('device', 'device_name') if key in metadata})
        elif phase in {'alignment', 'prediction'}:
            result.update(device='cpu', device_name='CPU')
    current = utc(now())
    if job.created_at:
        result['queue_seconds'] = max(0, ((utc(job.started_at) or current) - utc(job.created_at)).total_seconds())
    if job.started_at:
        result['elapsed_seconds'] = max(0, ((utc(job.finished_at) or current) - utc(job.started_at)).total_seconds())
    if job.status == 'running':
        result['stage_seconds'] = result.get('stage_seconds', 0) + max(0, time() - result.get('measured_at', time()))
    result['measured_at'] = time()
    return result
