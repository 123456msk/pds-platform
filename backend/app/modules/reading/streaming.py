"""Lossless, authenticated NIfTI plane transport. Original files are never rewritten."""
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import threading
from contextlib import contextmanager
from functools import lru_cache
from math import prod

import nibabel as nib
import numpy as np
from fastapi import HTTPException, Request
from fastapi.responses import Response

# Serialize cold decompression only. Active readers pin raw cache entries so
# planes from the same volume can be read concurrently after decompression.
_lock = threading.RLock()
_volume_locks = [threading.Lock() for _ in range(32)]
_active = {}
MAX_CACHE_BYTES = 4 * 1024 ** 3
MAX_RESPONSE_BYTES = 64 * 1024 ** 2
PLANE_READ_BUFFER_BYTES = 1024 ** 2


@contextmanager
def reading_volume(revision):
    with _lock:
        _active[revision] = _active.get(revision, 0) + 1
    try:
        yield
    finally:
        with _lock:
            _active[revision] -= 1
            if not _active[revision]:
                del _active[revision]


def version(path: Path) -> str:
    stat = path.stat()
    return hashlib.sha256(f'{path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}'.encode()).hexdigest()


def raw_path(path: Path, revision: str) -> Path:
    if not path.name.lower().endswith('.gz'):
        return path
    root = Path(os.environ.get('PDS_READING_CACHE', str(Path(tempfile.gettempdir()) / 'pds-reading-cache')))
    target = root / (revision + '.nii')
    if target.is_file():
        os.utime(target, None)
        return target
    with _volume_locks[int(revision[:8], 16) % len(_volume_locks)]:
        if target.is_file():
            os.utime(target, None)
            return target
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(dir=root, suffix='.part')
        try:
            with os.fdopen(fd, 'wb') as output, gzip.open(path, 'rb') as source:
                shutil.copyfileobj(source, output, 1024 * 1024)
            if revision != version(path):
                raise HTTPException(409, '影像版本已变化，请重新打开')
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
        with _lock:
            files = []
            for cached in root.glob('*.nii'):
                try:
                    info = cached.stat()
                except FileNotFoundError:
                    continue
                files.append((info.st_mtime, info.st_size, cached))
            total = sum(size for _, size, _ in files)
            for _, size, old in sorted(files):
                if total <= MAX_CACHE_BYTES:
                    break
                if old != target and old.stem not in _active:
                    try:
                        old.unlink(missing_ok=True)
                        total -= size
                    except OSError:
                        pass  # Another process may still have the file mapped.
        return target


@lru_cache(maxsize=256)
def _header(path: Path, revision: str):
    # Only the prefix and layout are cached. Do not retain open files or maps.
    opener = gzip.open if path.name.lower().endswith('.gz') else open
    with opener(path, 'rb') as stream:
        prefix = stream.read(544)
    image = nib.load(str(path), mmap=True)
    proxy = image.dataobj
    return prefix, image.shape, proxy.offset, proxy.dtype, proxy.order


def _sagittal_plane(raw: Path, offset, shape, dtype, index, frame, strides):
    # A sagittal memmap touches almost every page of an F-order volume, even
    # though the returned plane is small. Read bounded row blocks instead so a
    # float64 PET volume cannot temporarily fill the API process working set.
    nx, ny, nz = shape[:3]
    sy, sz = strides[1:]
    row_bytes = nx * dtype.itemsize
    rows_per_chunk = max(1, PLANE_READ_BUFFER_BYTES // row_bytes)
    plane = np.empty(((ny + sy - 1) // sy, (nz + sz - 1) // sz), dtype=dtype, order='F')
    with raw.open('rb') as stream:
        for iz, z in enumerate(range(0, nz, sz)):
            for base in range(0, ny, rows_per_chunk):
                first_y = ((base + sy - 1) // sy) * sy
                end_y = min(ny, base + rows_per_chunk)
                if first_y >= end_y:
                    continue
                count = (end_y - 1 - first_y) // sy + 1
                rows = (count - 1) * sy + 1
                stream.seek(offset + ((frame * nz + z) * ny + first_y) * row_bytes)
                block = stream.read(rows * row_bytes)
                if len(block) != rows * row_bytes:
                    raise HTTPException(422, '影像切片数据不完整')
                values = np.frombuffer(block, dtype=dtype).reshape((nx, rows), order='F')
                plane[first_y // sy:first_y // sy + count, iz] = values[index, ::sy]
    return plane.tobytes(order='F')


def slice_response(path: Path, request: Request) -> Response | None:
    mode = request.query_params.get('reading')
    if mode is None:
        return None
    if mode not in {'header', 'plane', 'range', 'volume'} or not path.name.lower().endswith(('.nii', '.nii.gz')):
        raise HTTPException(422, '不支持的影像读取请求')
    revision = version(path)
    if mode != 'header' and request.query_params.get('revision') != revision:
        raise HTTPException(409, '影像版本已变化，请重新打开')

    def integer(name, default, minimum=0):
        try:
            value = int(request.query_params.get(name, default))
            if value < minimum:
                raise ValueError()
            return value
        except ValueError:
            raise HTTPException(422, '无效的切片或字节范围') from None

    if mode == 'header':
        payload, shape, offset, dtype, _ = _header(path, revision)
        size = offset + prod(shape) * dtype.itemsize
        if revision != version(path):
            raise HTTPException(409, '影像版本已变化，请重新打开')
        return _response(payload, size, revision, request)

    with reading_volume(revision):
        if mode == 'range':
            start, end = integer('start', 0), integer('end', 0)
            if end <= start or end - start > MAX_RESPONSE_BYTES:
                raise HTTPException(416, '影像读取范围越界')
            raw = raw_path(path, revision)
            size = raw.stat().st_size
            if end > size:
                raise HTTPException(416, '影像读取范围越界')
            with raw.open('rb') as stream:
                stream.seek(start)
                payload = stream.read(end - start)
        else:
            _, shape, offset, dtype, order = _header(path, revision)
            axis, index, frame = integer('axis', 2), integer('index', 0), integer('frame', 0)
            if len(shape) not in (3, 4) or axis > 2 or index >= shape[axis] or frame >= (shape[3] if len(shape) == 4 else 1):
                raise HTTPException(422, '切片或帧索引越界')
            strides = [integer(f'step{a}', 1, 1) for a in range(3)]
            plane_size = prod((shape[a] + strides[a] - 1) // strides[a]
                              for a in range(3) if mode == 'volume' or a != axis) * dtype.itemsize
            if plane_size > MAX_RESPONSE_BYTES:
                raise HTTPException(413, '单层影像超过读取上限')
            raw = raw_path(path, revision)
            size = raw.stat().st_size
            if size < offset + prod(shape) * dtype.itemsize:
                raise HTTPException(422, '影像体素数据不完整')
            # Raw on-disk datatype, endian and scaling are preserved. No resampling.
            if mode == 'plane' and order == 'F' and axis == 2 and strides[:2] == [1, 1]:
                with raw.open('rb') as stream:
                    stream.seek(offset + (frame * shape[2] + index) * plane_size)
                    payload = stream.read(plane_size)
                if len(payload) != plane_size:
                    raise HTTPException(422, '影像切片数据不完整')
            elif mode == 'plane' and order == 'F' and axis == 0:
                payload = _sagittal_plane(raw, offset, shape, dtype, index, frame, strides)
            else:
                mapped = np.memmap(raw, dtype=dtype, mode='r', offset=offset, shape=shape, order=order)
                selection = [slice(None, None, step) for step in strides]
                if mode == 'plane':
                    selection[axis] = index
                if len(shape) == 4:
                    selection.append(frame)
                payload = mapped[tuple(selection)].tobytes(order='F')
                del mapped
        if revision != version(path):
            raise HTTPException(409, '影像版本已变化，请重新打开')
    return _response(payload, size, revision, request)


def _response(payload, size, revision, request):
    headers = {
        'X-Nifti-Size': str(size), 'X-Nifti-Revision': revision,
        'Cache-Control': 'private, no-store', 'Vary': 'Accept-Encoding',
    }
    # Browsers decode this transparently. This is lossless compression of original
    # voxel bytes (including endian/scaling), never windowed JPEG display pixels.
    accepts_gzip = False
    for part in request.headers.get('accept-encoding', '').split(','):
        name, *parameters = part.lower().split(';')
        if name.strip() != 'gzip':
            continue
        try:
            quality = next((float(q.strip()[2:]) for q in parameters if q.strip().startswith('q=')), 1)
            accepts_gzip = 0 < quality <= 1
        except ValueError:
            pass
    if accepts_gzip and len(payload) >= 2048:
        compressed = gzip.compress(payload, compresslevel=1, mtime=0)
        if len(compressed) < len(payload):
            headers['Content-Encoding'] = 'gzip'
            payload = compressed
    return Response(payload, media_type='application/octet-stream', headers=headers)
