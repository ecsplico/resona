"""Evaluate (and fit) the OMR calibration on a corpus of form packages with known answers.

A corpus is a directory of ``<name>.zip`` (an ``omr`` job input) next to ``<name>.truth.json``:
``{field_id: value | null | {"value": value | null, "kind": str}}``. ``null`` means the field
was left blank; ``kind`` labels a field for the per-kind table (``double``: two marks, the
right answer is ``multiple``; anything else is right when read ``ok`` with ``value``, or
``blank`` for null). Fields not in the truth file are ignored (the other forms in the zip).

    uv run python packages/engine-omr/scripts/eval_omr.py --synthetic 20
    uv run python packages/engine-omr/scripts/eval_omr.py --corpus /path/to/private/corpus
    uv run python packages/engine-omr/scripts/eval_omr.py --corpus DIR --fit

Reports the share of marked fields read right (``ok`` with the true value), the wrong-``ok``
rate (``ok`` with any other value: the number that must stay 0), the share of ``weak``,
``multiple`` and ``blank`` outcomes, the Brier score and the expected calibration error (top
``p`` against being right, 10 bins) over single-choice fields. ``--fit`` re-scores the
measured ink (no second image pass) over a grid of ``slope``, ``center`` and
``threshold_fraction`` and prints the calibration with the lowest Brier score among those
without a wrong ``ok`` (never fit on a real corpus alone: check the synthetic corpus too).
``--calibration FILE`` overrides values (JSON) before evaluating.

The synthetic corpus is generated in memory with the test generator
(``tests/_support/omr_synthetic.py``): blue/black marks, double marks, corrections, spills,
scanner distortions. Nothing is written; real corpora stay outside the repo, and only
counts are printed, never field content.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from resona_engine_omr import CALIBRATION, convert_omr, score
from resona_engine_omr.calibration import Calibration
from resona_job_core.omr import BLANK_KEY, option_key
from resona_job_core.options import OmrOptions

SUPPORT = Path(__file__).resolve().parents[1] / "tests" / "_support"
DOUBLE = "double"


@dataclass(frozen=True)
class Truth:
    value: object
    kind: str


@dataclass
class Sample:
    """One evaluated zip: the result fields and the truth for the fields it has."""

    name: str
    fields: dict[str, dict]
    truth: dict[str, Truth]


@dataclass
class Report:
    outcomes: Counter = field(default_factory=Counter)
    kinds: Counter = field(default_factory=Counter)
    brier: list[float] = field(default_factory=list)
    confidence: list[tuple[float, bool]] = field(default_factory=list)

    @property
    def wrong_ok(self) -> int:
        return self.outcomes["ok_wrong"]

    def summary(self) -> dict[str, float | int]:
        marked = self.outcomes["marked"]
        total = self.outcomes["fields"]
        ok = self.outcomes["ok_right"] + self.outcomes["ok_wrong"]
        return {
            "fields": total,
            "marked": marked,
            "accuracy_marked": _share(self.outcomes["marked_right"], marked),
            "ok": ok,
            "wrong_ok": self.wrong_ok,
            "wrong_ok_rate": _share(self.wrong_ok, ok),
            **{f"share_{state}": _share(self.outcomes[f"state_{state}"], total)
               for state in ("ok", "weak", "multiple", "blank", "unaligned")},
            "brier": round(float(np.mean(self.brier)), 4) if self.brier else 0.0,
            "ece": round(_ece(self.confidence), 4),
        }


def _share(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def _ece(confidence: list[tuple[float, bool]], bins: int = 10) -> float:
    if not confidence:
        return 0.0
    p = np.array([c for c, _ in confidence])
    right = np.array([r for _, r in confidence], dtype=np.float64)
    index = np.minimum((p * bins).astype(int), bins - 1)
    return float(sum(abs(p[index == b].mean() - right[index == b].mean()) * (index == b).sum()
                     for b in range(bins) if (index == b).any()) / len(p))


def _parse_truth(document: dict) -> dict[str, Truth]:
    out = {}
    for key, entry in document.items():
        if isinstance(entry, dict):
            out[key] = Truth(entry.get("value"), entry.get("kind") or ("marked" if entry.get("value") is not None else "blank"))
        else:
            out[key] = Truth(entry, "marked" if entry is not None else "blank")
    return out


def evaluate(samples: list[Sample], *, options: OmrOptions) -> Report:
    report = Report()
    for sample in samples:
        for key, truth in sample.truth.items():
            result = sample.fields.get(key)
            if result is None:
                continue
            _count(report, result, truth)
            if result["state"] != "unaligned" and BLANK_KEY in result["p"] and truth.kind != DOUBLE:
                _probability(report, result["p"], truth)
    return report


def _count(report: Report, result: dict, truth: Truth) -> None:
    state, value = result["state"], result["value"]
    report.outcomes["fields"] += 1
    report.outcomes[f"state_{state}"] += 1
    if truth.kind == DOUBLE:
        right = state == "multiple"
    elif truth.value is None:
        right = state == "blank"
    else:
        report.outcomes["marked"] += 1
        right = state == "ok" and value == truth.value
        report.outcomes["marked_right"] += right
    if state == "ok":
        report.outcomes["ok_right" if value == truth.value and truth.kind != DOUBLE else "ok_wrong"] += 1
    report.kinds[(truth.kind, state, "right" if right else "other")] += 1


def _probability(report: Report, p: dict[str, float], truth: Truth) -> None:
    target = BLANK_KEY if truth.value is None else option_key(truth.value)
    report.brier.append(sum((v - (k == target)) ** 2 for k, v in p.items()))
    top = max(p, key=p.__getitem__)
    report.confidence.append((p[top], top == target))


def rescore(samples: list[Sample], calibration: Calibration, options: OmrOptions) -> list[Sample]:
    """Recompute ``p``/state/value of the choice fields from their measured ink (convert's
    per-page blank baseline and threshold, from the rounded ink in the result)."""
    out = []
    for sample in samples:
        pages: dict[tuple[str, int], list[str]] = {}
        for key, f in sample.fields.items():
            if f["state"] != "unaligned" and f["ink"] and "filled" not in f["ink"]:
                pages.setdefault((f["form"], f["page"]), []).append(key)
        fields = dict(sample.fields)
        for keys in pages.values():
            inks = [np.array(list(sample.fields[k]["ink"].values())) for k in keys]
            baseline = score.blank_baseline(inks, [BLANK_KEY in sample.fields[k]["p"] for k in keys], calibration)
            excess = [np.maximum(0.0, values - baseline) for values in inks]
            threshold = score.page_threshold(excess, calibration)
            for key, extra in zip(keys, excess):
                f = sample.fields[key]
                names = list(f["ink"])
                if BLANK_KEY in f["p"]:
                    p = score.single_choice(names, extra, threshold, calibration)
                    state, chosen = score.single_state(p, weak_below=options.weak_below, multiple_above=options.multiple_above)
                    value = _value_of(f, chosen)
                else:
                    p = score.multi_choice(names, extra, threshold, calibration)
                    state, chosen_keys = score.multi_state(p, weak_below=options.weak_below)
                    value = [_value_of(f, k) for k in chosen_keys] if state == "ok" else None
                fields[key] = {**f, "p": p, "state": state, "value": value}
        out.append(Sample(sample.name, fields, sample.truth))
    return out


def _value_of(result: dict, key: str | None) -> object:
    """Option value for ``key``: the original type is not in the result, so numbers come back as int."""
    if key is None:
        return None
    try:
        return int(key)
    except ValueError:
        return {"true": True, "false": False}.get(key, key)


def fit(samples: list[Sample], calibration: Calibration, options: OmrOptions) -> tuple[dict, Report]:
    best: tuple[float, dict, Report] | None = None
    grid = itertools.product(np.arange(2.0, 12.5, 1.0), np.arange(0.5, 1.55, 0.1), np.arange(0.2, 0.55, 0.05))
    for slope, center, fraction in grid:
        candidate = {**calibration, "slope": round(float(slope), 2), "center": round(float(center), 2),
                     "threshold_fraction": round(float(fraction), 2)}
        report = evaluate(rescore(samples, candidate, options), options=options)
        if report.wrong_ok:
            continue
        brier = float(np.mean(report.brier)) if report.brier else 0.0
        if best is None or brier < best[0]:
            best = (brier, candidate, report)
    if best is None:
        raise SystemExit("no grid point without a wrong ok")
    return {**best[1], "version": f"{calibration['version']}-fit"}, best[2]


def corpus(directory: Path, calibration: Calibration, options: OmrOptions) -> Iterator[Sample]:
    for archive in sorted(directory.glob("*.zip")):
        truth_file = archive.with_suffix(".truth.json")
        if not truth_file.exists():
            continue
        result = convert_omr(archive, options=options, calibration=calibration).structured["omr"]
        yield Sample(archive.stem, result["fields"], _parse_truth(json.loads(truth_file.read_text())))


def synthetic(count: int, calibration: Calibration, options: OmrOptions) -> Iterator[Sample]:
    sys.path.insert(0, str(SUPPORT))
    import omr_synthetic as s

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "job.zip"
        for seed in range(count):
            rng = random.Random(seed)
            form = s.make_form("synth-a", 100 + seed)
            distortion = (rng.uniform(-2, 2), rng.uniform(-40, 40), rng.uniform(-40, 40), rng.uniform(0.99, 1.01))
            colours = {1: rng.choice([s.BLUE, s.BLACK]), 2: rng.choice([s.BLUE, s.BLACK])}
            pages, truth = s.fill(form, 1000 + seed, colours)
            scans = [s.jpeg(s.distort(pages[n], *distortion, seed=n)) for n in sorted(pages)]
            path.write_bytes(s.bundle(s.pdf_from_jpegs(scans), {"synth-a": form.layout()}, {"synth-a": form.pages}))
            result = convert_omr(path, options=options, calibration=calibration).structured["omr"]
            yield Sample(f"synthetic-{seed}", result["fields"],
                         {k: Truth(t.value, "clear" if t.kind == "clear" else t.kind) for k, t in truth.items()})


def _print(title: str, report: Report) -> None:
    print(f"## {title}")
    for key, value in report.summary().items():
        print(f"  {key}: {value}")
    for (kind, state, verdict), n in sorted(report.kinds.items()):
        print(f"  {kind:>14} -> {state:<9} {verdict:<5} {n}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--synthetic", type=int, metavar="N", help="generate N synthetic two-page scans")
    source.add_argument("--corpus", type=Path, metavar="DIR", help="directory of <name>.zip + <name>.truth.json")
    parser.add_argument("--calibration", type=Path, help="JSON object overriding calibration values")
    parser.add_argument("--fit", action="store_true", help="fit slope/center/threshold_fraction and print the result")
    parser.add_argument("--dpi", type=int, default=200)
    args = parser.parse_args(argv)

    calibration = dict(CALIBRATION)
    if args.calibration:
        calibration.update(json.loads(args.calibration.read_text()))
    options = OmrOptions(dpi=args.dpi)
    source_samples = synthetic(args.synthetic, calibration, options) if args.synthetic else corpus(args.corpus, calibration, options)
    samples = list(source_samples)
    print(f"calibration {calibration['version']}, {len(samples)} scans")
    _print("measured", evaluate(samples, options=options))
    if args.fit:
        fitted, report = fit(samples, calibration, options)
        _print("fitted (re-scored)", report)
        print(json.dumps({k: fitted[k] for k in ("version", "slope", "center", "threshold_fraction")}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
