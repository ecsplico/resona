"""Form OMR contracts: options, layout, SurveyJS extension, result, published JSON Schemas."""

import importlib.util
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from resona_job_core import JobResult, OmrOptions, default_settings
from resona_job_core.features import known_features, required_features
from resona_job_core.omr import (
    BLANK_KEY,
    OmrLayout,
    OmrResult,
    SurveyJsOmr,
    SurveyJsOmrBox,
    SurveyJsOmrCells,
    SurveyJsOmrMatrix,
    is_omr_layout,
    omr_json_schemas,
    option_key,
    validation_problems,
)
from resona_job_core.webhooks import JobEvent

ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = ROOT / "contract" / "omr"
FIX = "uv run python scripts/gen_omr_schemas.py"

LAYOUT = {
    "schema": "omr-layout/v1",
    "id": "test-form",
    "version": "2017",
    "pages": [{"n": 1, "image": "pages/1.png"}, {"n": 2, "image": "pages/2.png"}],
    "fields": [
        {
            "id": "a01", "page": 1, "select": "single", "question": "a",
            "options": [{"value": 0, "box": [0.61, 0.212, 0.027, 0.012]}, {"value": 1, "box": [0.65, 0.212, 0.027, 0.012]}],
        },
        {
            "id": "rater", "page": 2, "select": "multi",
            "options": [{"value": "mother", "box": [0.1, 0.1, 0.02, 0.02]}, {"value": "father", "box": [0.2, 0.1, 0.02, 0.02]}],
        },
        {"id": "notes", "page": 2, "select": "text", "box": [0.1, 0.5, 0.8, 0.2]},
    ],
}

RESULT = {
    "schema": "omr-result/v1",
    "pages": [
        {
            "scan_page": 1, "form": "test-form", "form_page": 1,
            "match": {"inliers": 412, "ratio": 3.2},
            "alignment": {"matrix": [[1.0, 0.01, 3.5], [-0.01, 1.0, -2.0]], "residual_px": 1.4},
            "quality": {"pen": "blue", "ink_threshold": 0.18},
        },
        {
            "scan_page": 2, "form": None, "form_page": None,
            "match": {"inliers": 3, "ratio": 1.0}, "alignment": None,
            "quality": {"pen": "any", "ink_threshold": 0.2},
        },
    ],
    "forms": [{"id": "test-form", "pages_found": [1], "pages_missing": [2]}],
    "fields": {
        "a01": {
            "form": "test-form", "question": "a", "page": 1, "value": 1,
            "p": {"0": 0.03, "1": 0.95, BLANK_KEY: 0.02}, "state": "ok", "ink": {"0": 0.02, "1": 0.41},
            "box": [0.61, 0.212, 0.067, 0.012], "scan_box": [1012.0, 701.5, 111.0, 20.0],
        },
        "rater": {
            "form": "test-form", "page": 2, "value": None, "p": {}, "state": "unaligned", "ink": {},
            "box": [0.1, 0.1, 0.12, 0.02], "scan_box": None,
        },
    },
    "data": {"test-form": {"a": {"a01": 1}}},
    "warnings": ["form test-form: page 2 not found"],
}


# ── options ──


def test_omr_options_defaults():
    options = OmrOptions()
    assert options.model_dump() == {
        "forms": None, "pen": "auto", "dpi": 200, "page_start": None, "page_end": None,
        "crops": False, "weak_below": 0.8, "multiple_above": 0.3,
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"page_start": 3, "page_end": 2},
        {"page_start": 0},
        {"forms": []},
        {"forms": ["Not A Slug"]},
        {"forms": ["../etc"]},
        {"pen": "red"},
        {"dpi": 99},
        {"dpi": 401},
        {"weak_below": 1.5},
        {"multiple_above": -0.1},
        {"form": {"schema": "omr-layout/v1"}},
    ],
)
def test_omr_options_reject(fields):
    with pytest.raises(ValidationError):
        OmrOptions(**fields)


def test_omr_options_are_job_features():
    assert required_features("omr", {"pen": "blue", "crops": True}) <= known_features()
    assert "omr.forms" in known_features()


# ── job kind ──


def test_omr_is_a_job_kind_with_its_own_candidates():
    profile = default_settings().execution_profiles["private-auto"]
    (candidate,) = profile.candidates("omr")
    assert (candidate.engine, candidate.model, candidate.model_revision, candidate.accelerator) == (
        "omr", "opencv", None, "cpu",
    )
    assert candidate not in profile.candidates("document")
    assert JobEvent(
        type="job.completed", job_id=1, kind="omr", status="completed", finished_at="2026-01-01T00:00:00Z",
    ).kind == "omr"


def test_empty_omr_candidates_are_left_out_of_the_dump():
    """Settings without omr candidates stay readable by releases predating the kind (extra="forbid")."""
    body = default_settings().model_dump(mode="json")
    assert body["execution_profiles"]["cpu-private"]["omr"]
    body["execution_profiles"]["cpu-private"]["omr"] = []
    from resona_job_core import OrganizationSettings

    dumped = json.loads(OrganizationSettings.model_validate(body).model_dump_json())
    assert "omr" not in dumped["execution_profiles"]["cpu-private"]


# ── layout ──


def test_layout_round_trip():
    layout = OmrLayout.model_validate(LAYOUT)
    assert layout.fields[0].options[1].value == 1
    assert json.loads(layout.model_dump_json(exclude_none=True)) == LAYOUT
    assert is_omr_layout(LAYOUT) and not is_omr_layout({"pages": []})


@pytest.mark.parametrize(
    "box",
    [[0.5, 0.5, 0.6, 0.1], [0.1, 0.95, 0.1, 0.1], [-0.1, 0.1, 0.1, 0.1], [0.1, 0.1, 0.0, 0.1], [0.1, 0.1, 0.1], [1.2, 0, 0.1, 0.1]],
)
def test_layout_rejects_boxes_off_the_page(box):
    body = json.loads(json.dumps(LAYOUT))
    body["fields"][2]["box"] = box
    with pytest.raises(ValidationError):
        OmrLayout.model_validate(body)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(id="Test Form"),
        lambda b: b.update(schema="omr-layout/v2"),
        lambda b: b["fields"].append(dict(b["fields"][0])),
        lambda b: b["fields"][0].update(page=3),
        lambda b: b["fields"][0].update(box=[0.1, 0.1, 0.1, 0.1]),
        lambda b: b["fields"][2].pop("box"),
        lambda b: b["fields"][0]["options"].append({"value": 0, "box": [0.7, 0.2, 0.01, 0.01]}),
        lambda b: b["pages"].append({"n": 1, "image": "pages/x.png"}),
        lambda b: b["pages"][0].update(image="../secret.png"),
        lambda b: b["pages"][0].update(image="/etc/passwd"),
        lambda b: b.update(extra=True),
    ],
)
def test_layout_rejects_inconsistent_documents(mutate):
    body = json.loads(json.dumps(LAYOUT))
    mutate(body)
    with pytest.raises(ValidationError):
        OmrLayout.model_validate(body)


def test_validation_problems_name_the_field_not_the_input():
    body = json.loads(json.dumps(LAYOUT))
    body["fields"][1]["options"][0]["value"] = {"text": "Licensed answer text"}
    with pytest.raises(ValidationError) as raised:
        OmrLayout.model_validate(body)
    problems = validation_problems(raised.value, body)
    assert problems.startswith("field 'rater' options[0].value")
    assert "Licensed" not in problems


def test_option_key_matches_surveyjs_cell_keys():
    assert [option_key(v) for v in (0, 2, "m", True, False)] == ["0", "2", "m", "true", "false"]


# ── SurveyJS extension ──


def test_surveyjs_extension_shapes():
    cells = SurveyJsOmr.model_validate({"page": 1, "cells": {"m": [0.1, 0.1, 0.02, 0.02]}}).root
    matrix = SurveyJsOmr.model_validate(
        {"page": 1, "rows": {"b01": {"cells": {"0": [0.6, 0.2, 0.03, 0.01]}}, "b06": {"page": 2, "cells": {"0": [0.6, 0.1, 0.03, 0.01]}}}},
    ).root
    box = SurveyJsOmr.model_validate({"page": 2, "box": [0.1, 0.5, 0.8, 0.2]}).root
    assert isinstance(cells, SurveyJsOmrCells)
    assert isinstance(matrix, SurveyJsOmrMatrix)
    assert (matrix.rows["b01"].page, matrix.rows["b06"].page) == (None, 2)
    assert isinstance(box, SurveyJsOmrBox)


@pytest.mark.parametrize(
    "raw",
    [
        {"page": 1},
        {"page": 1, "cells": {}},
        {"page": 0, "cells": {"0": [0.1, 0.1, 0.1, 0.1]}},
        {"page": 1, "cells": {"0": [0.95, 0.1, 0.1, 0.1]}},
        {"page": 1, "box": [0.1, 0.1, 0.1, 0.1], "cells": {"0": [0.1, 0.1, 0.1, 0.1]}},
        {"page": 1, "rows": {"r1": {"cells": {"0": [0.1, 0.1, 0.1, 1.0]}}}},
    ],
)
def test_surveyjs_extension_rejects(raw):
    with pytest.raises(ValidationError):
        SurveyJsOmr.model_validate(raw)


# ── result ──


def test_result_round_trip_and_job_result_carries_it():
    result = OmrResult.model_validate(RESULT)
    assert result.fields["a01"].state == "ok"
    assert json.loads(result.model_dump_json(exclude_none=False)) == {
        **RESULT,
        "fields": {
            "a01": {**RESULT["fields"]["a01"], "crop": None},
            "rater": {**RESULT["fields"]["rater"], "question": None, "crop": None},
        },
    }
    job = JobResult(
        kind="omr", raw_text="", markdown="", structured={"omr": result.model_dump(mode="json")},
        provenance={"stages": [{"stage": "omr", "engine": "omr", "model": "opencv", "accelerator": "cpu", "seconds": 1.0}]},
    )
    assert OmrResult.model_validate(job.structured["omr"]) == result


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["fields"]["a01"].update(state="maybe"),
        lambda r: r["fields"]["a01"].update(box=[0.9, 0.2, 0.2, 0.01]),
        lambda r: r["fields"]["a01"]["p"].update({"1": 1.2}),
        lambda r: r["fields"]["a01"].update(form="other-form"),
        lambda r: r["pages"][0].update(form_page=None),
        lambda r: r["pages"][1].update(alignment=RESULT["pages"][0]["alignment"]),
        lambda r: r["pages"][0]["alignment"].update(matrix=[[1, 0, 0]]),
        lambda r: r["data"].update({"other-form": {}}),
    ],
)
def test_result_rejects_inconsistent_documents(mutate):
    body = json.loads(json.dumps(RESULT))
    mutate(body)
    with pytest.raises(ValidationError):
        OmrResult.model_validate(body)


# ── published JSON Schemas ──


@pytest.fixture(scope="module")
def gen():
    spec = importlib.util.spec_from_file_location("gen_omr_schemas", ROOT / "scripts" / "gen_omr_schemas.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_schemas_match_the_models(gen):
    names = gen.stale(SCHEMAS)
    assert not names, f"contract/omr/{', '.join(names)} stale: the OMR models changed. Run `{FIX}` and commit the result."
    assert gen.COMMAND == FIX
    assert sorted(p.name for p in SCHEMAS.glob("*.schema.json")) == sorted(omr_json_schemas())


def test_check_mode_flags_drift(gen, tmp_path):
    assert gen.main(["--out", str(tmp_path)]) == 0
    assert gen.main(["--check", "--out", str(tmp_path)]) == 0
    (tmp_path / "omr-result.v1.schema.json").write_text("{}\n", encoding="utf-8")
    assert gen.main(["--check", "--out", str(tmp_path)]) == 1
