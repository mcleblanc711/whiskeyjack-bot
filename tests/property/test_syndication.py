"""Syndication stability under serialization, order changes and damaged inputs (M1-321)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.spec import CollapseSyndicationTransform
from whiskeyjack_bot.experiment.syndication import REPLAY_LABELLERS, RULE, clusters
from whiskeyjack_bot.experiment.transforms import ArmDocument, apply_transform
from whiskeyjack_bot.forecast.inputs import ForecastDocumentInput

TITLE = "This is a long title for a repeated wire story"


def doc(index: int, digest: int, title: str | None) -> ArmDocument:
    key = f"src-{index:03d}"
    url = f"https://example.org/{index}"
    rendered = ForecastDocumentInput(
        source_id=key,
        url=url,
        title=title,
        retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        evidence_summary="text",
        source_type="news",
        provenance="direct_api",
    )
    return ArmDocument(key, "exa", "run", url, f"{digest:064x}", rendered)


@given(
    st.lists(
        st.tuples(
            st.integers(1, 5),
            st.one_of(st.none(), st.text(), st.sampled_from([TITLE, TITLE.upper(), "Short"])),
        ),
        max_size=16,
    ),
    st.data(),
)
def test_partition(rows: list[tuple[int, str | None]], data: st.DataObject) -> None:
    docs = [doc(i, d, t) for i, (d, t) in enumerate(rows)]
    result = clusters(docs)
    assert set(result) == {d.source_id for d in docs}
    assert all(result[key] == key for key in result.values())
    restored = [
        replace(d, rendered=ForecastDocumentInput.model_validate_json(d.rendered.model_dump_json()))
        for d in data.draw(st.permutations(docs))
    ]
    assert clusters(restored) == result
    for left in docs:
        for right in docs:
            if left.content_sha256 == right.content_sha256:
                assert result[left.source_id] == result[right.source_id]


def test_transitive_and_collapse() -> None:
    docs = (
        doc(1000, 1, None),
        doc(999, 1, TITLE),
        doc(998, 2, "  " + TITLE.upper().replace(" ", "  ")),
        doc(2, 3, "Brief"),
        doc(1, 4, "Brief"),
    )
    assert list(clusters(docs).values()) == ["src-001", "src-002"] + ["src-998"] * 3
    result = apply_transform(
        CollapseSyndicationTransform(kind="collapse_syndication", labeller=RULE),
        docs,
        question_id=1,
        sample_index=0,
        labellers=REPLAY_LABELLERS,
    )
    assert result.documents == (docs[4], docs[3], docs[2])


@given(st.one_of(st.none(), st.integers(), st.text(max_size=63), st.lists(st.text())))
def test_bad_hash(value: object) -> None:
    with pytest.raises(ExperimentError, match="^invalid syndication input$"):
        clusters([replace(doc(1, 1, None), content_sha256=value)])  # type: ignore[arg-type]


def test_duplicate_id() -> None:
    with pytest.raises(ExperimentError):
        clusters([doc(1, 1, None), doc(1, 2, None)])
