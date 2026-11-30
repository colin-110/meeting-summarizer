"""Indexes for MongoDB, created at startup. Safe to run any number of times."""

import time

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import OperationFailure
from pymongo.operations import SearchIndexModel

from backend.app.core.logging import get_logger
from backend.app.database import mongo

log = get_logger(__name__)

_ENGLISH = {"type": "string", "analyzer": "lucene.english"}

# Atlas Search indexes (Lucene, BM25). owner_id / meeting_id are `token`
# fields so a search is filtered to one user inside the index itself.
SEARCH_INDEXES = {
    "meetings": SearchIndexModel(
        name="meetings_text",
        definition={
            "mappings": {
                "dynamic": False,
                "fields": {
                    "owner_id": {"type": "token"},
                    "title": _ENGLISH,
                    "summary": _ENGLISH,
                    "transcript": _ENGLISH,
                },
            }
        },
    ),
    "segments": SearchIndexModel(
        name="segments_text",
        definition={
            "mappings": {
                "dynamic": False,
                "fields": {"owner_id": {"type": "token"}, "meeting_id": {"type": "token"}, "text": _ENGLISH},
            }
        },
    ),
}


def init_db(*, wait_for_search: bool = False) -> None:
    m = mongo.meetings()
    m.create_index([("owner_id", ASCENDING), ("created_at", DESCENDING)])
    m.create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    m.create_index("file_hash")
    mongo.segments().create_index([("meeting_id", ASCENDING), ("seg_index", ASCENDING)])
    chunks = mongo.recording_chunks()
    chunks.create_index([("meeting_id", ASCENDING), ("seq", ASCENDING)], unique=True)
    chunks.create_index([("file_hash", ASCENDING), ("status", ASCENDING)])
    _ensure_search_indexes(wait=wait_for_search)


def _ensure_search_indexes(*, wait: bool) -> None:
    for collection, model in SEARCH_INDEXES.items():
        col = mongo.db()[collection]
        if collection not in mongo.db().list_collection_names():
            mongo.db().create_collection(collection)
        name = model.document["name"]
        try:
            if not list(col.list_search_indexes(name)):
                col.create_search_index(model)
                log.info("created search index %s", name)
        except OperationFailure as exc:
            # A plain mongod (not Atlas / atlas-local) has no search: the app
            # still runs, but searching and Q&A retrieval won't find anything.
            log.warning("search index %s unavailable: %s", name, exc)
            return
    if wait:
        wait_until_searchable()


def wait_until_searchable(timeout: float = 120) -> None:
    deadline = time.time() + timeout
    for collection, model in SEARCH_INDEXES.items():
        name = model.document["name"]
        while True:
            idx = list(mongo.db()[collection].list_search_indexes(name))
            if idx and idx[0].get("queryable"):
                break
            if time.time() > deadline:
                raise TimeoutError(f"search index {name} not ready after {timeout}s")
            time.sleep(0.5)
