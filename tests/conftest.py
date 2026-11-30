"""Test-wide setup.

Tests run against real MongoDB (Atlas Local, with Atlas Search) and Redis:
`docker compose -f docker-compose.dev.yml up -d`. Each run uses its own
database, and each test starts with empty collections and its own Redis key
prefix, so tests never see each other's data. No background workers unless a
test starts its own.
"""

import os
import time
import uuid

import pytest

_RUN = uuid.uuid4().hex[:8]
os.environ["WORKER_CONCURRENCY"] = "0"
# Tests simulate different clients through X-Forwarded-For.
os.environ["TRUST_PROXY_HEADERS"] = "true"
os.environ.pop("GROQ_API_KEY", None)
# Never read the developer's .env: tests must not reach the real AI provider.
os.environ["ENV_FILE"] = ""
# Subprocesses (worker, e2e server) inherit these, so they use the test database too.
os.environ["MONGODB_DB"] = f"test_{_RUN}"
os.environ["REDIS_PREFIX"] = f"test:{_RUN}"


@pytest.fixture(scope="session", autouse=True)
def _services():
    from backend.app.core import config
    from backend.app.database import mongo, redis_store
    from backend.app.database.init_db import init_db

    if not (mongo.ping() and redis_store.ping()):
        pytest.exit("MongoDB and Redis must be running: docker compose -f docker-compose.dev.yml up -d", returncode=1)
    init_db(wait_for_search=True)
    yield
    mongo.client().drop_database(config.MONGODB_DB)
    _delete_keys(f"test:{_RUN}*")


def _delete_keys(pattern: str) -> None:
    from backend.app.database.redis_store import r

    batch = list(r().scan_iter(pattern, count=500))
    for i in range(0, len(batch), 500):
        r().delete(*batch[i : i + 500])


@pytest.fixture(autouse=True)
def _isolated_data(monkeypatch):
    from backend.app.core import config
    from backend.app.database import mongo

    for name in ("meetings", "segments", "passages", "recording_chunks"):
        mongo.db()[name].delete_many({})
    prefix = f"test:{_RUN}:{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(config, "REDIS_PREFIX", prefix)
    yield
    _delete_keys(prefix + ":*")


def eventually(check, timeout: float = 10.0):
    """Atlas Search indexes new documents within about a second; wait for it."""
    deadline = time.time() + timeout
    while True:
        result = check()
        if result or time.time() > deadline:
            return result
        time.sleep(0.1)


def wait_indexed(meeting_id: str, timeout: float = 10.0) -> None:
    """Wait until Atlas Search has indexed this meeting and all its lines."""
    from backend.app.database import mongo

    doc = mongo.meetings().find_one({"_id": meeting_id}, {"owner_id": 1, "segments": 1})
    lines = len(doc.get("segments") or [])

    def searchable(index, collection, path, value):
        return [
            d["_id"]
            for d in collection.aggregate(
                [
                    {"$search": {"index": index, "compound": {"filter": [{"equals": {"path": path, "value": value}}]}}},
                    {"$project": {"_id": 1}},
                ]
            )
        ]

    def done():
        if meeting_id not in searchable("meetings_text", mongo.meetings(), "owner_id", doc["owner_id"]):
            return False
        return len(searchable("segments_text", mongo.segments(), "meeting_id", meeting_id)) >= lines

    assert eventually(done, timeout), f"meeting {meeting_id} was not indexed within {timeout}s"
