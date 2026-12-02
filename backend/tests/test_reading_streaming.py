import io
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import nibabel as nib
import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.modules.reading import streaming


def request(query):
    return Request({'type': 'http', 'method': 'GET', 'path': '/',
                    'query_string': query.encode(), 'headers': []})


class ReadingStreamingTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_sagittal_raw_bytes_match_3d_4d_endian_and_sampling(self):
        for ndim in (3, 4):
            shape = (7, 11, 9) + ((3,) if ndim == 4 else ())
            for dtype in ('<i2', '>i2', '<f8', '>f8'):
                with self.subTest(ndim=ndim, dtype=dtype):
                    array = np.arange(np.prod(shape), dtype=np.int16).reshape(shape).astype(dtype)
                    if np.dtype(dtype).kind == 'f':
                        array.flat[:4] = [np.nan, np.inf, -np.inf, -0.0]
                    header = nib.Nifti1Header(endianness=np.dtype(dtype).byteorder)
                    header.set_data_dtype(dtype)
                    image = nib.Nifti1Image(array, np.eye(4), header)
                    # Transport preserves the raw values; scaling belongs to the reader.
                    image.header.set_slope_inter(2.5, -12)
                    path = self.root / 'image.nii'
                    nib.save(image, path)
                    revision = streaming.version(path)
                    _, saved_shape, offset, saved_dtype, order = streaming._header(path, revision)
                    self.assertEqual(order, 'F')
                    mapped = np.memmap(path, dtype=saved_dtype, mode='r', offset=offset,
                                       shape=saved_shape, order=order)
                    for strides in ([1, 1, 1], [8, 3, 2], [1, 20, 20]):
                        for index in (0, 3, 6):
                            frame = 2 if ndim == 4 else 0
                            selection = [index, slice(None, None, strides[1]), slice(None, None, strides[2])]
                            if ndim == 4:
                                selection.append(frame)
                            expected = mapped[tuple(selection)].tobytes(order='F')
                            query = (f'reading=plane&axis=0&index={index}&frame={frame}&revision={revision}'
                                     f'&step0={strides[0]}&step1={strides[1]}&step2={strides[2]}')
                            # Small chunks force boundaries which do not line up with sampling.
                            with patch.object(streaming, 'PLANE_READ_BUFFER_BYTES', 128), \
                                 patch.object(streaming.np, 'memmap', side_effect=AssertionError('volume mapped')):
                                actual = streaming.slice_response(path, request(query))
                            self.assertEqual(actual.body, expected)
                    del mapped

    def test_sagittal_reads_use_bounded_buffers_and_reject_truncation(self):
        shape = (7, 23, 13, 2)
        array = np.arange(np.prod(shape), dtype=np.float64).reshape(shape, order='F')
        offset = 352
        source = b'\0' * offset + array.tobytes(order='F')
        reads = []

        class TrackedStream(io.BytesIO):
            def read(self, size=-1):
                reads.append(size)
                return super().read(size)

        with patch.object(streaming, 'PLANE_READ_BUFFER_BYTES', 256), \
             patch.object(Path, 'open', return_value=TrackedStream(source)):
            actual = streaming._sagittal_plane(Path('unused'), offset, shape, array.dtype, 3, 1, [1, 3, 2])
        self.assertEqual(actual, array[3, ::3, ::2, 1].tobytes(order='F'))
        self.assertTrue(reads)
        self.assertLessEqual(max(reads), 256)
        with patch.object(Path, 'open', return_value=TrackedStream(source[:-128])):
            with self.assertRaises(HTTPException) as error:
                streaming._sagittal_plane(Path('unused'), offset, shape, array.dtype, 3, 1, [1, 1, 1])
        self.assertEqual(error.exception.status_code, 422)

    def test_cold_plane_lock_keeps_header_and_health_responsive(self):
        path = self.root / 'image.nii.gz'
        array = np.arange(12 * 15 * 18, dtype=np.int16).reshape((12, 15, 18))
        nib.save(nib.Nifti1Image(array, np.eye(4)), path)
        revision = streaming.version(path)
        entered, release = threading.Event(), threading.Event()
        copy = streaming.shutil.copyfileobj
        calls = []

        def blocked_copy(*args, **kwargs):
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test did not release decompression')
            return copy(*args, **kwargs)

        app = FastAPI()

        @app.get('/image')
        def image(request: Request):
            return streaming.slice_response(path, request)

        @app.get('/health')
        def health():
            return {'status': 'ok'}

        with patch.dict('os.environ', {'PDS_READING_CACHE': str(self.root / 'cache')}), \
             patch.object(streaming.shutil, 'copyfileobj', blocked_copy), \
             TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(client.get, f'/image?reading=plane&axis=2&index=8&revision={revision}')
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(client.get, f'/image?reading=plane&axis=0&index=3&revision={revision}')
                header = pool.submit(client.get, '/image?reading=header')
                health = pool.submit(client.get, '/health')
                self.assertEqual(header.result(timeout=2).status_code, 200)
                self.assertEqual(health.result(timeout=2).json(), {'status': 'ok'})
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5).content, array[:, :, 8].tobytes(order='F'))
            self.assertEqual(second.result(timeout=5).content, array[3, :, :].tobytes(order='F'))
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()
