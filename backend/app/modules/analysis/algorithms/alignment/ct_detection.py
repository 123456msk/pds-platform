"""CT landmark detector operating on a HU slice, independent of file format."""
import cv2
import numpy as np


def apply_windowing(image, window_center, window_width):
    return np.clip(image, window_center - window_width / 2, window_center + window_width / 2)


def find_femoral_heads_hu(hu_image, pixel_spacing, config, diagnostics=None):
    hu_image = np.asarray(hu_image, dtype=np.float64)
    if hu_image.ndim != 2 or not np.isfinite(hu_image).all() or pixel_spacing <= 0:
        raise ValueError('CT 股骨头检测需要有限的二维 HU 影像和有效间距')
    height, width = hu_image.shape
    if diagnostics is not None:
        diagnostics.update(hu_min=float(hu_image.min()), hu_max=float(hu_image.max()),
                           bone_threshold_hu=config['BONE_THRESHOLD_HU'],
                           pixel_spacing_mm=float(pixel_spacing))
    # --- 骨骼分割 ---
    bone_mask = np.where(hu_image > config['BONE_THRESHOLD_HU'], 255, 0).astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, tuple(config['MORPH_KERNEL_SIZE']))
    cleaned_bone_mask = cv2.morphologyEx(bone_mask, cv2.MORPH_CLOSE, kernel, iterations=config['MORPH_ITERATIONS'])
    contours, _ = cv2.findContours(cleaned_bone_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    bone_fragments = [c for c in contours if cv2.contourArea(c) > config['MIN_BONE_AREA_PIXELS']]
    if diagnostics is not None:
        diagnostics.update(bone_pixels=int(np.count_nonzero(bone_mask)),
                           bone_fragment_count=len(bone_fragments), reason='insufficient_bone_fragments')
    if len(bone_fragments) < 2:
        return None, None

    mid_x = width // 2
    def cx(c):
        m = cv2.moments(c)
        return m['m10'] / m['m00'] if m['m00'] != 0 else None

    left_fragments = [c for c in bone_fragments if (cx(c) and cx(c) < mid_x)]
    right_fragments = [c for c in bone_fragments if (cx(c) and cx(c) >= mid_x)]
    if diagnostics is not None:
        diagnostics.update(left_fragment_count=len(left_fragments), right_fragment_count=len(right_fragments),
                           reason='missing_bilateral_bone')
    if not left_fragments or not right_fragments:
        return None, None

    initial_contours = [max(left_fragments, key=cv2.contourArea), max(right_fragments, key=cv2.contourArea)]
    initial_contours.sort(key=lambda c: cx(c))

    grad_x = cv2.Sobel(hu_image, cv2.CV_64F, 1, 0, ksize=3)
    grad_y = cv2.Sobel(hu_image, cv2.CV_64F, 0, 1, ksize=3)

    # --- 霍夫圆检测 ---
    min_radius_mm, max_radius_mm = config['FEMORAL_HEAD_DIAMETER_MM_RANGE']
    min_radius_px = int((min_radius_mm/2)/pixel_spacing)
    max_radius_px = int((max_radius_mm/2)/pixel_spacing)
    hough_params = dict(config['HOUGH_CIRCLES_PARAMS'])
    hough_params.update({'minRadius': min_radius_px, 'maxRadius': max_radius_px})
    if diagnostics is not None:
        diagnostics.update(radius_pixels=[min_radius_px, max_radius_px], circle_counts=[],
                           reason='no_bilateral_circles')
    hough_input_img = cv2.normalize(apply_windowing(hu_image, *config['BONE_WINDOW_HOUGH']),
                                    None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)

    final_results = []
    for i, contour in enumerate(initial_contours):
        roi_mask = np.zeros((height, width), dtype=np.uint8)
        cv2.drawContours(roi_mask, [contour], -1, 255, thickness=cv2.FILLED)
        hough_roi_img = cv2.bitwise_and(hough_input_img, hough_input_img, mask=roi_mask)
        circles = cv2.HoughCircles(hough_roi_img, cv2.HOUGH_GRADIENT, **hough_params)
        if diagnostics is not None:
            diagnostics['circle_counts'].append(0 if circles is None else len(circles[0]))
        if circles is None:
            continue

        best_circle_info, max_final_energy = None, -np.inf
        for c in circles[0, :]:
            center, radius = (int(c[0]), int(c[1])), int(c[2])

            # 圆周能量计算
            num_points = max(int(2 * np.pi * radius), 8)
            angles = np.linspace(0, 2 * np.pi, num_points)
            px = (center[0] + radius * np.cos(angles)).astype(int)
            py = (center[1] + radius * np.sin(angles)).astype(int)
            valid_idx = (py >= 0) & (py < height) & (px >= 0) & (px < width)
            py, px = py[valid_idx], px[valid_idx]
            if len(px) == 0:
                continue

            vrx, vry = px - center[0], py - center[1]
            nr = np.sqrt(vrx**2 + vry**2)
            vgx, vgy = grad_x[py, px], grad_y[py, px]
            ng = np.sqrt(vgx**2 + vgy**2)
            valid_grad = ng > 1e-6
            dp = np.zeros_like(vrx, dtype=float)
            if np.any(valid_grad):
                dp[valid_grad] = (vrx[valid_grad] * vgx[valid_grad] +
                                  vry[valid_grad] * vgy[valid_grad]) / (nr[valid_grad] * ng[valid_grad])
            rad_sq = np.mean(np.abs(dp)) ** 3

            mags = ng
            std_dev_mags = np.std(mags)
            mean_mags = np.mean(mags)
            coeff_of_variation = std_dev_mags / (mean_mags + 1e-6)
            energy_consistency = 1.0 / (1.0 + coeff_of_variation)

            final_energy = rad_sq * energy_consistency

            if final_energy > max_final_energy:
                max_final_energy = final_energy
                best_circle_info = {'center': center, 'radius': radius, 'contour': contour,
                                    'side': "左侧" if i == 0 else "右侧", 'energy': final_energy}
        
        if best_circle_info:
            final_results.append(best_circle_info)

    if len(final_results) >= 2:
        if diagnostics is not None:
            diagnostics.update(reason='detected', centers=[list(result['center']) for result in final_results])
        return final_results, pixel_spacing
    else:
        return None, None
