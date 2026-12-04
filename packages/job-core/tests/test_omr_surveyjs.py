import pytest

from resona_job_core.omr import option_key
from resona_job_core.omr_surveyjs import is_surveyjs, surveyjs_to_layout

BOX = [0.1, 0.1, 0.02, 0.02]
BOX2 = [0.2, 0.1, 0.02, 0.02]
BOX3 = [0.3, 0.1, 0.02, 0.02]


def _form(*elements, **extra):
    return {"pages": [{"name": "p1", "elements": list(elements)}], **extra}


def _field(layout, field_id):
    return next(field for field in layout.fields if field.id == field_id)


def _cells(field):
    return {option_key(option.value): option.value for option in field.options}


def test_is_surveyjs():
    assert is_surveyjs({"pages": []})
    assert is_surveyjs({"elements": []})
    assert not is_surveyjs({"schema": "omr-layout/v1", "pages": []})
    assert not is_surveyjs([])
    assert not is_surveyjs({"title": "x"})


def test_radiogroup_keeps_value_types_and_choice_order():
    layout = surveyjs_to_layout(
        _form({
            "type": "radiogroup", "name": "q1",
            "choices": [0, {"value": 1, "text": "eins"}, "x"],
            "omr": {"page": 1, "cells": {"x": BOX3, "0": BOX}},
        }, metadata={"version": 3}),
        form_id="demo",
    )
    field = _field(layout, "q1")
    assert field.select == "single" and field.question is None and field.page == 1
    assert [option.value for option in field.options] == [0, "x"]
    assert type(field.options[0].value) is int
    assert layout.version == "3"
    assert [(page.n, page.image) for page in layout.pages] == [(1, "pages/1.png")]


def test_rating_range_and_rate_values():
    layout = surveyjs_to_layout(
        _form(
            {"type": "rating", "name": "r1", "rateMin": 0, "rateMax": 3, "omr": {"page": 1, "cells": {"0": BOX, "3": BOX2}}},
            {"type": "rating", "name": "r2", "rateValues": [{"value": "a"}, "b"], "omr": {"page": 1, "cells": {"b": BOX}}},
        ),
        form_id="demo",
    )
    assert _cells(_field(layout, "r1")) == {"0": 0, "3": 3}
    assert _cells(_field(layout, "r2")) == {"b": "b"}
    with pytest.raises(ValueError, match="'r3': 1 of 1 cell keys match no choice value"):
        surveyjs_to_layout(
            _form({"type": "rating", "name": "r3", "rateMax": 4, "omr": {"page": 1, "cells": {"5": BOX}}}),
            form_id="demo",
        )


def test_boolean_default_and_custom_values():
    layout = surveyjs_to_layout(
        _form(
            {"type": "boolean", "name": "b1", "omr": {"page": 1, "cells": {"true": BOX, "false": BOX2}}},
            {"type": "boolean", "name": "b2", "valueTrue": "ja", "valueFalse": "nein",
             "omr": {"page": 1, "cells": {"ja": BOX}}},
        ),
        form_id="demo",
    )
    assert [option.value for option in _field(layout, "b1").options] == [True, False]
    assert _cells(_field(layout, "b2")) == {"ja": "ja"}


def test_dropdown_single_and_checkbox_multi():
    layout = surveyjs_to_layout(
        _form(
            {"type": "dropdown", "name": "d", "choices": ["a", "b"], "omr": {"page": 1, "cells": {"a": BOX}}},
            {"type": "checkbox", "name": "c", "choices": ["a", "b"], "showNoneItem": True,
             "omr": {"page": 1, "cells": {"a": BOX, "b": BOX2, "none": BOX3}}},
        ),
        form_id="demo",
    )
    assert _field(layout, "d").select == "single"
    checkbox = _field(layout, "c")
    assert checkbox.select == "multi"
    assert _cells(checkbox) == {"a": "a", "b": "b", "none": "none"}


def test_matrix_rows_with_page_override():
    layout = surveyjs_to_layout(
        _form({
            "type": "matrix", "name": "m",
            "rows": [{"value": "i1", "text": "Item 1"}, "i2"],
            "columns": [{"value": 0, "text": "nie"}, 1, 2],
            "omr": {"page": 1, "rows": {
                "i1": {"cells": {"0": BOX, "1": BOX2, "2": BOX3}},
                "i2": {"page": 2, "cells": {"0": BOX, "2": BOX3}},
            }},
        }),
        form_id="demo",
        page_image=lambda n: f"pages/p{n}.png",
    )
    first, second = _field(layout, "i1"), _field(layout, "i2")
    assert (first.page, first.question, first.select) == (1, "m", "single")
    assert (second.page, second.question) == (2, "m")
    assert [option.value for option in second.options] == [0, 2]
    assert [(page.n, page.image) for page in layout.pages] == [(1, "pages/p1.png"), (2, "pages/p2.png")]


def test_text_and_comment_boxes():
    layout = surveyjs_to_layout(
        _form(
            {"type": "text", "name": "t", "omr": {"page": 1, "box": BOX}},
            {"type": "comment", "name": "k", "omr": {"page": 3, "box": BOX2}},
        ),
        form_id="demo",
    )
    assert _field(layout, "t").select == "text" and _field(layout, "t").box == tuple(BOX)
    assert _field(layout, "k").page == 3
    assert [page.n for page in layout.pages] == [1, 3]


def test_nested_panels_and_dynamic_panel_templates():
    inner = {"type": "radiogroup", "name": "deep", "choices": [1], "omr": {"page": 1, "cells": {"1": BOX}}}
    template = {"type": "text", "name": "tpl", "omr": {"page": 1, "box": BOX2}}
    layout = surveyjs_to_layout(
        _form({"type": "panel", "name": "p", "elements": [
            {"type": "panel", "name": "pp", "elements": [inner]},
            {"type": "paneldynamic", "name": "dyn", "templateElements": [template]},
        ]}),
        form_id="demo",
    )
    assert [field.id for field in layout.fields] == ["deep", "tpl"]


def test_questions_without_omr_are_skipped():
    layout = surveyjs_to_layout(
        _form(
            {"type": "html", "name": "intro", "html": "<p>Hallo</p>"},
            {"type": "radiogroup", "name": "plain", "choices": [1, 2]},
            {"type": "text", "name": "t", "omr": {"page": 1, "box": BOX}},
        ),
        form_id="demo",
    )
    assert [field.id for field in layout.fields] == ["t"]


def test_unknown_cell_key_names_question_not_choices():
    with pytest.raises(ValueError, match="'q1': 1 of 1 cell keys") as raised:
        surveyjs_to_layout(
            _form({"type": "radiogroup", "name": "q1", "choices": ["Nie", "Oft"],
                   "omr": {"page": 1, "cells": {"Selten": BOX}}}),
            form_id="demo",
        )
    assert not any(text in str(raised.value) for text in ("Nie", "Oft", "Selten"))


def test_item_without_plain_value_names_question_and_type_not_content():
    with pytest.raises(ValueError, match="'q1': 'choices' item 1 has no plain value \\(got dict\\)") as raised:
        surveyjs_to_layout(
            _form({"type": "radiogroup", "name": "q1",
                   "choices": [1, {"value": {"de": "Licensed item text"}, "text": "Licensed item text"}],
                   "omr": {"page": 1, "cells": {"1": BOX}}}),
            form_id="demo",
        )
    assert "Licensed" not in str(raised.value)


def test_unknown_matrix_column_names_question_and_row():
    with pytest.raises(ValueError, match="'m' row 'i1'"):
        surveyjs_to_layout(
            _form({"type": "matrix", "name": "m", "rows": ["i1"], "columns": [0, 1],
                   "omr": {"page": 1, "rows": {"i1": {"cells": {"7": BOX}}}}}),
            form_id="demo",
        )


def test_unknown_row_names_question_and_row():
    with pytest.raises(ValueError, match="'m' row 'nope'"):
        surveyjs_to_layout(
            _form({"type": "matrix", "name": "m", "rows": ["i1"], "columns": [0, 1],
                   "omr": {"page": 1, "rows": {"nope": {"cells": {"0": BOX}}}}}),
            form_id="demo",
        )


@pytest.mark.parametrize(
    ("question", "message"),
    [
        ({"type": "text", "name": "t", "omr": {"page": 1, "cells": {"a": BOX}}}, "'t'.*page and box"),
        ({"type": "radiogroup", "name": "r", "choices": [1], "omr": {"page": 1, "box": BOX}}, "'r'.*page and cells"),
        ({"type": "matrix", "name": "m", "rows": ["a"], "columns": [1], "omr": {"page": 1, "box": BOX}}, "'m'.*rows"),
        ({"type": "html", "name": "h", "omr": {"page": 1, "box": BOX}}, "'h'.*does not support"),
        ({"type": "text", "name": "bad", "omr": {"page": 0, "box": BOX}}, "'bad'.*invalid 'omr'"),
    ],
)
def test_shape_mismatch_names_question(question, message):
    with pytest.raises(ValueError, match=message):
        surveyjs_to_layout(_form(question), form_id="demo")


def test_duplicate_field_ids_and_empty_forms_are_rejected():
    with pytest.raises(ValueError, match="'i1' already used"):
        surveyjs_to_layout(
            _form(
                {"type": "matrix", "name": "m1", "rows": ["i1"], "columns": [0], "omr": {"page": 1, "rows": {"i1": {"cells": {"0": BOX}}}}},
                {"type": "matrix", "name": "m2", "rows": ["i1"], "columns": [0], "omr": {"page": 1, "rows": {"i1": {"cells": {"0": BOX}}}}},
            ),
            form_id="demo",
        )
    with pytest.raises(ValueError, match="no question"):
        surveyjs_to_layout(_form({"type": "text", "name": "t"}), form_id="demo")
