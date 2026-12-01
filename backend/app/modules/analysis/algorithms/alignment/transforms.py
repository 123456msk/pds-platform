"""Explicit LPS transforms shared by registration, masks and the reader."""
import numpy as np
import SimpleITK as sitk
from app.modules.analysis.contracts import AnalysisError


def grid_matrix(image: sitk.Image) -> np.ndarray:
    result = np.eye(4)
    result[:3, :3] = np.asarray(image.GetDirection()).reshape(3, 3) @ np.diag(image.GetSpacing())
    result[:3, 3] = image.GetOrigin()
    return result


def reference_grid(geometry: dict) -> sitk.Image:
    """Create a mask target grid from its header without decoding image pixels."""
    image = sitk.Image(geometry['shape'], sitk.sitkUInt8)
    image.SetOrigin(geometry['origin_lps'])
    image.SetSpacing(geometry['spacing_mm'])
    image.SetDirection(geometry['direction_lps'])
    return image


def affine_transform(matrix: np.ndarray) -> sitk.AffineTransform:
    value = np.asarray(matrix, dtype=np.float64)
    if value.shape != (4, 4) or not np.isfinite(value).all() or not np.allclose(value[3], [0, 0, 0, 1]) or abs(np.linalg.det(value[:3, :3])) < 1e-12:
        raise AnalysisError('配准空间变换无效')
    transform = sitk.AffineTransform(3)
    transform.SetMatrix(value[:3, :3].ravel().tolist())
    transform.SetTranslation(value[:3, 3].tolist())
    return transform


def transform_matrix(transform: sitk.Transform) -> np.ndarray:
    origin = np.asarray(transform.TransformPoint((0., 0., 0.)))
    result = np.eye(4)
    result[:3, 3] = origin
    for axis in range(3):
        point = np.eye(3)[axis]
        result[:3, axis] = np.asarray(transform.TransformPoint(point.tolist())) - origin
    # A future deformable model must supply its field; never publish a fake
    # affine approximation for a non-linear transform.
    for point in [(19., -37., 83.), (-11., 7., 43.)]:
        if not np.allclose(transform.TransformPoint(point), (result @ [*point, 1])[:3], atol=1e-5, rtol=0):
            raise AnalysisError('非线性配准需要独立形变场，不能用线性空间矩阵替代')
    affine_transform(result)
    return result


def landmark_world_transform(mri: sitk.Image, ct: sitk.Image, pixel_affine: np.ndarray) -> np.ndarray:
    """Map MRI ROI voxel edges to CT ROI edges, preserving physical geometry.

    The legacy two-landmark method estimates in-plane similarity. Its explicit
    z assumption is now an affine of the two reviewed slab boundaries, rather
    than copying slice arrays and attaching unrelated metadata afterwards.
    """
    pixels = np.eye(4)
    pixels[:2, :2] = pixel_affine[:, :2]
    pixels[:2, 3] = pixel_affine[:, 2]
    scale = ct.GetSize()[2] / mri.GetSize()[2]
    pixels[2, 2], pixels[2, 3] = scale, (scale - 1.) / 2.
    return grid_matrix(ct) @ pixels @ np.linalg.inv(grid_matrix(mri))


def sample_mask(mask: sitk.Image, reference: sitk.Image, target_to_source: sitk.Transform, *, canonical=False) -> sitk.Image:
    """Sample on the target grid using ITK's output-to-input transform."""
    # The centroid CT/PET algorithm resolves ties on an LPS-oriented source,
    # whereas the original DWI/ADC registration samples the native MRI order.
    sampling_mask = sitk.DICOMOrient(mask, 'LPS') if canonical else mask
    return sitk.Resample(sampling_mask, reference, target_to_source, sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)


def resample_mask(mask: sitk.Image, reference: sitk.Image, source_to_target: np.ndarray) -> sitk.Image:
    # ITK resampling takes output/fixed -> input/moving, the inverse of the
    # source -> target matrix recorded in the manifest.
    # A canonical sampling order also makes nearest-neighbour ties independent
    # of whether an equivalent input was stored with reversed voxel axes.
    return sample_mask(mask, reference, affine_transform(np.linalg.inv(source_to_target)), canonical=True)


def spatial_link(reference_id: str, to_reference: np.ndarray, method: str, source_reference_id='') -> dict:
    matrix = np.asarray(to_reference).tolist()
    return {'reference_id': reference_id, 'to_reference_lps': matrix,
        'transform_chain': [{'method': method, 'from_reference_id': source_reference_id,
            'to_reference_id': reference_id, 'direction': 'source_LPS_mm_to_reference_LPS_mm', 'matrix': matrix}]}
