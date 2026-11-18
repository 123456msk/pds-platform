"""Lossless small responses, fast headers and bounded server-side preview reads."""
from concurrent.futures import ThreadPoolExecutor
import gzip
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import nibabel as nib
import numpy as np
from fastapi import HTTPException
from PIL import Image
from starlette.requests import Request

from app.modules.imaging.previews import _nifti_slice_png
from app.modules.reading import streaming


def request(encoding='', **query):
    return Request({'type': 'http', 'method': 'GET', 'path': '/',
        'query_string': urlencode(query).encode(), 'headers': [(b'accept-encoding', encoding.encode())]})


class ReadingBandwidthTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, PDS_READING_CACHE=str(self.root/'cache'))
        self.environment.start(); self.addCleanup(self.environment.stop)
        self.data = np.zeros((128, 128, 32, 2), dtype=np.int16)
        self.data[35:85, 35:85, :, :] = np.arange(32)[None, None, :, None]
        self.path = self.root/'image.nii.gz'
        image = nib.Nifti1Image(self.data, np.diag([-1., -2., -3., 1.]))
        image.header.set_slope_inter(2., -100.)
        nib.save(image, self.path)
        self.revision = streaming.version(self.path)

    def test_header_never_materializes_full_volume(self):
        with patch.object(streaming, 'raw_path', side_effect=AssertionError('header decompressed full volume')):
            result = streaming.slice_response(self.path, request(reading='header'))
        self.assertEqual(len(result.body), 544)
        self.assertFalse((self.root/'cache').exists())
        self.assertEqual(int(result.headers['X-Nifti-Size']), 352 + self.data.nbytes)

    def test_repeated_planes_reuse_the_header_and_raw_volume(self):
        with (
            patch.object(streaming.nib, 'load', wraps=nib.load) as load,
            patch.object(streaming.shutil, 'copyfileobj', wraps=streaming.shutil.copyfileobj) as copy,
        ):
            streaming.slice_response(self.path, request(reading='header'))
            for index in (4, 12, 18):
                result = streaming.slice_response(self.path, request(reading='plane', revision=self.revision, index=index, frame=1))
                self.assertEqual(result.body, self.data[:, :, index, 1].tobytes(order='F'))
        self.assertEqual(load.call_count, 1)
        self.assertEqual(copy.call_count, 1)

    def test_png_preview_reuses_the_lossless_raw_cache(self):
        streaming.slice_response(self.path, request(reading='plane', revision=self.revision, index=10))
        with patch.object(streaming.shutil, 'copyfileobj', side_effect=AssertionError('PNG preview decompressed a cached volume')):
            png = _nifti_slice_png(self.path, 10, None)
        with Image.open(BytesIO(png)) as image:
            expected = (self.data[:, :, 10, 0].T > 0).astype(np.uint8) * 255
            np.testing.assert_array_equal(np.asarray(image), expected)

    def test_invalid_plane_does_not_decompress_volume(self):
        with self.assertRaises(HTTPException) as error:
            streaming.slice_response(self.path, request(reading='plane', revision=self.revision, index=999))
        self.assertEqual(error.exception.status_code, 422)
        self.assertFalse((self.root/'cache').exists())

    def test_native_axial_read_rejects_a_truncated_volume(self):
        path = self.root/'truncated.nii'
        path.write_bytes(gzip.decompress(self.path.read_bytes())[:-1])
        with self.assertRaises(HTTPException) as error:
            streaming.slice_response(path, request(reading='plane', revision=streaming.version(path)))
        self.assertEqual(error.exception.status_code, 422)

    def test_compressed_plane_is_byte_exact_and_small(self):
        result = streaming.slice_response(self.path, request('gzip', reading='plane', revision=self.revision,
                                                              axis=2, index=10, frame=1))
        self.assertEqual(result.headers['content-encoding'], 'gzip')
        self.assertEqual(gzip.decompress(result.body), self.data[:, :, 10, 1].tobytes(order='F'))
        self.assertLess(len(result.body), 1024)
        for encoding in ['gzip;q=0', 'gzip;q=invalid', 'identity']:
            raw = streaming.slice_response(self.path, request(encoding, reading='plane', revision=self.revision, axis=2, index=10))
            self.assertNotIn('content-encoding', raw.headers)

    def test_sampled_preview_keeps_raw_voxels_and_frame(self):
        for steps in [(1, 1, 1), (3, 5, 2), (200, 200, 200)]:
            response = streaming.slice_response(self.path, request(reading='volume', revision=self.revision,
                step0=steps[0], step1=steps[1], step2=steps[2], frame=1))
            expected = self.data[::steps[0], ::steps[1], ::steps[2], 1]
            self.assertEqual(response.body, expected.tobytes(order='F'))
        with patch.object(streaming, 'MAX_RESPONSE_BYTES', 1):
            with self.assertRaises(HTTPException) as error:
                streaming.slice_response(self.path, request(reading='volume', revision=self.revision))
            self.assertEqual(error.exception.status_code, 413)
        for options in [{'step0': 0}, {'frame': 2}, {'revision': 'old'}]:
            with self.assertRaises(HTTPException):
                streaming.slice_response(self.path, request(**{'reading': 'volume', 'revision': self.revision, **options}))

    def test_plane_preview_samples_correct_native_axes_without_rescaling(self):
        steps = (3, 5, 2)
        for axis in range(3):
            selection = [slice(None, None, step) for step in steps] + [1]
            selection[axis] = 7
            response = streaming.slice_response(self.path, request(reading='plane', revision=self.revision,
                axis=axis, index=7, frame=1, step0=3, step1=5, step2=2))
            self.assertEqual(response.body, self.data[tuple(selection)].tobytes(order='F'))

    def test_another_volume_is_not_blocked_by_cold_decompression(self):
        # Explicitly choose two independent lock stripes; no timing assertions.
        ready, release = threading.Event(), threading.Event()
        first = '00000000' + '0' * 56
        second = '00000001' + '0' * 56
        def hold_first():
            with streaming.reading_volume(first):
                ready.set()
                release.wait(5)
        with ThreadPoolExecutor(2) as pool:
            task = pool.submit(hold_first)
            try:
                self.assertTrue(ready.wait(2))
                with streaming.reading_volume(second):
                    self.assertIn(first, streaming._active)
                    self.assertIn(second, streaming._active)
            finally:
                release.set(); task.result()
        self.assertNotIn(first, streaming._active)


if __name__ == '__main__':
    unittest.main()
