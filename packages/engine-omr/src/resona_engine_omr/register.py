"""Which reference page a scan page shows, and the affine map between them.

Port of the Kenny template matcher (proven on real DISYPS/CBCL/YSR scans): ORB keypoints
on a grayscale image with strongly saturated pen ink blanked out, brute-force Hamming
matching with Lowe's ratio test, then a RANSAC affine fit. Both images are first scaled to
``feature_width`` so reference pages and scans of any resolution meet at about the same
scale. A scan page is assigned to the best reference page only when that page has at least
``min_inliers`` inliers inside its field area, these are at least ``min_share`` of the
reference keypoints there (a foreign form with the same answer grid still matches the grid),
and it beats the runner-up by ``min_ratio`` (all in :mod:`.calibration`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import cache

import cv2
import numpy as np

from .calibration import Calibration

MAX_ROTATION_DEG = 10.0
SCALE_RANGE = (0.8, 1.25)
"""Sanity bounds of a scanner's affine map; anything outside is a false match."""


@dataclass(frozen=True)
class PageFeatures:
    points: np.ndarray
    """Keypoints in feature-image pixels, shape (n, 2)."""
    descriptors: np.ndarray | None
    scale: float
    """Feature-image pixels per image pixel."""
    size: tuple[int, int]
    """Image width and height in pixels."""


@dataclass(frozen=True)
class Alignment:
    matrix: np.ndarray
    """2x3 affine map from reference-image pixels to scan-image pixels."""
    inliers: int
    """RANSAC inliers inside the reference page's field area."""
    share: float
    """``inliers`` over the reference keypoints inside the field area."""
    residual_px: float
    """Median reprojection error of the inliers, scan pixels."""


@cache
def _orb(n_features: int) -> cv2.ORB:
    return cv2.ORB_create(nfeatures=n_features, scaleFactor=1.2, nlevels=6, fastThreshold=12)


def features(image: np.ndarray, calibration: Calibration) -> PageFeatures:
    height, width = image.shape[:2]
    scale = float(calibration["feature_width"]) / width
    orb = _orb(int(calibration["n_features"]))
    keypoints, descriptors = orb.detectAndCompute(_feature_image(image, scale), None)
    points = np.float32([k.pt for k in keypoints]).reshape(-1, 2)
    return PageFeatures(points=points, descriptors=descriptors, scale=scale, size=(width, height))


def _feature_image(image: np.ndarray, scale: float) -> np.ndarray:
    """Grayscale without strongly saturated blue pen strokes, resized by ``scale``.

    Only clearly saturated blue is blanked (Kenny's CBCL mask), so blue-green print stays
    a feature. Black pen cannot be told from print here; RANSAC treats it as outliers."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    pen = (hue >= 104) & (hue <= 145) & (sat >= 75) & (val <= 235)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray[pen] = 255
    return cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)


def plausible(alignment: Alignment | None, calibration: Calibration) -> bool:
    """Enough inliers, and a large enough share of the reference keypoints, for a match."""
    return (
        alignment is not None
        and alignment.inliers >= float(calibration["min_inliers"])
        and alignment.share >= float(calibration["min_share"])
    )


def align(
    reference: PageFeatures, area: tuple[float, float, float, float], scan: PageFeatures, calibration: Calibration,
) -> Alignment | None:
    """Affine map reference -> scan, or ``None`` when the pages do not plausibly match.

    ``area`` = ``(x0, y0, x1, y1)`` fractions of the reference page; only inliers inside it count,
    so a header two forms share does not make them interchangeable."""
    if reference.descriptors is None or scan.descriptors is None or len(scan.points) < 10:
        return None
    ratio_test = float(calibration["ratio_test"])
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(reference.descriptors, scan.descriptors, k=2)
    good = [m for m, n in (p for p in pairs if len(p) == 2) if m.distance < ratio_test * n.distance]
    if len(good) < 10:
        return None
    src = reference.points[[m.queryIdx for m in good]]
    dst = scan.points[[m.trainIdx for m in good]]
    matrix, mask = cv2.estimateAffine2D(
        src, dst, method=cv2.RANSAC, ransacReprojThreshold=float(calibration["ransac_px"]),
        maxIters=5000, confidence=0.999,
    )
    if matrix is None:
        return None
    sx, sy = math.hypot(matrix[0, 0], matrix[1, 0]), math.hypot(matrix[0, 1], matrix[1, 1])
    rotation = math.degrees(math.atan2(matrix[1, 0], matrix[0, 0]))
    low, high = SCALE_RANGE
    if not (low < sx < high and low < sy < high and abs(rotation) < MAX_ROTATION_DEG):
        return None
    inlier = mask.ravel().astype(bool)
    rw, rh = reference.size[0] * reference.scale, reference.size[1] * reference.scale
    x0, y0, x1, y1 = area

    def within(points: np.ndarray) -> np.ndarray:
        x, y = points[:, 0], points[:, 1]
        return (x >= x0 * rw) & (x <= x1 * rw) & (y >= y0 * rh) & (y <= y1 * rh)

    inside = inlier & within(src)
    available = max(1, int(within(reference.points).sum()))
    projected = cv2.transform(src[inlier].reshape(-1, 1, 2), matrix).reshape(-1, 2)
    residual = float(np.median(np.linalg.norm(projected - dst[inlier], axis=1))) / scan.scale
    full = matrix.astype(np.float64).copy()
    full[:, :2] *= reference.scale / scan.scale
    full[:, 2] /= scan.scale
    return Alignment(matrix=full, inliers=int(inside.sum()), share=float(inside.sum()) / available, residual_px=residual)
