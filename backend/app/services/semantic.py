"""Q&A retrieval by meaning, and the background indexer that feeds it.

Each completed meeting is split into passages of about PASSAGE_WORDS words
(consecutive transcript lines), plus one passage of its notes. Passages are
embedded with Voyage AI and stored in MongoDB with an Atlas Vector Search
index; a question is embedded the same way and LangChain's Atlas retriever
returns the closest passages from the asker's own meetings. qa_service
combines them with keyword (BM25) hits, so "what did we say about costs?"
also finds the part where everyone said "budget".

Optional and best-effort: without VOYAGE_API_KEY nothing here runs and
LangChain is never imported; if the provider is busy or failing, questions
use keyword retrieval alone. Indexing runs in one background thread per
process, and a Redis lock makes it one indexer across all processes, paced
by the shared embeddings budget, so it never holds up the job workers.
"""

import threading

from backend.app.core import config
from backend.app.core.logging import get_logger
from backend.app.database import mongo
from backend.app.database.meetings_repo import delete_passages, get_meeting, mark_embedded, meetings_to_embed
from backend.app.models.meeting import Meeting, MeetingStatus
from backend.app.utils import locks
from backend.app.utils.errors import ProviderBusyError

log = get_logger(__name__)

PASSAGE_WORDS = 80
_INDEX_POLL_SECONDS = 15.0
_INDEX_ERROR_WAIT_SECONDS = 300.0


def enabled() -> bool:
    return bool(config.VOYAGE_API_KEY)


def version() -> str:
    """Stored on each indexed meeting; a new model or size re-indexes everything."""
    return f"{config.EMBEDDING_MODEL}:{config.EMBEDDING_DIMENSIONS}"


def failed_version() -> str:
    return f"failed:{version()}"


def passages(meeting: Meeting) -> list[tuple[str, str, dict]]:
    """(id, text, metadata) for every passage of a meeting. Ids are stable, so
    indexing the same meeting twice overwrites instead of duplicating."""
    base = {"meeting_id": meeting.id, "owner_id": meeting.owner_id}
    out = []
    notes = [meeting.title or "", meeting.summary or ""]
    notes += [f"Decision: {d}" for d in meeting.key_decisions or []]
    notes += [f"Action item: {a.get('task', '')}" for a in meeting.action_items or []]
    notes += [f"Open question: {q}" for q in meeting.open_questions or []]
    notes_text = "\n".join(n for n in notes if n.strip())
    if notes_text:
        out.append((f"{meeting.id}:notes", notes_text, {**base, "seg_start": -1, "seg_end": -1, "start": 0.0}))
    segs = meeting.segments or []
    i = 0
    while i < len(segs):
        j, words = i, 0
        while j < len(segs) and (j == i or words + len(segs[j]["text"].split()) <= PASSAGE_WORDS):
            words += len(segs[j]["text"].split())
            j += 1
        text = " ".join(s["text"].strip() for s in segs[i:j]).strip()
        if text:
            meta = {**base, "seg_start": i, "seg_end": j - 1, "start": float(segs[i]["start"])}
            out.append((f"{meeting.id}:{i:05d}", text, meta))
        i = j
    return out


def index_meeting(meeting_id: str) -> int:
    """Embed and store a completed meeting's passages. Returns how many."""
    from backend.app.services import vector_store

    meeting = get_meeting(meeting_id)
    if meeting is None or meeting.status != MeetingStatus.COMPLETED:
        return 0
    items = passages(meeting)
    try:
        delete_passages(meeting_id)  # passages from an older model or size
        if items:
            ids, texts, metas = (list(x) for x in zip(*items, strict=True))
            vector_store.store().add_texts(texts, metas, ids=ids)
    except vector_store.EmbeddingRejected:
        log.warning("embeddings rejected meeting id=%s; it stays keyword-only", meeting_id)
        mark_embedded(meeting_id, failed_version())
        return 0
    if not mark_embedded(meeting_id, version()):
        delete_passages(meeting_id)  # deleted while it was being embedded
    return len(items)


def search(owner_id: str, question: str, *, meeting_id: str | None = None) -> list[dict]:
    """Closest passages to the question from this owner's meetings (optionally
    one meeting), best first: those within SEMANTIC_MARGIN of the best match
    (see config). Empty when off, busy or failing."""
    if not enabled():
        return []
    scope = {"owner_id": owner_id} if meeting_id is None else {"meeting_id": meeting_id, "owner_id": owner_id}
    if mongo.passages().find_one(scope, {"_id": 1}) is None:
        return []  # nothing indexed yet: don't spend an embeddings request
    try:
        from backend.app.services import vector_store

        pre_filter = {"$and": [{f: {"$eq": v}} for f, v in scope.items()]}
        scored = vector_store.store().similarity_search_with_score(
            question, k=2 * config.SEMANTIC_MAX_PASSAGES, pre_filter=pre_filter
        )
    except ProviderBusyError:
        log.info("embeddings budget is full; answering with keyword retrieval only")
        return []
    except Exception:
        log.warning("retrieval by meaning failed; answering with keyword retrieval only", exc_info=True)
        return []
    if not scored or scored[0][1] < config.SEMANTIC_MIN_SCORE:
        return []
    cutoff = max(scored[0][1] - config.SEMANTIC_MARGIN, config.SEMANTIC_MIN_SCORE)
    docs = [d for d, score in scored if score >= cutoff][: config.SEMANTIC_MAX_PASSAGES]
    return [
        {
            "meeting_id": d.metadata["meeting_id"],
            "seg_start": int(d.metadata["seg_start"]),
            "seg_end": int(d.metadata["seg_end"]),
            "start": float(d.metadata["start"]),
            "text": d.page_content,
        }
        for d in docs
    ]


class Indexer:
    """Embeds completed meetings in the background (and backfills old ones)."""

    def __init__(self, poll_seconds: float = _INDEX_POLL_SECONDS):
        self._poll = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not enabled():
            log.info("VOYAGE_API_KEY not set: Q&A retrieval is keyword-only")
            return
        self._thread = threading.Thread(target=self._loop, name="semantic-indexer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        wait = 0.0
        while not self._stop.wait(wait):
            try:
                wait = 0.0 if self.run_once() else self._poll
            except ProviderBusyError as exc:
                wait = max(exc.retry_after, self._poll)
            except Exception:
                log.exception("semantic indexing failed; retrying in %ds", _INDEX_ERROR_WAIT_SECONDS)
                wait = _INDEX_ERROR_WAIT_SECONDS

    def run_once(self) -> int:
        """Index the oldest meeting that needs it. Returns 1 if one was done."""
        with locks.held("semantic-indexer", 600) as got:
            if not got:
                return 0  # another process is indexing
            pending = meetings_to_embed(version(), skip=failed_version(), limit=1)
            if not pending:
                return 0
            count = index_meeting(pending[0])
            log.info("indexed %d passage(s) for meeting id=%s", count, pending[0])
            return 1
