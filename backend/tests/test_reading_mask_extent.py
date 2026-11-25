"""Saved WG extents use each result modality's own axial grid."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import nibabel as nib
import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.imaging.spatial import describe_image
from app.modules.reading import api, mask_extent


def save(path, values, affine):
    image = nib.Nifti1Image(values, affine)
    image.header.set_xyzt_units('mm')
    nib.save(image, path)
    return describe_image(image)


class ReadingMaskExtentTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'wg.nii.gz'

    def test_native_non_z_axial_range_scans_multiple_slabs(self):
        affine = [[0, -1, 0, 0], [0, 0, -1, 0], [2, 0, 0, 0], [0, 0, 0, 1]]
        pixels = np.zeros((35, 512, 91), dtype=np.uint8)
        pixels[3, 1, 2] = 1
        pixels[13, -1, -1] = 1
        geometry = save(self.path, pixels, affine)
        with patch.object(nib.arrayproxy.ArrayProxy, '__array__', side_effect=AssertionError('loaded full volume')):
            self.assertEqual(mask_extent.prostate_slice_range(geometry, self.path),
                {'axis': 0, 'count': 35, 'range': {'start': 3, 'end': 13}})

    def test_empty_mask_is_cached_and_file_version_invalidates_range(self):
        affine = np.diag([-1., -1., -2., 1.])
        pixels = np.zeros((5, 8, 12), dtype=np.uint8)
        geometry = save(self.path, pixels, affine)
        self.assertEqual(mask_extent.prostate_slice_range(geometry, self.path),
            {'axis': 2, 'count': 12, 'range': None})
        with patch.object(mask_extent.nib, 'load', side_effect=AssertionError('scanned a cached mask')):
            self.assertIsNone(mask_extent.prostate_slice_range(geometry, self.path)['range'])
        modified = self.path.stat().st_mtime_ns + 1_000_000_000
        pixels[1, 1, 6] = 1
        save(self.path, pixels, affine)
        os.utime(self.path, ns=(modified, modified))
        self.assertEqual(mask_extent.prostate_slice_range(geometry, self.path)['range'], {'start': 6, 'end': 6})

    def test_endpoint_matches_modality_and_protects_revision_and_grid(self):
        affine = np.diag([-1., -1., -2., 1.])
        image = np.zeros((5, 8, 12), dtype=np.uint8)
        save(self.root / 'image.nii', image, affine)
        rows = []
        for kind, position in [('ct', 2), ('pet', 7)]:
            mask = image.copy()
            mask[1, 1, position] = 1
            relative = f'{kind}_wg.nii.gz'
            save(self.root / relative, mask, affine)
            rows.append({'kind': kind, 'image': 'image.nii', 'masks': {'wg': relative}})
        job = SimpleNamespace(status='succeeded', examination_id=3, volume_id='lab', output_path='case',
            result={'phase': 'alignment', 'alignment': rows, 'revision': {'id': 'edited'}})
        app = FastAPI()
        app.include_router(api.router, prefix='/api')
        app.dependency_overrides[api.clinical] = lambda: object()
        app.dependency_overrides[api.db_session] = lambda: SimpleNamespace(get=lambda *_: job)
        with (TestClient(app) as client, patch.object(api, 'exam_record'),
              patch.object(api.storage, 'absolute_path', return_value=self.root)):
            for kind, position in [('ct', 2), ('pet', 7)]:
                endpoint = f'/api/examinations/3/reading/jobs/11/{kind}/prostate-range'
                result = client.get(endpoint, params={'mask_revision': 'edited'})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()['range'], {'start': position, 'end': position})
                self.assertEqual(client.get(endpoint).status_code, 409)
            shifted = affine.copy()
            shifted[2, 3] = 2
            save(self.root / 'pet_wg.nii.gz', image, shifted)
            self.assertEqual(client.get(endpoint, params={'mask_revision': 'edited'}).status_code, 422)
            job.result = {'phase': 'segmentation', 'segmentation': {**rows[0], 'kind': 't2w'}}
            first = client.get('/api/examinations/3/reading/jobs/11/t2w/prostate-range')
            self.assertEqual(first.json()['range'], {'start': 2, 'end': 2})


if __name__ == '__main__':
    unittest.main()
