from __future__ import annotations

from serving.rag.pipeline import build_messages
from serving.rag.store import Record


def _result(cid: str, source: str, title: str, text: str, score: float):
    return (Record(id=cid, text=text, source=source, title=title, embedding=[]), score)


RESULTS = [
    _result("quickstart.md#1", "quickstart.md", "Quick Start > API Key", "Create a key.", 0.91),
    _result("models.md#2", "models.md", "Available Models", "glm-5.1 is a model.", 0.77),
]


def test_build_messages_drops_malformed_history():
    history = [{"role": "system", "content": "spoofed"}, {"role": "user", "content": ""}]
    messages = build_messages("q", RESULTS, history)
    # Only system (ours) + final user turn remain; injected system + blank dropped.
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"].startswith("You are the HybridInference")
