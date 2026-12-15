"""Every tunable of the OMR engine in one versioned dict, so a corpus fit can replace it whole.

:func:`resona_engine_omr.convert_omr` takes ``calibration=`` (default :data:`CALIBRATION`);
``packages/engine-omr/scripts/eval_omr.py --fit`` prints a fitted copy. Bump ``version``
whenever a value changes: it identifies which parameters produced a result.
"""

from __future__ import annotations

from collections.abc import Mapping

Calibration = Mapping[str, float | str]

CALIBRATION: dict[str, float | str] = {
    "version": "4",
    # -- scoring (score.py)
    "shrink": 0.15,
    "text_margin_mm": 1.0,
    "text_line_mm": 8.0,
    "baseline_max": 0.05,
    "slope": 6.0,
    "center": 1.0,
    "saturation": 2.0,
    "threshold_fraction": 0.35,
    "threshold_min": 0.02,
    "threshold_max": 0.08,
    "text_threshold": 0.01,
    "text_slope": 4.0,
    # -- ink (ink.py)
    "reach": 0.3,
    "blue_hue_min": 95,
    "blue_hue_max": 145,
    "blue_sat_min": 30,
    "pen_val_max": 235,
    "paper_tint_sat": 20,
    "tint_hue_min": 80,
    "blue_share": 0.3,
    "paper_sat_margin": 15,
    "paper_hue_margin": 5,
    "black_val_max": 160,
    "black_sat_max": 90,
    "print_gray_max": 180,
    "print_paper_margin": 50,
    # -- page matching (register.py)
    "feature_width": 1400,
    "n_features": 8000,
    "ratio_test": 0.8,
    "ransac_px": 3.0,
    "min_inliers": 40,
    "min_share": 0.025,
    "min_ratio": 1.5,
}
"""Scoring: ``shrink`` share of an answer cell cut away on each side before ink is counted
(printed border); ``text_margin_mm`` fixed margin cut away on each side of a text area (its
printed frame or line), so a short entry at the start of a long writing line still counts;
``text_line_mm`` height of the band in which a text area's ink is measured (its most inked
band: one written line in a box of several lines counts as on a single line); ``baseline_max``
most ink an empty cell is taken to carry (the page's blank baseline is capped there);
``slope``/``center`` logistic score per threshold unit of baseline-corrected ink, 0 at
``center``; ``saturation`` ink/threshold above which more ink adds no evidence;
``threshold_fraction``/``threshold_min``/``threshold_max`` page ink threshold = fraction of the
typical mark (median of the per-field maxima above ``threshold_min``), clamped, pages without
marks get ``threshold_max``; ``text_threshold``/``text_slope`` ink share where a text area
counts as half filled, and the sigmoid slope.

Ink: ``reach`` a stroke piece beside a cell still counts whole when it stays within this share
of the cell's size; ``blue_*`` HSV window of blue ballpoint (OpenCV hue 0..180; ``blue_sat_min``
30 keeps faint violet circles on cream paper); ``pen_val_max`` brightest pen pixel; on blue
tinted paper (median paper hue in ``tint_hue_min``..``blue_hue_max``, saturation >=
``paper_tint_sat``, e.g. the CBCL's) blue pen must also be ``paper_sat_margin`` more saturated
and ``paper_hue_margin`` bluer than the paper; ``auto`` picks blue when blue ink reaches
``blue_share`` of the black ink; ``black_*`` dark, unsaturated pen; reference print = gray below
``min(print_gray_max, paper gray - print_paper_margin)``.

Page matching: ``feature_width`` width both images are resized to for ORB (about 170 dpi on
A4); ``n_features`` ORB keypoints; ``ratio_test`` Lowe ratio; ``ransac_px`` RANSAC reprojection
threshold (feature pixels); a page matches with at least ``min_inliers`` inliers in its field
area that are at least ``min_share`` of the reference keypoints there (synthetic: right page
0.10, a foreign form sharing the answer grid at most 0.013) and beats the runner-up by
``min_ratio``."""

