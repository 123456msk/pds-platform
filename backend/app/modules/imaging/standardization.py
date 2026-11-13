"""Platform integration of the independently distributable standardizer."""
from hashlib import sha256
from pathlib import Path
from pds_image_standardizer import standardize_nifti
from .spatial import CONTRACT_VERSION, describe_path


def standardize(source: Path, target: Path, metadata: dict | None = None, checkpoint=lambda: None) -> dict:
    record = standardize_nifti(source, target, checkpoint=checkpoint)
    values = dict(metadata or {})
    values.update(schema_version=3, standardization=record, spatial_contract=CONTRACT_VERSION,
        geometry=describe_path(target, values.get('reference_id', '')), shape=record['standard_shape'])
    return values


def standardize_dicom(paths: list[Path], target: Path, checkpoint=lambda: None) -> dict:
    """The web importer and offline batches use the exact same DICOM converter."""
    from pds_image_standardizer.dicom import standardize_dicom as convert
    record = convert(paths, target, checkpoint=checkpoint)
    provenance = ('source_format', 'source_slices', 'volumes', 'fourth_dimension',
                  'reference_id', 'frame_of_reference_uid', 'dicom_intensity')
    return {**{key: record[key] for key in provenance}, 'schema_version': 3,
            'standardization': {key: value for key, value in record.items() if key not in provenance},
            'spatial_contract': CONTRACT_VERSION, 'shape': record['standard_shape'],
            'geometry': describe_path(target, record['reference_id'])}


def file_version(path: Path) -> str:
    stat = path.stat()
    return sha256(f'{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}'.encode()).hexdigest()[:24]


def canonicalize_sitk(image):
    """Use exactly the standalone package's signed permutation for adapters."""
    import nibabel as nib
    import numpy as np
    import SimpleITK as sitk
    from pds_image_standardizer import canonicalize_image
    affine = np.eye(4)
    affine[:3, :3] = np.asarray(image.GetDirection()).reshape(3, 3) @ np.diag(image.GetSpacing())
    affine[:3, 3] = image.GetOrigin()
    source = nib.Nifti1Image(sitk.GetArrayFromImage(image).transpose(2, 1, 0), np.diag([-1., -1., 1., 1.]) @ affine)
    source.header.set_xyzt_units('mm')
    canonical, _ = canonicalize_image(source)
    from .spatial import describe_image
    grid = describe_image(canonical)
    output = sitk.GetImageFromArray(np.ascontiguousarray(np.asanyarray(canonical.dataobj).transpose(2, 1, 0)))
    output.SetOrigin(grid['origin_lps']); output.SetSpacing(grid['spacing_mm']); output.SetDirection(grid['direction_lps'])
    return output
