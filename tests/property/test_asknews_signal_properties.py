"""Provider values to stored labels and back, over hostile JSON (M1-368)."""

from __future__ import annotations

import json
from typing import Any, get_args

from hypothesis import find, given
from hypothesis import strategies as st

from whiskeyjack_bot.labels import (
    ASKNEWS_SIGNALS_V1,
    MALFORMED_VALUE,
    MISSING_VALUE,
    LabelShape,
    label_set_version,
    provider_label,
)
from whiskeyjack_bot.research.asknews_signals import articles_by_identity, signal_labels

KEYS = tuple(key for key, _ in ASKNEWS_SIGNALS_V1.shapes)
SHAPES = st.sampled_from(get_args(LabelShape))
TEXT = st.one_of(
    st.text(max_size=8),
    st.text(st.characters(), max_size=6),
    st.sampled_from(["missing", "malformed", '"en"', "1", " en ", "x" * 200, "x" * 201]),
)
SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.integers(-(2**63) - 1, 2**63),
    st.floats(),
    TEXT,
)
JSON = st.recursive(
    SCALAR,
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=4), inner, max_size=3)
    ),
    max_leaves=6,
)
ONE_KEY = {
    shape: label_set_version("p", 1, "document", {}, {"k": shape}) for shape in get_args(LabelShape)
}


@given(SHAPES, JSON)
def test_a_label_is_the_exact_value_or_says_why_not(shape: LabelShape, value: Any) -> None:
    label = provider_label(shape, value)
    assert ONE_KEY[shape].admits("k", label)
    assert label.isascii() and "\x00" not in label and label.strip()
    if label == MISSING_VALUE:
        assert value is None
    elif label != MALFORMED_VALUE:
        restored = json.loads(label)
        assert type(restored) is type(value) and restored == value


@given(SHAPES, st.one_of(TEXT, SCALAR.map(lambda v: json.dumps(v, default=str)), st.text()))
def test_only_a_form_the_writer_produces_is_admitted(shape: LabelShape, label: str) -> None:
    """``admits`` never raises, and says yes exactly when some provider value has this form."""
    admitted = ONE_KEY[shape].admits("k", label)
    try:
        decoded = json.loads(label)
    except ValueError:
        decoded = None
    produced = label in (MISSING_VALUE, MALFORMED_VALUE) or (
        decoded is not None and provider_label(shape, decoded) == label
    )
    assert admitted == produced


def test_both_answers_are_reached_for_each_shape() -> None:
    for shape in get_args(LabelShape):
        find(JSON, lambda v, s=shape: provider_label(s, v) not in (MISSING_VALUE, MALFORMED_VALUE))
        find(JSON, lambda v, s=shape: provider_label(s, v) == MALFORMED_VALUE)


ARTICLE = st.fixed_dictionaries(
    {},
    optional={
        "article_url": st.one_of(
            st.sampled_from(["https://a.example/1", "https://a.example/2"]), JSON
        ),
        "summary": st.one_of(st.sampled_from(["one", "two", None]), JSON),
        "title": st.one_of(st.none(), JSON),
        **{key: JSON for key in KEYS},
    },
)


@given(
    st.lists(
        st.fixed_dictionaries(
            {},
            optional={"as_dicts": st.one_of(st.lists(st.one_of(ARTICLE, JSON), max_size=5), JSON)},
        ),
        max_size=3,
    )
)
def test_any_body_is_indexed_without_raising_and_every_article_gets_every_key(
    responses: list[dict[str, Any]],
) -> None:
    found = articles_by_identity(responses)
    assert found == articles_by_identity(responses + responses)
    for (url, digest), article in found.items():
        assert article["article_url"] == url and len(digest) == 64
        labels = signal_labels(article)
        assert tuple(labels) == KEYS
        assert all(ASKNEWS_SIGNALS_V1.admits(key, value) for key, value in labels.items())
