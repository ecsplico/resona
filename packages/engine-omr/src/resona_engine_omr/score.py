"""From ink per cell to probabilities and a field state.

Per page, the ink of each option cell is taken relative to the page's blank-cell baseline
(:func:`blank_baseline`: ink of the cells that are empty for certain) and divided by the page's
ink threshold (a share of the typical mark on that page, after Kenny ``schwelle_triplet``),
so a thin pen, a blurred scan or heavy JPEG do not move the decision. Each option gets a
logistic score ``slope * (min(ink / threshold, saturation) - center)`` and from it an
independent probability ``q`` of being marked; capped, so a filled box does not outvote a
cross next to it (both are marks). Single choice: ``p(option) ∝ q``,
``p(_blank) ∝ Π(1 - q)``, normalized to sum 1, so two marks share the mass and the field is
``multiple``. Multi: ``p = q`` per option. Text: a sigmoid on the ink share of the writing area
(its most inked line band, see :func:`resona_engine_omr.ink.area_ink`).

Parameters come from the calibration (:mod:`.calibration`).
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from resona_job_core.omr import BLANK_KEY, FILLED_KEY

from .calibration import Calibration


def blank_baseline(inks: Sequence[np.ndarray], single: Sequence[bool], calibration: Calibration) -> float:
    """Ink of an empty cell on this page, at most ``baseline_max``.

    Not the median of all cells: on a page where most boxes are crossed (a short form, a
    checkbox list ticked through) that median is itself a mark and crossed boxes read blank.
    The cells that are empty for certain are every option of a single-choice field of two or
    more options but its most inked one; their median is the baseline. A page without such a
    field takes its least inked cells (within ``threshold_min`` of the lowest). A blank cell
    never carries the ink of a mark, so the cap keeps a page whose every cell is crossed from
    reading blank."""
    empty = [np.delete(values, int(values.argmax())) for values, one in zip(inks, single) if one and len(values) >= 2]
    if empty:
        cells = np.concatenate(empty)
    else:
        every = np.concatenate(list(inks)) if len(inks) else np.zeros(0)
        cells = every[every <= every.min() + float(calibration["threshold_min"])] if len(every) else every
    return min(float(np.median(cells)), float(calibration["baseline_max"])) if len(cells) else 0.0


def page_excess(
    inks: Sequence[np.ndarray], single: Sequence[bool], calibration: Calibration,
) -> tuple[float, list[np.ndarray], float]:
    """Blank baseline, baseline-corrected option ink per field and ink threshold of one page
    (one place for the engine and the eval's rescoring)."""
    baseline = blank_baseline(inks, single, calibration)
    excess = [np.maximum(0.0, values - baseline) for values in inks]
    return baseline, excess, page_threshold(excess, calibration)


def page_threshold(excess: Sequence[np.ndarray], calibration: Calibration) -> float:
    """Ink threshold of a page from each choice field's baseline-corrected option ink."""
    low, high = float(calibration["threshold_min"]), float(calibration["threshold_max"])
    maxima = [float(values.max()) for values in excess if len(values) and values.max() > low]
    if not maxima:
        return high
    typical = float(np.median(maxima))
    return float(min(high, max(low, float(calibration["threshold_fraction"]) * typical)))


def marked(excess: np.ndarray, threshold: float, calibration: Calibration) -> np.ndarray:
    """Independent probability per option that it carries a mark."""
    units = np.minimum(excess / threshold, float(calibration["saturation"]))
    return _sigmoid(float(calibration["slope"]) * (units - float(calibration["center"])))


def single_choice(keys: list[str], excess: np.ndarray, threshold: float, calibration: Calibration) -> dict[str, float]:
    q = marked(excess, threshold, calibration)
    weights = np.append(q, np.prod(1.0 - q))
    p = weights / weights.sum()
    return dict(zip([*keys, BLANK_KEY], (float(v) for v in p)))


def multi_choice(keys: list[str], excess: np.ndarray, threshold: float, calibration: Calibration) -> dict[str, float]:
    return dict(zip(keys, (float(v) for v in marked(excess, threshold, calibration))))


def text_filled(share: float, baseline: float, calibration: Calibration) -> dict[str, float]:
    t = float(calibration["text_threshold"])
    score = float(calibration["text_slope"]) * (max(0.0, share - baseline) / t - 1.0)
    return {FILLED_KEY: float(_sigmoid(np.float64(score)))}


def single_state(p: dict[str, float], *, weak_below: float, multiple_above: float) -> tuple[str, str | None]:
    """``(state, chosen option key)``; the key is set only for ``ok``."""
    options = {k: v for k, v in p.items() if k != BLANK_KEY}
    if sum(v > multiple_above for v in options.values()) >= 2:
        return "multiple", None
    best = max(p, key=p.__getitem__)
    if p[best] < weak_below:
        return "weak", None
    if best == BLANK_KEY:
        return "blank", None
    return "ok", best


def multi_state(p: dict[str, float], *, weak_below: float) -> tuple[str, list[str]]:
    """``(state, marked option keys)``; any option between ``1 - weak_below`` and ``weak_below`` is ``weak``."""
    if any(1.0 - weak_below < v < weak_below for v in p.values()):
        return "weak", []
    chosen = [k for k, v in p.items() if v >= weak_below]
    return ("ok", chosen) if chosen else ("blank", [])


def text_state(p: dict[str, float], *, weak_below: float) -> str:
    filled = p[FILLED_KEY]
    if filled >= weak_below:
        return "ok"
    return "blank" if filled <= 1.0 - weak_below else "weak"


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -50, 50)))
