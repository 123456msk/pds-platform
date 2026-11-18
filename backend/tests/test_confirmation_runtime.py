from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from fastapi import HTTPException
from app.modules.analysis.artifacts import sha256
from app.modules.analysis.confirmation import validate_for_confirmation


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        paths=['image.nii.gz','wg.nii.gz','pz.nii.gz','tz.nii.gz']
        for path in paths: (self.root/path).write_bytes(b'verified content')
        source={'image':paths[0], 'masks':dict(zip(['wg','pz','tz'],paths[1:])),
                'validation':{'grid':{'size':[1,1,1]},'voxel_counts':{'wg':3,'pz':1,'tz':2}}}
        self.job=SimpleNamespace(volume_id='v01',output_path='analysis/test',result={
            'phase':'segmentation','segmentation':source,
            'artifacts':[{'path':path,'sha256':sha256(self.root/path)} for path in paths]})
        mocked=patch('app.modules.analysis.confirmation.storage.absolute_path',return_value=self.root)
        mocked.start(); self.addCleanup(mocked.stop)

    def test_unchanged_validated_artifacts_do_not_decode_masks_again(self):
        with patch('app.modules.reading.revisions.validate_revision_for_confirmation') as fallback:
            validate_for_confirmation(self.job)
        fallback.assert_not_called()

    def test_changed_bytes_cannot_reuse_geometric_validation(self):
        (self.root/'pz.nii.gz').write_bytes(b'changed bytes')
        with self.assertRaises(HTTPException) as error: validate_for_confirmation(self.job)
        self.assertEqual(error.exception.status_code,409)

    def test_partial_edit_requires_strict_validation(self):
        self.job.result['segmentation']['validation']['topology_valid']=False
        with patch('app.modules.reading.revisions.validate_revision_for_confirmation') as fallback:
            validate_for_confirmation(self.job)
        fallback.assert_called_once_with(self.job)


if __name__ == '__main__': unittest.main()
