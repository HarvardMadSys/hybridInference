from __future__ import annotations

import json
import math

import pytest

from serving.rag.chunker import Chunk
from serving.rag.store import VectorStore, cosine_similarity


def test_cosine_similarity_degenerate_inputs():
    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([1.0, 2.0], [1.0, 2.0, 3.0]) == 0.0


def _store(*embeddings: list[float]) -> VectorStore:
    store = VectorStore("m", "gateway", 2)
    for position, embedding in enumerate(embeddings):
        store.add(Chunk(id=str(position), text="t", source="s", title="t"), embedding)
    return store


def test_search_scores_by_cosine_and_degenerate_records_zero():
    store = _store([0.0, 0.0], [1.0, 2.0, 3.0], [3.0, 4.0], [0.0, 2.0])

    scored = {record.id: score for record, score in store.search([0.0, 5.0], 10)}

    assert scored == {"0": 0.0, "1": 0.0, "2": pytest.approx(0.8), "3": pytest.approx(1.0)}
    assert [record.id for record, _ in store.search([0.0, 5.0], 2)] == ["3", "2"]
    assert {score for _, score in store.search([0.0, 0.0], 10)} == {0.0}


def test_search_reads_each_records_norm_instead_of_recomputing_it(tmp_path, monkeypatch):
    path = tmp_path / "index.json"
    _store([3.0, 4.0], [0.0, 2.0]).save(path)
    assert set(json.loads(path.read_text())["records"][0]) == {
        "id",
        "text",
        "source",
        "title",
        "embedding",
    }
    store = VectorStore.load(path)
    roots: list[float] = []
    real_sqrt = math.sqrt
    monkeypatch.setattr(math, "sqrt", lambda value: roots.append(value) or real_sqrt(value))

    scored = store.search([0.0, 5.0], 10)

    assert [score for _, score in scored] == [pytest.approx(1.0), pytest.approx(0.8)]
    assert roots == [25.0]  # the query's alone
