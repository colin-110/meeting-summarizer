"""Meetings in MongoDB; the job queue and caches in Redis.

One document per meeting (transcript, notes, checkpoints, usage). Transcript
lines are also copied into `segments`, one document per line, so Atlas Search
can rank individual lines for Q&A. Status changes drive the Redis queue:
setting QUEUED enqueues a job, COMPLETED/FAILED finishes it, so the queue
can't drift from the record.

What the UI polls (status, stage, the ETag inputs) is cached in Redis, so
polling never reaches MongoDB while nothing changes. Every write to a meeting
goes through this module and invalidates it (see _changed).
"""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from backend.app.core import config
from backend.app.database import job_queue, mongo
from backend.app.database.redis_store import key, r
from backend.app.models.meeting import Meeting, MeetingStatus
from backend.app.utils.usage import merge_usage

_WAITING = [MeetingStatus.UPLOADED, MeetingStatus.QUEUED, MeetingStatus.PROCESSING]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _to_meeting(doc: dict) -> Meeting:
    fields = {k: v for k, v in doc.items() if k in Meeting.__dataclass_fields__}
    return Meeting(id=doc["_id"], **fields)


def create_meeting(
    filename: str,
    file_hash: str,
    audio_path: str,
    *,
    owner_id: str = "",
    source: str = "upload",
    status: str = MeetingStatus.UPLOADED,
) -> Meeting:
    now = _now()
    doc = {
        "_id": uuid.uuid4().hex,
        "filename": filename,
        "file_hash": file_hash,
        "audio_path": audio_path,
        "status": status,
        "owner_id": owner_id,
        "source": source,
        "created_at": now,
        "updated_at": now,
        "attempts": 0,
    }
    mongo.meetings().insert_one(doc)
    if status == MeetingStatus.QUEUED:
        _enqueue(doc)
    return _to_meeting(doc)


def get_meeting(meeting_id: str) -> Meeting | None:
    doc = mongo.meetings().find_one({"_id": meeting_id})
    return _to_meeting(doc) if doc else None


_LIST_FIELDS = {"filename": 1, "title": 1, "status": 1, "stage": 1, "created_at": 1, "updated_at": 1}
_SEARCH_PATHS = ["title", "summary", "transcript"]
_SNIPPET_ORDER = ["transcript", "summary", "title"]


def _listing(doc: dict, snippet: str | None = None) -> dict:
    out = {"id": doc["_id"], **{k: doc.get(k) for k in _LIST_FIELDS}}
    out["snippet"] = snippet
    return out


def _text_query(text: str, paths: list[str]) -> dict | None:
    """Match the words (stemmed, BM25-ranked) or, while typing, a word prefix."""
    words = [w.lower() for w in re.findall(r"\w+", text)][:10]
    if not words:
        return None
    should = [{"text": {"query": " ".join(words), "path": paths}}]
    should += [{"wildcard": {"query": f"{w}*", "path": paths, "allowAnalyzedField": True}} for w in words]
    return {"compound": {"should": should, "minimumShouldMatch": 1}}


def _snippet(highlights: list[dict]) -> str | None:
    """`…[[match]] in context…` from the best highlighted field."""
    # Best-scoring highlight per field (later entries win, so sort ascending).
    by_path = {h["path"]: h for h in sorted(highlights or [], key=lambda h: h.get("score", 0))}
    for path in _SNIPPET_ORDER:
        h = by_path.get(path)
        if h and any(t["type"] == "hit" for t in h["texts"]):
            text = "".join(f"[[{t['value']}]]" if t["type"] == "hit" else t["value"] for t in h["texts"])
            return f"…{text.strip()}…"
    return None


def list_meetings(
    owner_id: str | None = None,
    *,
    limit: int = 50,
    offset: int = 0,
    query: str | None = None,
) -> list[dict]:
    """Lean listing: never loads transcripts. owner_id=None lists everything
    (internal/test use); the API always passes the caller's owner."""
    col = mongo.meetings()
    if not query:
        flt = {} if owner_id is None else {"owner_id": owner_id}
        docs = col.find(flt, _LIST_FIELDS).sort([("created_at", -1), ("_id", -1)]).skip(offset).limit(limit)
        return [_listing(d) for d in docs]
    match = _text_query(query, _SEARCH_PATHS)
    if match is None:
        return []
    search: dict = {"index": "meetings_text", "highlight": {"path": _SNIPPET_ORDER}}
    if owner_id is None:
        search.update(match)
    else:
        search["compound"] = {"must": [match], "filter": [{"equals": {"path": "owner_id", "value": owner_id}}]}
    pipeline = [
        {"$search": search},
        {"$skip": offset},
        {"$limit": limit},
        {"$project": {**_LIST_FIELDS, "hl": {"$meta": "searchHighlights"}}},
    ]
    return [_listing(d, _snippet(d.get("hl"))) for d in col.aggregate(pipeline)]


def find_leader_by_hash(file_hash: str) -> Meeting | None:
    """The canonical meeting for this content: the earliest-created,
    non-FAILED meeting sharing this file_hash.

    A new upload of identical audio defers to whichever meeting this
    returns instead of reprocessing: reusing its result directly if it's
    already COMPLETED, or waiting on it if it's still QUEUED/PROCESSING
    (see processing_service.run). If this *is* the earliest meeting for
    the hash, the caller is the leader and does the real work.
    """
    doc = mongo.meetings().find_one(
        {"file_hash": file_hash, "status": {"$ne": MeetingStatus.FAILED}},
        sort=[("created_at", 1), ("_id", 1)],
    )
    return _to_meeting(doc) if doc else None


def _enqueue(doc: dict) -> None:
    job_queue.enqueue(
        doc["_id"],
        owner=doc.get("owner_id", ""),
        recording=doc.get("source") == "recording",
        created=_epoch(doc["created_at"]),
        attempts=doc.get("attempts", 0),
    )


def update_status(meeting_id: str, status: str, *, error_message: str | None = None) -> None:
    now = _now()
    fields: dict = {"status": status, "updated_at": now}
    if status == MeetingStatus.PROCESSING:
        fields["processing_started_at"] = now
    if status in (MeetingStatus.COMPLETED, MeetingStatus.FAILED):
        fields["processing_completed_at"] = now
    if error_message is not None:
        fields["error_message"] = error_message
    doc = mongo.meetings().find_one_and_update(
        {"_id": meeting_id},
        {"$set": fields},
        projection={"owner_id": 1, "source": 1, "created_at": 1, "attempts": 1},
        return_document=ReturnDocument.AFTER,
    )
    _changed(meeting_id)
    if doc is None:
        return
    if status == MeetingStatus.QUEUED:
        _enqueue(doc)
    elif status in (MeetingStatus.COMPLETED, MeetingStatus.FAILED):
        job_queue.finish(meeting_id)


def _set(meeting_id: str, fields: dict) -> None:
    mongo.meetings().update_one({"_id": meeting_id}, {"$set": {**fields, "updated_at": _now()}})
    _changed(meeting_id)


def save_transcript(meeting_id: str, transcript: str) -> None:
    _set(meeting_id, {"transcript": transcript})


def save_summary(
    meeting_id: str,
    summary: str,
    key_decisions: list,
    action_items: list,
    title: str | None = None,
    open_questions: list | None = None,
) -> None:
    _set(
        meeting_id,
        {
            "title": title,
            "summary": summary,
            "key_decisions": key_decisions,
            "action_items": action_items,
            "open_questions": open_questions or [],
        },
    )
    _index_segments(meeting_id)


def _index_segments(meeting_id: str) -> None:
    """Copy transcript lines into `segments` (one document each) for search."""
    doc = mongo.meetings().find_one({"_id": meeting_id}, {"owner_id": 1, "title": 1, "filename": 1, "segments": 1})
    col = mongo.segments()
    col.delete_many({"meeting_id": meeting_id})
    if doc and doc.get("segments"):
        col.insert_many(
            [
                {
                    "meeting_id": meeting_id,
                    "owner_id": doc["owner_id"],
                    "title": doc.get("title"),
                    "filename": doc.get("filename"),
                    "seg_index": i,
                    "start": s["start"],
                    "text": s["text"],
                }
                for i, s in enumerate(doc["segments"])
            ]
        )


def claim_next() -> str | None:
    """Lease the next runnable job and mark it PROCESSING (see job_queue)."""
    for _ in range(10):
        job_id, attempts, abandoned = job_queue.claim(
            lease_seconds=config.LEASE_SECONDS, max_attempts=config.MAX_JOB_ATTEMPTS
        )
        now = _now()
        if abandoned:
            mongo.meetings().update_many(
                {"_id": {"$in": abandoned}, "status": MeetingStatus.PROCESSING},
                {
                    "$set": {
                        "status": MeetingStatus.FAILED,
                        "error_message": "Processing was interrupted repeatedly and has been abandoned.",
                        "updated_at": now,
                        "processing_completed_at": now,
                    }
                },
            )
            _changed(*abandoned)
        if job_id is None:
            return None
        claimed = mongo.meetings().update_one(
            {"_id": job_id, "status": {"$in": [MeetingStatus.QUEUED, MeetingStatus.PROCESSING]}},
            {
                "$set": {
                    "status": MeetingStatus.PROCESSING,
                    "stage": "starting",
                    "attempts": attempts,
                    "processing_started_at": now,
                    "updated_at": now,
                }
            },
        )
        if claimed.matched_count:
            _changed(job_id)
            return job_id
        job_queue.finish(job_id)  # deleted or already finished: drop it, take the next one
    return None


def renew_lease(meeting_id: str) -> None:
    """Heartbeat: extend a running job's lease so it isn't taken over."""
    job_queue.renew(meeting_id, config.LEASE_SECONDS)


def defer(meeting_id: str, delay_seconds: float, reason: str) -> None:
    """Put a job back on the queue to retry after a delay (provider out of
    capacity). Doesn't count as a failed attempt."""
    doc = mongo.meetings().find_one_and_update(
        {"_id": meeting_id},
        [
            {
                "$set": {
                    "status": MeetingStatus.QUEUED,
                    "stage": reason,
                    "updated_at": _now(),
                    "attempts": {"$max": [{"$subtract": [{"$ifNull": ["$attempts", 0]}, 1]}, 0]},
                }
            }
        ],
        projection={"owner_id": 1, "source": 1, "created_at": 1, "attempts": 1},
        return_document=ReturnDocument.AFTER,
    )
    _changed(meeting_id)
    if doc is None:
        return
    if not job_queue.is_queued(meeting_id):
        _enqueue(doc)
    job_queue.retry_later(meeting_id, delay_seconds)


def queue_depth() -> int:
    return job_queue.depth()


def recover_queue() -> int:
    """Re-enqueue jobs MongoDB says are waiting but Redis doesn't know about
    (Redis lost its data). Returns how many were restored."""
    stale = datetime.now(UTC) - timedelta(seconds=config.LEASE_SECONDS)
    restored = 0
    for doc in mongo.meetings().find(
        {
            "$or": [
                {"status": MeetingStatus.QUEUED},
                {"status": MeetingStatus.PROCESSING, "updated_at": {"$lt": stale.isoformat()}},
            ]
        },
        {"owner_id": 1, "source": 1, "created_at": 1, "attempts": 1},
    ):
        if not job_queue.is_queued(doc["_id"]):
            _enqueue(doc)
            restored += 1
    return restored


def queue_stats() -> dict:
    """Numbers for /metrics: counts by status, oldest waiting job, recent durations."""
    col = mongo.meetings()
    by_status = {d["_id"]: d["n"] for d in col.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
    oldest = col.find_one({"status": MeetingStatus.QUEUED}, {"created_at": 1}, sort=[("created_at", 1)])
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    secs = [
        (
            datetime.fromisoformat(d["processing_completed_at"]) - datetime.fromisoformat(d["processing_started_at"])
        ).total_seconds()
        for d in col.find(
            {"status": MeetingStatus.COMPLETED, "processing_completed_at": {"$gt": cutoff}},
            {"processing_started_at": 1, "processing_completed_at": 1},
        )
        if d.get("processing_started_at") and d.get("processing_completed_at")
    ]
    totals = next(
        col.aggregate(
            [
                {
                    "$group": {
                        "_id": None,
                        "audio": {"$sum": {"$ifNull": ["$usage.audio_seconds", 0]}},
                        "sent": {"$sum": {"$ifNull": ["$usage.audio_sent_seconds", 0]}},
                        "tokens": {"$sum": {"$ifNull": ["$usage.llm_tokens", 0]}},
                    }
                }
            ]
        ),
        {"audio": 0, "sent": 0, "tokens": 0},
    )
    return {
        "by_status": by_status,
        "oldest_queued_seconds": (
            (datetime.now(UTC) - datetime.fromisoformat(oldest["created_at"])).total_seconds() if oldest else 0.0
        ),
        "completed_last_hour": len(secs),
        "avg_processing_seconds_last_hour": sum(secs) / len(secs) if secs else 0.0,
        "audio_seconds_total": totals["audio"],
        "audio_seconds_sent_total": totals["sent"],
        "llm_tokens_total": totals["tokens"],
        "answer_cache_hits_total": int(r().get(key("stats", "answer_cache_hits")) or 0),
    }


def set_stage(meeting_id: str, stage: str) -> None:
    _set(meeting_id, {"stage": stage})


def save_segments(meeting_id: str, segments: list, audio_seconds: float | None) -> None:
    _set(meeting_id, {"segments": segments, "audio_seconds": audio_seconds})


def audio_in_use(file_hash: str, exclude_id: str) -> bool:
    """True if another meeting with this audio is still waiting to be processed."""
    return (
        mongo.meetings().find_one(
            {"file_hash": file_hash, "_id": {"$ne": exclude_id}, "status": {"$in": _WAITING}}, {"_id": 1}
        )
        is not None
    )


def delete_meeting(meeting_id: str) -> Meeting | None:
    """Delete a meeting with its search lines, recording pieces, queued job and
    cached answers. Returns the deleted meeting (so the caller can remove its
    audio file), or None if absent."""
    meeting = get_meeting(meeting_id)
    if meeting is None:
        return None
    mongo.segments().delete_many({"meeting_id": meeting_id})
    mongo.passages().delete_many({"meeting_id": meeting_id})
    mongo.recording_chunks().delete_many({"meeting_id": meeting_id})
    job_queue.remove(meeting_id)
    _forget_answers(meeting_id, meeting.owner_id)
    mongo.meetings().delete_one({"_id": meeting_id})
    _changed(meeting_id)
    return meeting


def purge_older_than(days: int) -> list[Meeting]:
    """Delete finished meetings older than `days`, and live recordings that
    were started but never finished more than a day ago. Returns what was deleted.
    (Cached answers expire on their own in Redis.)"""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    abandoned = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    ids = [
        d["_id"]
        for d in mongo.meetings().find(
            {
                "$or": [
                    {"created_at": {"$lt": cutoff}, "status": {"$in": [MeetingStatus.COMPLETED, MeetingStatus.FAILED]}},
                    {"updated_at": {"$lt": abandoned}, "status": MeetingStatus.RECORDING},
                ]
            },
            {"_id": 1},
        )
    ]
    return [m for m in (delete_meeting(i) for i in ids) if m is not None]


def save_chapters(meeting_id: str, chapters: list) -> None:
    _set(meeting_id, {"chapters": chapters})


def save_notes_cache(meeting_id: str, cache: dict) -> None:
    """Checkpoint finished section summaries, so a retry only redoes what's missing.
    Merged into what's stored, so concurrent writers (a live pre-summary and
    the worker) never erase each other's sections."""
    _merge_field(meeting_id, "notes_cache", cache, lambda old, new: {**old, **new}, touch=False)


def add_usage(meeting_id: str, delta: dict) -> None:
    """Add provider usage (tokens, audio seconds) to a meeting's running totals."""
    _merge_field(meeting_id, "usage", delta, merge_usage, touch=True)


def _merge_field(meeting_id, field, value, combine, *, touch: bool) -> None:
    """Read-merge-write with optimistic concurrency: the write only lands if
    nobody changed the field in between; otherwise read again and retry."""
    col = mongo.meetings()
    for _ in range(20):
        doc = col.find_one({"_id": meeting_id}, {field: 1})
        if doc is None:
            return
        current = doc.get(field)
        fields = {field: combine(current or {}, value)}
        if touch:
            fields["updated_at"] = _now()
        if col.update_one({"_id": meeting_id, field: current}, {"$set": fields}).matched_count:
            _changed(meeting_id)
            return
    raise RuntimeError(f"could not update {field} of {meeting_id}: too much contention")


# ---- version cache (Redis) ----
#
# mv:<id>  the fields below as JSON, for VERSION_TTL seconds
# mg:<id>  a generation counter, bumped by every write to the meeting
#
# A reader notes the generation before reading MongoDB and only stores what
# it read if the generation hasn't moved, so a read that raced a write can't
# put an old version back after the write cleared it.

_VERSION_FIELDS = ("owner_id", "status", "stage", "updated_at", "error_message")
VERSION_TTL = 300  # also bounds staleness if a process dies between write and invalidate

_FILL = """
if (redis.call('GET', KEYS[1]) or '') == ARGV[1] then
  redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
  return 1
end
return 0
"""


def _changed(*meeting_ids: str) -> None:
    """Call after every write to a meeting: its cached version is now stale."""
    if not meeting_ids:
        return
    pipe = r().pipeline()
    for meeting_id in meeting_ids:
        pipe.incr(key("mg", meeting_id))
        pipe.expire(key("mg", meeting_id), VERSION_TTL * 2)
        pipe.delete(key("mv", meeting_id))
    pipe.execute()


def _fill_version(meeting_id: str, generation: str, version: dict) -> bool:
    return bool(
        r().eval(
            _FILL,
            2,
            key("mg", meeting_id),
            key("mv", meeting_id),
            generation,
            json.dumps(version),
            VERSION_TTL,
        )
    )


def get_version(meeting_id: str) -> dict | None:
    """What the UI polls (status, stage, error) plus what the ETag is made of,
    without loading the transcript. Served from Redis while nothing changes."""
    cached, generation = r().mget(key("mv", meeting_id), key("mg", meeting_id))
    if cached is not None:
        return json.loads(cached)
    doc = mongo.meetings().find_one({"_id": meeting_id}, {f: 1 for f in _VERSION_FIELDS})
    if doc is None:
        return None
    version = {f: doc.get(f) for f in _VERSION_FIELDS}
    _fill_version(meeting_id, generation or "", version)
    return version


def owner_backlog(owner_id: str) -> int:
    """Meetings this owner has waiting or in progress."""
    return mongo.meetings().count_documents({"owner_id": owner_id, "status": {"$in": _WAITING}})


# ---- answer cache (Redis, expires with the retention period) ----


def cached_answer(cache_key: str) -> dict | None:
    raw = r().get(key("ans", cache_key))
    if raw is None:
        return None
    r().incr(key("stats", "answer_cache_hits"))
    return json.loads(raw)


def store_answer(cache_key: str, owner_id: str, meeting_id: str | None, answer: str, sources: list) -> None:
    ttl = max(config.RETENTION_DAYS, 1) * 86400
    index = key("ans", "m", meeting_id) if meeting_id else key("ans", "o", owner_id)
    pipe = r().pipeline()
    pipe.set(key("ans", cache_key), json.dumps({"answer": answer, "sources": sources}), ex=ttl)
    pipe.sadd(index, cache_key)
    pipe.expire(index, ttl)
    pipe.execute()


def _forget_answers(meeting_id: str, owner_id: str) -> None:
    """Cached answers quote the meeting: drop them, and the owner's cross-meeting ones."""
    indexes = [key("ans", "m", meeting_id), key("ans", "o", owner_id)]
    cached = set().union(*(r().smembers(i) for i in indexes))
    if cached:
        r().delete(*(key("ans", c) for c in cached))
    r().delete(*indexes)


# ---- passages for retrieval by meaning (see services/semantic.py) ----


def meetings_to_embed(version: str, *, skip: str | None = None, limit: int = 5) -> list[str]:
    """Completed meetings whose passages aren't embedded with `version` yet
    (ignoring ones marked `skip`), oldest first."""
    docs = (
        mongo.meetings()
        .find({"status": MeetingStatus.COMPLETED, "semantic": {"$nin": [version, skip]}}, {"_id": 1})
        .sort([("created_at", 1)])
        .limit(limit)
    )
    return [d["_id"] for d in docs]


def mark_embedded(meeting_id: str, version: str) -> bool:
    """Record that a meeting's passages are embedded. False if it was deleted meanwhile."""
    matched = mongo.meetings().update_one({"_id": meeting_id}, {"$set": {"semantic": version}}).matched_count
    _changed(meeting_id)
    return bool(matched)


def delete_passages(meeting_id: str) -> None:
    mongo.passages().delete_many({"meeting_id": meeting_id})


# ---- search ----


def search_segments(owner_id: str, terms: list[str], limit: int = 30, meeting_id: str | None = None) -> list[dict]:
    """BM25-ranked transcript lines matching any of `terms`, for one owner
    (optionally one meeting). Each hit: meeting_id, title, filename, seg_index, start, text."""
    if not terms:
        return []
    filters = [{"equals": {"path": "owner_id", "value": owner_id}}]
    if meeting_id is not None:
        filters.append({"equals": {"path": "meeting_id", "value": meeting_id}})
    pipeline = [
        {
            "$search": {
                "index": "segments_text",
                "compound": {"must": [{"text": {"query": " ".join(terms), "path": "text"}}], "filter": filters},
            }
        },
        {"$limit": limit},
        {"$project": {"_id": 0, "meeting_id": 1, "title": 1, "filename": 1, "seg_index": 1, "start": 1, "text": 1}},
    ]
    return list(mongo.segments().aggregate(pipeline))


# ---- live recording pieces ----


def add_recording_chunk(meeting_id: str, seq: int, offset_seconds: float, audio_path: str, file_hash: str) -> bool:
    """Register an uploaded piece. Returns False if this seq was already received
    (client retry), so a duplicate never double-counts audio."""
    try:
        mongo.recording_chunks().insert_one(
            {
                "meeting_id": meeting_id,
                "seq": seq,
                "offset_seconds": offset_seconds,
                "audio_path": audio_path,
                "file_hash": file_hash,
                "status": "pending",
                "segments": [],
            }
        )
        return True
    except DuplicateKeyError:
        return False


def save_chunk_segments(meeting_id: str, seq: int, segments: list) -> None:
    mongo.recording_chunks().update_one(
        {"meeting_id": meeting_id, "seq": seq}, {"$set": {"status": "done", "segments": segments}}
    )


def list_recording_chunks(meeting_id: str) -> list[dict]:
    return list(mongo.recording_chunks().find({"meeting_id": meeting_id}, {"_id": 0}).sort("seq", 1))


def chunk_audio_in_use(file_hash: str) -> bool:
    return mongo.recording_chunks().find_one({"file_hash": file_hash, "status": "pending"}, {"_id": 1}) is not None
