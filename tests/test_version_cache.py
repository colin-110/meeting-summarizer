"""The Redis cache in front of what the UI polls (meetings_repo.get_version)."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.database import meetings_repo as repo
from backend.app.database import mongo
from backend.app.database.redis_store import key, r
from backend.app.models.meeting import MeetingStatus

TOKEN = "t" * 32
OWNER = hashlib.sha256(TOKEN.encode()).hexdigest()


def _meeting(status=MeetingStatus.UPLOADED):
    return repo.create_meeting("a.mp3", "h1", "a/a.mp3", owner_id=OWNER, status=status)


def _sneak_write(meeting_id, **fields):
    """Change MongoDB behind the repository's back (no invalidation)."""
    mongo.meetings().update_one({"_id": meeting_id}, {"$set": fields})


@pytest.fixture
def no_mongo_reads(monkeypatch):
    """Fail the test if anything reads a meeting from MongoDB."""

    def guard():
        raise AssertionError("read MongoDB")

    def arm():
        monkeypatch.setattr(mongo, "meetings", guard)

    return arm


def test_second_read_comes_from_redis():
    m = _meeting()
    assert repo.get_version(m.id)["status"] == MeetingStatus.UPLOADED
    _sneak_write(m.id, status="SOMETHING ELSE")
    assert repo.get_version(m.id)["status"] == MeetingStatus.UPLOADED  # cached
    assert r().ttl(key("mv", m.id)) <= repo.VERSION_TTL


def test_missing_meeting_is_not_cached():
    assert repo.get_version("nope") is None
    assert not r().exists(key("mv", "nope"))


@pytest.mark.parametrize(
    "write, field, expected",
    [
        (lambda i: repo.update_status(i, MeetingStatus.COMPLETED), "status", MeetingStatus.COMPLETED),
        (lambda i: repo.update_status(i, MeetingStatus.FAILED, error_message="bad"), "error_message", "bad"),
        (lambda i: repo.set_stage(i, "transcribing"), "stage", "transcribing"),
        (lambda i: repo.save_transcript(i, "words"), "stage", "stale"),
        (lambda i: repo.add_usage(i, {"audio_seconds": 1}), "stage", "stale"),
        (lambda i: repo.save_notes_cache(i, {"s": 1}), "stage", "stale"),
    ],
)
def test_every_write_clears_the_cached_version(write, field, expected):
    m = _meeting()
    repo.get_version(m.id)
    _sneak_write(m.id, stage="stale")  # only a real invalidation will reveal this
    write(m.id)
    fresh = repo.get_version(m.id)
    assert fresh[field] == expected
    assert fresh == {f: mongo.meetings().find_one({"_id": m.id}).get(f) for f in repo._VERSION_FIELDS}


def test_queue_transitions_clear_the_cached_version():
    m = _meeting()
    repo.update_status(m.id, MeetingStatus.QUEUED)
    assert repo.get_version(m.id)["status"] == MeetingStatus.QUEUED
    assert repo.claim_next() == m.id
    assert repo.get_version(m.id)["stage"] == "starting"
    repo.defer(m.id, 60, "waiting for AI capacity")
    assert repo.get_version(m.id)["stage"] == "waiting for AI capacity"


def test_abandoned_jobs_clear_the_cached_version(monkeypatch):
    monkeypatch.setattr(config, "MAX_JOB_ATTEMPTS", 1)
    m = _meeting()
    repo.update_status(m.id, MeetingStatus.QUEUED)
    repo.claim_next()
    assert repo.get_version(m.id)["status"] == MeetingStatus.PROCESSING
    r().zadd(key("q", "leases"), {m.id: 0}, xx=True)  # its worker died
    repo.claim_next()
    assert repo.get_version(m.id)["status"] == MeetingStatus.FAILED


def test_deleted_meeting_is_gone_from_the_cache():
    m = _meeting()
    repo.get_version(m.id)
    repo.delete_meeting(m.id)
    assert repo.get_version(m.id) is None


def test_a_read_that_raced_a_write_does_not_cache_the_old_version():
    m = _meeting()
    # A reader notes the generation and reads MongoDB...
    generation = r().get(key("mg", m.id)) or ""
    old = {f: mongo.meetings().find_one({"_id": m.id}).get(f) for f in repo._VERSION_FIELDS}
    # ...a write lands and clears the cache before the reader stores what it read.
    repo.update_status(m.id, MeetingStatus.COMPLETED)
    assert repo._fill_version(m.id, generation, old) is False
    assert repo.get_version(m.id)["status"] == MeetingStatus.COMPLETED


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    from backend.app.main import app

    with TestClient(app) as c:
        yield c


def test_polling_status_never_reaches_mongodb(client, no_mongo_reads):
    m = _meeting(MeetingStatus.QUEUED)
    headers = {"X-Owner-Token": TOKEN}
    client.get(f"/api/v1/meetings/{m.id}/status", headers=headers)  # warms the cache
    no_mongo_reads()
    for _ in range(3):
        body = client.get(f"/api/v1/meetings/{m.id}/status", headers=headers).json()
        assert body == {"id": m.id, "status": MeetingStatus.QUEUED, "stage": None, "error_message": None}


def test_unchanged_meeting_gets_304_without_mongodb(client, no_mongo_reads):
    m = _meeting()
    headers = {"X-Owner-Token": TOKEN}
    etag = client.get(f"/api/v1/meetings/{m.id}", headers=headers).headers["etag"]
    no_mongo_reads()
    again = client.get(f"/api/v1/meetings/{m.id}", headers={**headers, "If-None-Match": etag})
    assert again.status_code == 304


def test_cached_status_is_still_private(client):
    m = _meeting()
    client.get(f"/api/v1/meetings/{m.id}/status", headers={"X-Owner-Token": TOKEN})
    stranger = {"X-Owner-Token": "s" * 32}
    assert client.get(f"/api/v1/meetings/{m.id}/status", headers=stranger).status_code == 404
    assert client.get(f"/api/v1/meetings/{m.id}", headers=stranger).status_code == 404


def test_status_follows_processing_through_the_api(client):
    m = _meeting(MeetingStatus.QUEUED)
    headers = {"X-Owner-Token": TOKEN}
    assert client.get(f"/api/v1/meetings/{m.id}/status", headers=headers).json()["status"] == MeetingStatus.QUEUED
    repo.claim_next()
    repo.set_stage(m.id, "summarizing")
    body = client.get(f"/api/v1/meetings/{m.id}/status", headers=headers).json()
    assert (body["status"], body["stage"]) == (MeetingStatus.PROCESSING, "summarizing")
    repo.update_status(m.id, MeetingStatus.COMPLETED)
    assert client.get(f"/api/v1/meetings/{m.id}/status", headers=headers).json()["status"] == MeetingStatus.COMPLETED
