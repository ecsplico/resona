"""Pen ink on an aligned scan page: colour masks, print removal and ink per answer cell.

The scan is warped onto a *canvas*: the reference page's geometry at the scan's own
resolution, so cell boxes (fractions of the reference page) become canvas pixels and no
pen detail is lost to downscaling. HSV masks keep the pen colour (port of Kenny
``tinte.py``), relative to the paper so tinted paper is not read as ink; for dark pens the
(slightly dilated) print of the reference page is masked out.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from .calibration import Calibration

REFERENCE_WIDTH_200DPI = 1654
"""A4 width at 200 dpi; pixel sizes below are given for it and scaled with the canvas."""
PX_PER_MM_200DPI = 200 / 25.4
"""Pixels per millimetre at 200 dpi; times :attr:`Canvas.px` gives canvas pixels per mm."""
ANGLE_BINS = 12
"""Directions around a cell centre checked for an open circle."""
SURROUND_BINS = 10
"""Directions that must hold pen pixels for the centre to count as circled."""
RING_REACH = 1.0
"""Outer radius of the ring searched for a circle, in cell sizes (the larger side)."""
CENTRE_MARGIN = 0.15
"""A small stroke counts whole for a cell when its centroid lies in the cell widened by this
share of the cell's short side (a cross on the gap between two boxes)."""


@dataclass(frozen=True)
class Canvas:
    image: np.ndarray
    """Scan warped onto the reference page geometry (BGR)."""
    print_mask: np.ndarray
    """Dilated print of the reference page (bool), where pen ink cannot be told apart."""
    zoom: float
    """Canvas pixels per reference-image pixel."""
    to_scan: np.ndarray
    """2x3 affine map canvas pixels -> scan pixels."""
    print_radius: int
    """Dilation of the print mask, canvas pixels."""

    @property
    def px(self) -> float:
        """Canvas pixels per pixel of a 200-dpi A4 page."""
        return self.image.shape[1] / REFERENCE_WIDTH_200DPI

    def join(self, pen: str) -> int:
        """Closing size that rejoins a stroke: 5 px at 200 dpi, plus the gap print removal cuts
        into dark strokes (the dilated print line, about 3 px of print at 200 dpi)."""
        size = 5 * self.px
        if pen != "blue":
            size += 2 * self.print_radius + 3 * self.px
        return max(3, round(size)) | 1


def canvas(
    scan: np.ndarray, reference: np.ndarray, matrix: np.ndarray, residual_px: float, calibration: Calibration,
) -> Canvas:
    """Warp ``scan`` onto the reference page; ``matrix`` maps reference pixels to scan pixels.

    The reference print is what is clearly darker than the reference paper (its median gray),
    so a reference page cut from a tinted scan does not count as print everywhere."""
    zoom = math.sqrt(abs(float(np.linalg.det(matrix[:, :2]))))
    ref_h, ref_w = reference.shape[:2]
    size = (max(1, round(ref_w * zoom)), max(1, round(ref_h * zoom)))
    to_scan = matrix.copy()
    to_scan[:, :2] /= zoom
    image = cv2.warpAffine(
        scan, to_scan, size, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255),
    )
    gray = cv2.cvtColor(cv2.resize(reference, size, interpolation=cv2.INTER_LINEAR), cv2.COLOR_BGR2GRAY)
    limit = min(float(calibration["print_gray_max"]), float(np.median(gray)) - float(calibration["print_paper_margin"]))
    radius = max(1, round(size[0] / REFERENCE_WIDTH_200DPI + residual_px))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    printed = cv2.dilate((gray < limit).astype(np.uint8), kernel) > 0
    return Canvas(image=image, print_mask=printed, zoom=zoom, to_scan=to_scan, print_radius=radius)


def pen_masks(image: np.ndarray, printed: np.ndarray, calibration: Calibration) -> dict[str, np.ndarray]:
    """Boolean pen masks per colour.

    ``blue``: ballpoint blue (Kenny ``blau`` widened toward violet, since thin strokes lose
    saturation to blur and JPEG chroma subsampling); hue alone tells it from black print, so
    print is not removed and strokes over printed digits keep their pixels. On tinted paper
    (the CBCL's light blue) the paper and its blue-green print fall in that window too, so blue
    must then also be clearly more saturated and bluer than the paper (Kenny's CBCL mask).
    ``black``: dark and unsaturated, print removed (black on black print is invisible).
    ``any``: dark with print removed, or clearly more coloured than the paper."""
    c = calibration
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    hue, sat, val = (hsv[..., i].astype(np.int16) for i in range(3))
    paper = ~printed & (val > np.percentile(val, 25))
    paper_hue = float(np.median(hue[paper])) if paper.any() else 0.0
    paper_sat = float(np.median(sat[paper])) if paper.any() else 0.0
    sat_min, hue_min = float(c["blue_sat_min"]), float(c["blue_hue_min"])
    coloured_min = sat_min
    blue_paper = float(c["tint_hue_min"]) <= paper_hue <= float(c["blue_hue_max"])
    if paper_sat >= float(c["paper_tint_sat"]) and blue_paper:
        sat_min = max(sat_min, paper_sat + float(c["paper_sat_margin"]))
        coloured_min = sat_min
        hue_min = max(hue_min, paper_hue + float(c["paper_hue_margin"]))
    bright = val <= float(c["pen_val_max"])
    blue = (hue >= hue_min) & (hue <= float(c["blue_hue_max"])) & (sat >= sat_min) & bright
    clean = ~printed
    black = (val <= float(c["black_val_max"])) & (sat <= float(c["black_sat_max"])) & clean
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    coloured = (sat >= coloured_min) & bright
    return {"blue": blue, "black": black, "any": ((gray < 150) & clean) | coloured}


def inner(cell: tuple[int, int, int, int], shrink: float) -> tuple[int, int, int, int]:
    """``cell`` (x, y, w, h) shrunk by ``shrink`` of its size on every side."""
    x, y, w, h = cell
    dx, dy = round(w * shrink), round(h * shrink)
    return x + dx, y + dy, max(1, w - 2 * dx), max(1, h - 2 * dy)


def resolve_pen(
    masks: dict[str, np.ndarray], cells: list[tuple[int, int, int, int]], shrink: float, min_px: float,
    calibration: Calibration,
) -> str:
    """``auto``: blue when blue ink in the cells reaches ``blue_share`` of the black ink (a dull
    violet pen also passes the black mask, black pen almost never the blue one), black when
    they hold black ink, else any."""
    totals = {}
    for name in ("blue", "black"):
        totals[name] = sum(int(_window(masks[name], inner(cell, shrink)).sum()) for cell in cells)
    if totals["blue"] >= min_px and totals["blue"] >= float(calibration["blue_share"]) * totals["black"]:
        return "blue"
    if totals["black"] >= min_px:
        return "black"
    return "any"


def cell_ink(
    pen: np.ndarray, cells: list[tuple[int, int, int, int]], *, shrink: float, reach: float, px: float, join: int,
) -> np.ndarray:
    """Pen ink per cell, in units of the cell's short side squared (Kenny ``tinte_triplet``).

    Normalizing by the short side, not the area, keeps a cross in a tall cell (DISYPS: one
    cell per column spans the whole item row) as strong as in a square one.

    Strokes are joined by a closing of ``join`` pixels (rejoining strokes print removal cut).
    A ring (a circle, closed by the joining: its filled outline at least twice its pen pixels)
    no larger than about two cells that encloses exactly one cell centre counts whole for
    that cell (YSR circles around a digit reach into the next digit's box). Other small
    strokes (a cross, a dot) count whole for the nearest cell whose box, widened by
    :data:`CENTRE_MARGIN`, holds their centroid; so a cross whose leg spills over counts once.
    Small strokes centred beside every box (handwriting next to the cells, arcs of a broken
    circle) go on with the large ones. A
    larger joined stroke is split again without the closing (two circles in adjacent rows that
    the closing merged). Circles that still touch are taken apart by their holes: a hole of
    about a cell's size around exactly one cell centre gives that cell the pen pixels next to
    the hole. Open circles are found by angle: a cell whose centre the remaining pen pixels
    surround in at least :data:`SURROUND_BINS` of :data:`ANGLE_BINS` directions gets the
    pixels around it that lie nearer its centre than any other. What is left is split by
    nearest cell: a piece centred on its cell counts whole, any other piece (a stroke passing
    by) only with its pixels inside the cell's inner area, the cell shrunk by ``shrink``."""
    ink = np.zeros(len(cells), np.float64)
    if not cells:
        return ink
    raw = pen.astype(np.uint8)
    boxes = np.float64(cells)
    centers = boxes[:, :2] + boxes[:, 2:] / 2
    limits = 2.2 * np.median(boxes[:, 2]), 2.2 * np.median(boxes[:, 3])
    min_px = max(4, round(8 * px * px))

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (join, join))
    joined = cv2.morphologyEx(raw, cv2.MORPH_CLOSE, kernel)
    large = _assign_small(joined, raw, centers, boxes, limits, min_px, ink)
    if large.any():
        large = _assign_small(large, large, centers, boxes, limits, min_px, ink)
    if large.any():
        large = _assign_holes(large, kernel, centers, boxes, limits, max(2, round(5 * px)), ink)
    if large.any():
        large = _assign_surrounded(large, centers, boxes, ink)
    if large.any():
        _assign_pieces(large, centers, boxes, cells, shrink, reach, ink)
    return ink / np.minimum(boxes[:, 2], boxes[:, 3]) ** 2


def _assign_holes(
    large: np.ndarray,
    kernel: np.ndarray,
    centers: np.ndarray,
    boxes: np.ndarray,
    limits: tuple[float, float],
    band: int,
    ink: np.ndarray,
) -> np.ndarray:
    """Give each cell whose centre lies in a cell-sized hole of the (re-joined) large strokes
    the pen pixels within ``band`` of that hole; return the pen pixels left over."""
    rest = large.copy()
    joined = cv2.morphologyEx(large, cv2.MORPH_CLOSE, kernel)
    contours, hierarchy = cv2.findContours(joined, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return rest
    least = 0.4 * np.median(boxes[:, 2]), 0.4 * np.median(boxes[:, 3])
    height, width = large.shape
    ring = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * band + 1, 2 * band + 1))
    for contour, (_, _, _, parent) in zip(contours, hierarchy[0]):
        if parent < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if not (least[0] <= w <= limits[0] and least[1] <= h <= limits[1]):
            continue
        inside = [
            j for j in range(len(centers))
            if x <= centers[j, 0] < x + w and y <= centers[j, 1] < y + h
            and cv2.pointPolygonTest(contour, (float(centers[j, 0]), float(centers[j, 1])), False) >= 0
        ]
        if len(inside) != 1:
            continue
        x0, y0 = max(0, x - band), max(0, y - band)
        x1, y1 = min(width, x + w + band), min(height, y + h + band)
        hole = np.zeros((y1 - y0, x1 - x0), np.uint8)
        cv2.drawContours(hole, [contour], -1, 1, thickness=cv2.FILLED, offset=(-x0, -y0))
        near = (cv2.dilate(hole, ring) > 0) & (rest[y0:y1, x0:x1] > 0)
        ink[inside[0]] += int(near.sum())
        rest[y0:y1, x0:x1][near] = 0
    return rest


def _assign_surrounded(large: np.ndarray, centers: np.ndarray, boxes: np.ndarray, ink: np.ndarray) -> np.ndarray:
    """Give each cell whose centre the pen pixels of ``large`` surround (an open circle) the
    pixels in its ring that lie nearer its centre than any other cell's; return the rest."""
    ys, xs = np.nonzero(large)
    if not len(xs):
        return large
    points = np.stack([xs, ys], axis=1).astype(np.float64)
    # Distance in cell units (the larger cell side), so wide and tall cells compare fairly.
    scale = np.maximum(boxes[:, 2], boxes[:, 3])
    rest = large.copy()
    for j in range(len(centers)):
        offset = points - centers[j]
        distance = np.hypot(offset[:, 0], offset[:, 1]) / scale[j]
        ring = (distance >= 0.25) & (distance <= RING_REACH)
        if not ring.any():
            continue
        angles = np.arctan2(offset[ring, 1], offset[ring, 0])
        bins = np.unique(((angles + np.pi) / (2 * np.pi) * ANGLE_BINS).astype(int) % ANGLE_BINS)
        if len(bins) < SURROUND_BINS:
            continue
        others = np.delete(np.arange(len(centers)), j)
        candidates = points[ring]
        if len(others):
            other = np.hypot(
                candidates[:, None, 0] - centers[None, others, 0], candidates[:, None, 1] - centers[None, others, 1],
            ) / scale[None, others]
            candidates = candidates[distance[ring] < other.min(axis=1)]
        take = candidates.astype(np.int64)
        ink[j] += int((rest[take[:, 1], take[:, 0]] > 0).sum())
        rest[take[:, 1], take[:, 0]] = 0
    return rest


def _assign_pieces(
    large: np.ndarray,
    centers: np.ndarray,
    boxes: np.ndarray,
    cells: list[tuple[int, int, int, int]],
    shrink: float,
    reach: float,
    ink: np.ndarray,
) -> None:
    """Split the pixels of large strokes by nearest cell centre and add each piece to its cell:
    whole when the piece is centred on the cell and stays within ``reach`` of it, else
    only its pixels inside the cell's inner area."""
    left = max(0, int((boxes[:, 0] - reach * boxes[:, 2]).min()))
    top = max(0, int((boxes[:, 1] - reach * boxes[:, 3]).min()))
    right = int((boxes[:, 0] + (1 + reach) * boxes[:, 2]).max()) + 1
    bottom = int((boxes[:, 1] + (1 + reach) * boxes[:, 3]).max()) + 1
    ys, xs = np.nonzero(large[top:bottom, left:right])
    points = np.stack([xs + left, ys + top], axis=1).astype(np.float64)
    offset = np.abs(points[:, None, :] - centers[None, :, :])
    near = (offset[..., 0] <= 1.8 * boxes[:, 2]) & (offset[..., 1] <= 1.0 * boxes[:, 3])
    distance = np.where(near, np.hypot(offset[..., 0], offset[..., 1]), np.inf)
    nearest = distance.argmin(axis=1)
    assigned = np.isfinite(distance.min(axis=1))
    for j, cell in enumerate(cells):
        piece = points[assigned & (nearest == j)]
        if not len(piece):
            continue
        bx, by, bw, bh = boxes[j]
        rx, ry = reach * bw, reach * bh
        cx, cy = piece.mean(axis=0)
        (x0, y0), (x1, y1) = piece.min(axis=0), piece.max(axis=0)
        centred = bx <= cx <= bx + bw and by <= cy <= by + bh
        within = x0 >= bx - rx and x1 <= bx + bw + rx and y0 >= by - ry and y1 <= by + bh + ry
        if centred and within:
            ink[j] += len(piece)
            continue
        ix, iy, iw, ih = inner(cell, shrink)
        ink[j] += int(((piece[:, 0] >= ix) & (piece[:, 0] < ix + iw) & (piece[:, 1] >= iy) & (piece[:, 1] < iy + ih)).sum())


def _assign_small(
    shapes: np.ndarray,
    raw: np.ndarray,
    centers: np.ndarray,
    boxes: np.ndarray,
    limits: tuple[float, float],
    min_px: int,
    ink: np.ndarray,
) -> np.ndarray:
    """Add the pen pixels (``raw``) of each ring or small connected shape centred on a cell
    to that cell in ``ink``; return the pen pixels of the other shapes (uint8 mask): large
    ones, and small ones centred beside every cell (handwriting next to the boxes, the arcs
    of a broken circle), which the later steps only count where they surround or enter a cell."""
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(shapes, connectivity=8)
    pen = raw > 0
    pixels = np.bincount(labels[pen].ravel(), minlength=count)
    large = np.zeros(count, bool)
    for c in range(1, count):
        if pixels[c] < min_px:
            continue
        x, y, w, h = stats[c, :4]
        if w > limits[0] or h > limits[1]:
            large[c] = True
            continue
        enclosed = _ring_encloses(labels[y:y + h, x:x + w] == c, centers - (x, y), pixels[c])
        if len(enclosed) == 1:
            ink[enclosed[0]] += pixels[c]
            continue
        cx, cy = centroids[c]
        mx = CENTRE_MARGIN * np.minimum(boxes[:, 2], boxes[:, 3])
        inside = np.nonzero(
            (boxes[:, 0] - mx <= cx) & (cx <= boxes[:, 0] + boxes[:, 2] + mx)
            & (boxes[:, 1] - mx <= cy) & (cy <= boxes[:, 1] + boxes[:, 3] + mx)
        )[0]
        if not len(inside):
            large[c] = True
            continue
        j = int(inside[np.hypot(*(centers[inside] - centroids[c]).T).argmin()])
        ink[j] += pixels[c]
    return (pen & large[labels]).astype(np.uint8)


def _ring_encloses(shape: np.ndarray, centers: np.ndarray, pen_px: int) -> list[int]:
    """Indices of the ``centers`` (shape-local pixels) inside ``shape``'s filled outline, when
    the shape is a ring: the filled outline at least twice its pen pixels. Else empty."""
    height, width = shape.shape
    inside = np.flatnonzero(
        (centers[:, 0] >= 0) & (centers[:, 0] < width) & (centers[:, 1] >= 0) & (centers[:, 1] < height)
    )
    if not len(inside):
        return []
    contours, _ = cv2.findContours(shape.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros((height, width), np.uint8)
    cv2.drawContours(filled, contours, -1, 1, thickness=cv2.FILLED)
    if int(filled.sum()) < 2 * pen_px:
        return []
    return [int(j) for j in inside if filled[int(centers[j, 1]), int(centers[j, 0])]]


def area_ink(pen: np.ndarray, box: tuple[int, int, int, int], margin: int, line: int) -> float:
    """Share of pen pixels in the most inked band ``line`` pixels high of ``box``, without a
    fixed ``margin`` of pixels on every side (text fields: is anything written?).

    A fixed margin, not a share of the size: a share of a long writing line cuts away
    centimetres, and with them a short entry at its start; the margin never takes more than a
    quarter of a side. The band, not the whole box: one written line in a free-text box of
    several lines is as clear as one on a single writing line."""
    x, y, w, h = box
    dx, dy = min(margin, w // 4), min(margin, h // 4)
    window = _window(pen, (x + dx, y + dy, max(1, w - 2 * dx), max(1, h - 2 * dy)))
    if not window.size:
        return 0.0
    rows = np.concatenate(([0], np.cumsum(window.sum(axis=1, dtype=np.int64))))
    band = max(1, min(line, window.shape[0]))
    return float((rows[band:] - rows[:-band]).max()) / (band * window.shape[1])


def _window(image: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = box
    height, width = image.shape[:2]
    x0, y0 = min(max(0, x), width), min(max(0, y), height)
    return image[y0:min(height, max(y0, y + h)), x0:min(width, max(x0, x + w))]
