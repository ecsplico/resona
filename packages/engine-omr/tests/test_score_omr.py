"""Blank baseline and text ink on hand-made ink values (no scan)."""

from __future__ import annotations

import numpy as np
from resona_engine_omr import CALIBRATION, ink, score
from resona_job_core.omr import BLANK_KEY


def test_page_with_most_boxes_crossed_keeps_its_marks():
    """Four two-option fields, three crossed: the median of all cells is a mark, the empty
    options are not."""
    inks = [np.array([0.30, 0.01]), np.array([0.02, 0.28]), np.array([0.31, 0.02]), np.array([0.01, 0.0])]
    baseline = score.blank_baseline(inks, [True] * 4, CALIBRATION)
    assert baseline < 0.03
    excess = [np.maximum(0.0, v - baseline) for v in inks]
    threshold = score.page_threshold(excess, CALIBRATION)
    states = [
        score.single_state(score.single_choice(["a", "b"], e, threshold, CALIBRATION), weak_below=0.8, multiple_above=0.5)
        for e in excess
    ]
    assert states == [("ok", "a"), ("ok", "b"), ("ok", "a"), ("blank", None)]


def test_checkbox_page_takes_its_least_inked_cells():
    """Multi-choice boxes, five of six ticked: the median and the lower quartile are marks, the
    one empty box is paper."""
    inks = [np.array([0.3, 0.01, 0.3, 0.32]), np.array([0.31, 0.29])]
    assert np.percentile(np.concatenate(inks), 25) > 0.1
    assert score.blank_baseline(inks, [False, False], CALIBRATION) < 0.02


def test_page_with_every_box_ticked_does_not_read_blank():
    inks = [np.array([0.6, 0.62, 0.65]), np.array([0.61])]
    assert score.blank_baseline(inks, [False, True], CALIBRATION) == CALIBRATION["baseline_max"]


def test_short_entry_at_the_start_of_a_long_writing_line_counts():
    """133 mm line at 200 dpi: an entry in its first 15 mm is inside the text area."""
    pen = np.zeros((60, 1050), bool)
    pen[20:40, 12:110] = True
    share = ink.area_ink(pen, (0, 0, 1050, 60), _mm("text_margin_mm"), _mm("text_line_mm"))
    assert share > 0.02
    assert score.text_filled(share, 0.0, CALIBRATION)["filled"] > 0.9
    assert BLANK_KEY not in score.text_filled(share, 0.0, CALIBRATION)


def test_one_line_written_in_a_large_free_text_box_counts():
    """180 x 50 mm box, one short line of writing: the whole-box share is below the text threshold."""
    pen = np.zeros((394, 1417), bool)
    pen[40:70, 30:400:3] = True
    assert pen.mean() < CALIBRATION["text_threshold"]
    share = ink.area_ink(pen, (0, 0, 1417, 394), _mm("text_margin_mm"), _mm("text_line_mm"))
    assert score.text_filled(share, 0.0, CALIBRATION)["filled"] > 0.9


def _mm(key: str) -> int:
    return round(float(CALIBRATION[key]) * ink.PX_PER_MM_200DPI)
