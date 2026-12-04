"""Smoke test for ``scripts/eval_omr.py`` on one synthetic scan (measure, then re-score and fit)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from resona_engine_omr import CALIBRATION

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_omr.py"


def _load():
    spec = importlib.util.spec_from_file_location("eval_omr", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the script loads
    spec.loader.exec_module(module)
    return module


def test_synthetic_eval_and_fit(capsys):
    assert _load().main(["--synthetic", "1", "--fit"]) == 0
    out = capsys.readouterr().out
    assert out.count("wrong_ok: 0\n") == 2
    assert f'"version": "{CALIBRATION["version"]}-fit"' in out


def test_truth_forms():
    module = _load()
    truth = module._parse_truth({"a": 2, "b": None, "c": {"value": None, "kind": "double"}})
    assert truth == {
        "a": module.Truth(2, "marked"),
        "b": module.Truth(None, "blank"),
        "c": module.Truth(None, "double"),
    }
