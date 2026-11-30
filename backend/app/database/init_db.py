"""Indexes for MongoDB, created at startup. Safe to run any number of times."""

import time

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import OperationFailure
from pymongo.operations import SearchIndexModel

from backend.app.core import config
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


PASSAGE_INDEX = "passages_vector"


def _vector_index() -> SearchIndexModel:
    """Atlas Vector Search over passage embeddings; owner_id and meeting_id
    are filter fields so a question only ever sees its owner's meetings."""
    return SearchIndexModel(
        name=PASSAGE_INDEX,
        type="vectorSearch",
        definition={
            "fields": [
                {
                    "type": "vector",
                    "path": "embedding",
                    "numDimensions": config.EMBEDDING_DIMENSIONS,
                    "similarity": "cosine",
                },
                {"type": "filter", "path": "owner_id"},
                {"type": "filter", "path": "meeting_id"},
            ]
        },
    )


def _all_search_indexes() -> dict[str, SearchIndexModel]:
    return {**SEARCH_INDEXES, "passages": _vector_index()}


def init_db(*, wait_for_search: bool = False) -> None:
    m = mongo.meetings()
    m.create_index([("owner_id", ASCENDING), ("created_at", DESCENDING)])
    m.create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    m.create_index("file_hash")
    mongo.segments().create_index([("meeting_id", ASCENDING), ("seg_index", ASCENDING)])
    chunks = mongo.recording_chunks()
    chunks.create_index([("meeting_id", ASCENDING), ("seq", ASCENDING)], unique=True)
    chunks.create_index([("file_hash", ASCENDING), ("status", ASCENDING)])
    m.create_index([("status", ASCENDING), ("semantic", ASCENDING)])
    mongo.passages().create_index("meeting_id")
    _ensure_search_indexes(wait=wait_for_search)


def _covers(stored, wanted) -> bool:
    """True if every setting we ask for is in the stored definition (Atlas
    adds its defaults to what it stores, so equality would always fail)."""
    if isinstance(wanted, dict):
        return isinstance(stored, dict) and all(k in stored and _covers(stored[k], v) for k, v in wanted.items())
    if isinstance(wanted, list):
        return isinstance(stored, list) and len(stored) == len(wanted) and all(map(_covers, stored, wanted))
    return stored == wanted


def _recreate(col, model: SearchIndexModel, timeout: float = 120) -> None:
    name = model.document["name"]
    col.drop_search_index(name)
    deadline = time.time() + timeout
    while list(col.list_search_indexes(name)):  # dropping is asynchronous
        if time.time() > deadline:
            raise TimeoutError(f"search index {name} still dropping after {timeout}s")
        time.sleep(0.5)
    col.create_search_index(model)


def _ensure_search_indexes(*, wait: bool) -> None:
    for collection, model in _all_search_indexes().items():
        col = mongo.db()[collection]
        if collection not in mongo.db().list_collection_names():
            mongo.db().create_collection(collection)
        name, definition = model.document["name"], model.document["definition"]
        try:
            existing = list(col.list_search_indexes(name))
            if not existing:
                col.create_search_index(model)
                log.info("created search index %s", name)
            elif not _covers(existing[0].get("latestDefinition"), definition):
                if model.document.get("type") == "vectorSearch":
                    # New embedding size: every stored vector is unusable anyway.
                    _recreate(col, model)
                else:
                    col.update_search_index(name, definition)
                log.info("updated search index %s", name)
        except OperationFailure as exc:
            # A plain mongod (not Atlas / atlas-local) has no search: the app
            # still runs, but searching and Q&A retrieval won't find anything.
            log.warning("search index %s unavailable: %s", name, exc)
            return
    if wait:
        wait_until_searchable()


def wait_until_searchable(timeout: float = 120) -> None:
    deadline = time.time() + timeout
    for collection, model in _all_search_indexes().items():
        name = model.document["name"]
        while True:
            idx = list(mongo.db()[collection].list_search_indexes(name))
            if idx and idx[0].get("queryable"):
                break
            if time.time() > deadline:
                raise TimeoutError(f"search index {name} not ready after {timeout}s")
            time.sleep(0.5)
