"""Q&A retrieval by meaning: passages, the indexer, the LangChain retriever on
real Atlas Vector Search (Atlas Local), fusion with keyword search, and the
Voyage client. Embeddings are faked so tests are free and deterministic."""

import json
import math
import time
import uuid
import zlib

import httpx
import pytest
from langchain_core.embeddings import Embeddings

from backend.app.core import config
from backend.app.database import mongo
from backend.app.database.meetings_repo import (
    create_meeting,
    delete_meeting,
    meetings_to_embed,
    save_segments,
    save_summary,
    search_segments,
    update_status,
)
from backend.app.models.meeting import MeetingStatus
from backend.app.services import qa_service, semantic, vector_store
from backend.app.utils.errors import ProviderBusyError
from backend.app.utils.rate_limit import budget_used
from tests.conftest import eventually

# Words that mean roughly the same thing point the same way.
_TOPICS = [
    {"budget", "budgets", "cost", "costs", "money", "spend", "spending", "expenses", "pricing", "price"},
    {"hire", "hiring", "recruit", "recruiting", "candidates", "headcount", "engineers"},
    {"launch", "release", "ship", "shipping", "rollout"},
    {"weather", "rain", "sunny", "forecast"},
]


class FakeEmbeddings(Embeddings):
    def __init__(self):
        self.calls = []

    def _vector(self, text: str) -> list[float]:
        v = [0.0] * config.EMBEDDING_DIMENSIONS
        for word in (w.strip(".,?!'\"").lower() for w in text.split()):
            topic = next((i for i, t in enumerate(_TOPICS) if word in t), None)
            if topic is not None:
                v[topic] += 1.0
            elif word:
                v[len(_TOPICS) + zlib.crc32(word.encode()) % (len(v) - len(_TOPICS))] += 0.15
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts):
        self.calls.append(("document", list(texts)))
        return [self._vector(t) for t in texts]

    def embed_query(self, text):
        self.calls.append(("query", [text]))
        return self._vector(text)


@pytest.fixture
def fake(monkeypatch):
    """Semantic retrieval on, with fake embeddings."""
    embeddings = FakeEmbeddings()
    monkeypatch.setattr(config, "VOYAGE_API_KEY", "test-key")
    monkeypatch.setattr(vector_store, "embeddings", lambda: embeddings)
    return embeddings


def _meeting(owner: str, lines: list[str], *, title="Weekly sync", summary="Team updates.", status=True) -> str:
    m = create_meeting("a.mp3", uuid.uuid4().hex, "a/a.mp3", owner_id=owner)
    save_segments(m.id, [{"start": i * 5.0, "end": i * 5.0 + 5, "text": t} for i, t in enumerate(lines)], 60)
    save_summary(m.id, summary, [], [], title=title)
    if status:
        update_status(m.id, MeetingStatus.COMPLETED)
    return m.id


def _indexed(owner: str, lines: list[str], **kw) -> str:
    meeting_id = _meeting(owner, lines, **kw)
    assert semantic.index_meeting(meeting_id) > 0
    n = mongo.passages().count_documents({"meeting_id": meeting_id})
    assert eventually(lambda: _vector_count(meeting_id) >= n), "vector index did not catch up"
    return meeting_id


def _vector_count(meeting_id: str) -> int:
    probe = [0.0] * config.EMBEDDING_DIMENSIONS
    probe[0] = 1.0
    pipeline = [
        {
            "$vectorSearch": {
                "index": "passages_vector",
                "path": "embedding",
                "queryVector": probe,
                "numCandidates": 100,
                "limit": 100,
                "filter": {"meeting_id": {"$eq": meeting_id}},
            }
        }
    ]
    return len(list(mongo.passages().aggregate(pipeline)))


BUDGET_MEETING = [
    "Morning everyone, quick round of updates.",
    "Design finished the new onboarding screens.",
    "We have to cut the budget for next quarter by ten percent.",
    "Finance wants the numbers by Friday.",
    "That's all, thanks.",
]


# ---- passages ----


def test_passages_cover_every_line_in_order_plus_the_notes():
    lines = [f"line {i} " + "word " * 30 for i in range(10)]  # ~32 words each
    meeting_id = _meeting("me", lines, title="Planning", summary="We planned.")
    from backend.app.database.meetings_repo import get_meeting

    out = semantic.passages(get_meeting(meeting_id))
    notes, rest = out[0], out[1:]
    assert notes[0] == f"{meeting_id}:notes" and "Planning" in notes[1] and notes[2]["seg_start"] == -1
    covered = [i for _, _, m in rest for i in range(m["seg_start"], m["seg_end"] + 1)]
    assert covered == list(range(10))
    assert all(len(text.split()) <= semantic.PASSAGE_WORDS for _, text, _ in rest)
    assert all(m["owner_id"] == "me" and m["meeting_id"] == meeting_id for _, _, m in out)
    assert [i for i, _, _ in out] == [i for i, _, _ in semantic.passages(get_meeting(meeting_id))]  # stable ids


def test_one_very_long_line_is_still_its_own_passage():
    meeting_id = _meeting("me", ["word " * 500, "short"])
    from backend.app.database.meetings_repo import get_meeting

    rest = semantic.passages(get_meeting(meeting_id))[1:]
    assert [(m["seg_start"], m["seg_end"]) for _, _, m in rest] == [(0, 0), (1, 1)]


# ---- indexing ----


def test_indexer_embeds_completed_meetings_oldest_first_and_only_once(fake):
    first = _meeting("me", BUDGET_MEETING)
    second = _meeting("me", ["We will launch on Monday."])
    _meeting("me", ["Still processing."], status=False)

    indexer = semantic.Indexer()
    assert indexer.run_once() == 1
    assert mongo.meetings().find_one({"_id": first})["semantic"] == semantic.version()
    assert indexer.run_once() == 1
    assert mongo.meetings().find_one({"_id": second})["semantic"] == semantic.version()
    assert indexer.run_once() == 0  # nothing left; the unfinished meeting waits
    assert all(kind == "document" for kind, _ in fake.calls)


def test_a_new_model_or_size_reindexes_everything(fake, monkeypatch):
    meeting_id = _indexed("me", BUDGET_MEETING)
    assert meetings_to_embed(semantic.version()) == []
    monkeypatch.setattr(config, "EMBEDDING_MODEL", "another-model")
    assert meetings_to_embed(semantic.version()) == [meeting_id]


def test_reindexing_overwrites_instead_of_duplicating(fake):
    meeting_id = _indexed("me", BUDGET_MEETING)
    before = mongo.passages().count_documents({"meeting_id": meeting_id})
    semantic.index_meeting(meeting_id)
    assert mongo.passages().count_documents({"meeting_id": meeting_id}) == before


def test_deleting_a_meeting_deletes_its_passages(fake):
    meeting_id = _indexed("me", BUDGET_MEETING)
    delete_meeting(meeting_id)
    assert mongo.passages().count_documents({"meeting_id": meeting_id}) == 0


def test_meeting_deleted_while_being_embedded_leaves_nothing_behind(fake, monkeypatch):
    meeting_id = _meeting("me", BUDGET_MEETING)
    real = fake.embed_documents

    def delete_midway(texts):
        delete_meeting(meeting_id)
        return real(texts)

    monkeypatch.setattr(fake, "embed_documents", delete_midway)
    semantic.index_meeting(meeting_id)
    assert mongo.passages().count_documents({"meeting_id": meeting_id}) == 0


def test_a_rejected_meeting_is_skipped_not_retried_forever(fake, monkeypatch):
    bad = _meeting("me", BUDGET_MEETING)
    good = _meeting("me", ["We will launch on Monday."])

    real, rejecting = fake.embed_documents, [True]

    def reject_first(texts):
        if rejecting[0]:
            raise vector_store.EmbeddingRejected("too long")
        return real(texts)

    monkeypatch.setattr(fake, "embed_documents", reject_first)
    indexer = semantic.Indexer()
    indexer.run_once()
    rejecting[0] = False
    assert indexer.run_once() == 1
    assert mongo.meetings().find_one({"_id": good})["semantic"] == semantic.version()
    assert mongo.meetings().find_one({"_id": bad})["semantic"] == semantic.failed_version()


def test_only_one_process_indexes_at_a_time(fake):
    from backend.app.utils import locks

    _meeting("me", BUDGET_MEETING)
    with locks.held("semantic-indexer", 60):
        assert semantic.Indexer().run_once() == 0


def test_indexer_does_nothing_without_a_key():
    indexer = semantic.Indexer()
    indexer.start()
    assert indexer._thread is None
    indexer.stop()


def test_indexer_thread_backs_off_when_the_provider_is_busy(fake, monkeypatch):
    calls = []

    def busy():
        calls.append(1)
        raise ProviderBusyError("full", retry_after=30)

    indexer = semantic.Indexer(poll_seconds=0.01)
    monkeypatch.setattr(indexer, "run_once", busy)
    indexer.start()
    assert eventually(lambda: calls, timeout=2)
    time.sleep(0.3)
    indexer.stop()
    assert len(calls) == 1  # waited 30 s instead of hammering the provider


# ---- retrieval by meaning ----


def test_finds_a_passage_by_meaning_where_keywords_find_nothing(fake):
    meeting_id = _indexed("me", BUDGET_MEETING)
    assert search_segments("me", ["costs"]) == []  # no line says "costs"
    hits = semantic.search("me", "What did we say about costs?")
    assert hits and hits[0]["meeting_id"] == meeting_id
    assert "budget" in hits[0]["text"]


def test_never_returns_another_owners_passages(fake):
    _indexed("someone-else", BUDGET_MEETING)
    mine = _indexed("me", ["Spending is too high this month."])
    hits = semantic.search("me", "costs and budget")
    assert hits and {h["meeting_id"] for h in hits} == {mine}


def test_can_be_limited_to_one_meeting(fake):
    budget = _indexed("me", BUDGET_MEETING)
    other = _indexed("me", ["Spending on cloud went up again."])
    hits = semantic.search("me", "costs", meeting_id=other)
    assert hits and {h["meeting_id"] for h in hits} == {other}
    hits = semantic.search("me", "costs", meeting_id=budget)
    assert hits and {h["meeting_id"] for h in hits} == {budget}


def test_unrelated_passages_are_not_returned(fake):
    _indexed("me", ["The forecast says rain all week."], title="Weather", summary="Rain.")
    assert semantic.search("me", "hiring candidates") == []


def _stub_scores(monkeypatch, scores):
    """The vector store returns passages with these scores, best first."""
    from langchain_core.documents import Document

    mongo.passages().insert_one({"_id": "p", "owner_id": "me", "meeting_id": "m"})
    docs = [
        (Document(page_content=f"p{i}", metadata={"meeting_id": "m", "seg_start": i, "seg_end": i, "start": 0.0}), sc)
        for i, sc in enumerate(scores)
    ]

    class Store:
        def similarity_search_with_score(self, question, k, pre_filter):
            return docs[:k]

    monkeypatch.setattr(vector_store, "store", Store)


def test_keeps_only_passages_close_to_the_best_match(fake, monkeypatch):
    # Measured on real embeddings: right passages within ~0.03 of the best,
    # wrong ones usually further, so the cut-off is relative.
    _stub_scores(monkeypatch, [0.76, 0.73, 0.70, 0.62])
    assert [h["text"] for h in semantic.search("me", "q")] == ["p0", "p1"]


def test_never_more_than_the_maximum_passages(fake, monkeypatch):
    _stub_scores(monkeypatch, [0.80, 0.80, 0.79, 0.79, 0.78, 0.78])
    assert len(semantic.search("me", "q")) == config.SEMANTIC_MAX_PASSAGES


def test_nothing_above_the_floor_means_no_passages(fake, monkeypatch):
    _stub_scores(monkeypatch, [0.54, 0.53])
    assert semantic.search("me", "q") == []


def test_nothing_indexed_means_no_embeddings_request(fake):
    _meeting("me", BUDGET_MEETING)  # completed but not indexed yet
    assert semantic.search("me", "costs") == []
    assert fake.calls == []


def test_off_without_a_key(monkeypatch):
    monkeypatch.setattr(mongo, "passages", lambda: pytest.fail("should not touch MongoDB"))
    assert semantic.search("me", "costs") == []


def test_falls_back_when_the_provider_is_busy_or_failing(fake, monkeypatch):
    _indexed("me", BUDGET_MEETING)
    for error in (ProviderBusyError("full"), vector_store.EmbeddingError("down")):

        def fail(text, error=error):
            raise error

        monkeypatch.setattr(fake, "embed_query", fail)
        assert semantic.search("me", "costs") == []


# ---- Q&A: keyword and meaning together ----


def test_fusion_ranks_what_both_agree_on_first():
    keyword = [(("a",), {"id": "a"}), (("b",), {"id": "b"})]
    meaning = [(("c",), {"id": "c"}), (("b",), {"id": "b"})]
    assert [h["id"] for h in qa_service.fuse(keyword, meaning)] == ["b", "a", "c"]


def test_question_context_includes_lines_found_by_meaning(fake):
    _indexed("me", BUDGET_MEETING, title="Q3 planning")
    context, sources = qa_service.build_context("me", "What did we say about costs?")
    assert "cut the budget" in context
    assert sources and sources[0]["title"] == "Q3 planning"


def test_without_a_key_the_same_question_finds_nothing(fake, monkeypatch):
    _indexed("me", BUDGET_MEETING)
    monkeypatch.setattr(config, "VOYAGE_API_KEY", "")
    context, sources = qa_service.build_context("me", "What did we say about costs?")
    assert sources == [] and "cut the budget" not in context


def test_keyword_and_meaning_hits_on_the_same_lines_are_sent_once(fake):
    meeting_id = _indexed("me", BUDGET_MEETING)
    from tests.conftest import wait_indexed

    wait_indexed(meeting_id)
    context, _ = qa_service.build_context("me", "What about the budget?")
    assert context.count("cut the budget") == 1


def test_each_source_is_listed_once(fake):
    _indexed("me", ["We should cut the budget.", "Spending is too high."], title="Budget", summary="Costs.")
    _, sources = qa_service.build_context("me", "what about costs and spending?")
    assert sources and len(sources) == len({(s["meeting_id"], s["start"]) for s in sources})


def test_a_matching_note_brings_in_its_meeting(fake):
    _indexed("me", ["Hello.", "Bye."], title="Hiring plan", summary="We will recruit two engineers.")
    context, sources = qa_service.build_context("me", "how many candidates do we want?")
    assert "recruit two engineers" in context and sources


# ---- the Voyage client ----


@pytest.fixture
def voyage(monkeypatch):
    """VoyageEmbeddings against a fake endpoint; records every request."""
    monkeypatch.setattr(config, "VOYAGE_API_KEY", "secret-key")
    requests, replies = [], []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request, body))
        if replies:
            return replies.pop(0)
        dims = body["output_dimension"]
        data = [{"index": i, "embedding": [float(i)] * dims} for i in range(len(body["input"]))]
        tokens = sum(len(t) for t in body["input"]) // 4
        return httpx.Response(200, json={"data": data, "usage": {"total_tokens": tokens}})

    monkeypatch.setattr(vector_store, "_http", httpx.Client(transport=httpx.MockTransport(handler)))
    return requests, replies


def test_voyage_request_shape(voyage):
    requests, _ = voyage
    out = vector_store.VoyageEmbeddings().embed_documents(["one", "two"])
    assert out == [[0.0] * 512, [1.0] * 512]
    request, body = requests[0]
    assert str(request.url) == "https://ai.mongodb.com/v1/embeddings"
    assert request.headers["authorization"] == "Bearer secret-key"
    assert body == {
        "input": ["one", "two"],
        "model": "voyage-4-lite",
        "input_type": "document",
        "output_dimension": 512,
    }


def test_voyage_documents_are_batched_under_the_token_budget(voyage, monkeypatch):
    requests, _ = voyage
    monkeypatch.setattr(config, "EMBEDDING_REQUESTS_PER_MINUTE", 100)
    monkeypatch.setattr(config, "EMBEDDING_TOKENS_PER_MINUTE", 1000)  # documents may use 800 a minute
    e = vector_store.VoyageEmbeddings(document_wait_seconds=0)
    e.embed_documents(["x" * 1000] * 3)  # estimated ~286 tokens each, really 250
    assert [len(body["input"]) for _, body in requests] == [2, 1]  # 3 at once would be over 800
    with pytest.raises(ProviderBusyError):  # 750 used this minute: no room for another
        e.embed_documents(["x" * 1000])
    assert len(requests) == 2  # and nothing was sent


def test_voyage_usage_is_settled_to_the_real_token_count(voyage):
    vector_store.VoyageEmbeddings().embed_documents(["a" * 3500])  # estimated ~1001
    assert budget_used("embed:tokens") == 875


def test_voyage_query_embeddings_are_cached(voyage):
    requests, _ = voyage
    e = vector_store.VoyageEmbeddings()
    first = e.embed_query("what about costs?")
    assert e.embed_query("what about costs?") == first
    assert len(requests) == 1 and requests[0][1]["input_type"] == "query"


def test_indexing_leaves_room_for_questions(voyage, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_REQUESTS_PER_MINUTE", 3)
    e = vector_store.VoyageEmbeddings(query_wait_seconds=0, document_wait_seconds=0)
    e.embed_documents(["a"])
    e.embed_documents(["b"])
    with pytest.raises(ProviderBusyError):
        e.embed_documents(["c"])  # documents get 2 of the 3 requests a minute
    assert e.embed_query("a question still gets through")


def test_voyage_errors(voyage, monkeypatch):
    _, replies = voyage
    monkeypatch.setattr(config, "EMBEDDING_REQUESTS_PER_MINUTE", 100)
    e = vector_store.VoyageEmbeddings()
    replies.append(httpx.Response(429, headers={"retry-after": "12"}, json={"detail": "slow down"}))
    with pytest.raises(ProviderBusyError) as busy:
        e.embed_documents(["a"])
    assert busy.value.retry_after == 12
    replies.append(httpx.Response(400, json={"detail": "too long"}))
    with pytest.raises(vector_store.EmbeddingRejected):
        e.embed_documents(["a"])
    replies.append(httpx.Response(401, json={"detail": "bad key"}))
    with pytest.raises(vector_store.EmbeddingError) as failed:
        e.embed_documents(["a"])
    assert not isinstance(failed.value, vector_store.EmbeddingRejected)  # a bad key isn't the meeting's fault
