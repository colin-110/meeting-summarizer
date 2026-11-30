import os
import subprocess
import sys
import time

from backend.app.core import config
from backend.app.database import job_queue
from backend.app.database.meetings_repo import (
    claim_next,
    create_meeting,
    defer,
    delete_meeting,
    get_meeting,
    list_meetings,
    purge_older_than,
    recover_queue,
    renew_lease,
    save_summary,
    save_transcript,
    update_status,
)
from backend.app.database.redis_store import key, r
from backend.app.models.meeting import MeetingStatus
from backend.app.services.worker import WorkerPool
from tests.conftest import eventually


def _queued(name, h="h", owner="o", source="upload"):
    m = create_meeting(name, h, f"a/{name}", owner_id=owner, source=source)
    update_status(m.id, MeetingStatus.QUEUED)
    return m


def _expire_lease(meeting_id):
    """Its worker 'died': the lease is already past."""
    r().zadd(key("q", "leases"), {meeting_id: 0}, xx=True)


def test_claim_next_takes_oldest_queued_once():
    first = _queued("one.mp3", "h1")
    second = _queued("two.mp3", "h2")

    assert claim_next() == first.id
    assert claim_next() == second.id
    assert claim_next() is None

    claimed = get_meeting(first.id)
    assert claimed.status == MeetingStatus.PROCESSING
    assert claimed.attempts == 1


def test_expired_lease_is_reclaimed_then_abandoned_after_max_attempts(monkeypatch):
    monkeypatch.setattr(config, "MAX_JOB_ATTEMPTS", 3)
    m = _queued("one.mp3")

    assert claim_next() == m.id
    assert claim_next() is None  # leased: nobody else can take it

    for expected_attempts in (2, 3):
        _expire_lease(m.id)
        assert claim_next() == m.id
        assert get_meeting(m.id).attempts == expected_attempts

    _expire_lease(m.id)
    assert claim_next() is None
    failed = get_meeting(m.id)
    assert failed.status == MeetingStatus.FAILED
    assert "abandoned" in failed.error_message
    assert not job_queue.is_queued(m.id)


def test_heartbeat_keeps_a_running_job_leased():
    m = _queued("one.mp3")
    claim_next()
    _expire_lease(m.id)
    renew_lease(m.id)
    assert claim_next() is None


def test_deferred_job_waits_and_does_not_burn_an_attempt():
    m = _queued("one.mp3")
    claim_next()
    defer(m.id, 60, "waiting for AI capacity")
    deferred = get_meeting(m.id)
    assert deferred.status == MeetingStatus.QUEUED and deferred.attempts == 0
    assert deferred.stage == "waiting for AI capacity"
    assert claim_next() is None  # not before its delay

    defer(m.id, 0, "ready")
    assert claim_next() == m.id


def test_finished_jobs_leave_the_queue():
    m = _queued("one.mp3")
    claim_next()
    update_status(m.id, MeetingStatus.COMPLETED)
    assert not job_queue.is_queued(m.id)
    assert job_queue.depth() == 0
    assert r().hlen(key("q", "running")) == 0  # nothing left counted as running


def test_finished_live_recordings_go_first():
    upload = _queued("upload.mp3", "h1")
    recording = _queued("live.webm", "h2", source="recording")

    assert claim_next() == recording.id  # someone pressed Stop and is waiting
    assert claim_next() == upload.id


def test_owner_with_fewer_running_jobs_goes_first():
    busy = [_queued(f"b{i}.mp3", f"hb{i}", owner="busy") for i in range(3)]
    quiet = _queued("q.mp3", "hq", owner="quiet")

    assert claim_next() == busy[0].id  # oldest
    assert claim_next() == quiet.id  # "busy" already has one running
    assert claim_next() == busy[1].id


def test_queue_is_rebuilt_from_mongodb_if_redis_loses_it():
    a, b = _queued("a.mp3", "h1"), _queued("b.mp3", "h2")
    for k in r().scan_iter(config.REDIS_PREFIX + ":q:*"):
        r().delete(k)  # Redis restarted without its data
    assert claim_next() is None

    assert recover_queue() == 2
    assert {claim_next(), claim_next()} == {a.id, b.id}
    assert recover_queue() == 0  # running jobs aren't re-added


def test_deleted_meeting_is_dropped_from_the_queue():
    m = _queued("one.mp3")
    delete_meeting(m.id)
    assert claim_next() is None
    assert not job_queue.is_queued(m.id)


def test_two_processes_never_claim_the_same_job():
    """Real OS processes racing on the same Redis queue."""
    ids = {_queued(f"j{i}.mp3", f"h{i}").id for i in range(40)}
    script = (
        "from backend.app.database.meetings_repo import claim_next\n"
        "out = []\n"
        "while (i := claim_next()) is not None: out.append(i)\n"
        "print(','.join(out))"
    )
    env = dict(os.environ, REDIS_PREFIX=config.REDIS_PREFIX)
    procs = [
        subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True, env=env) for _ in range(4)
    ]
    claimed = [x for p in procs for x in p.communicate(timeout=60)[0].strip().split(",") if x]
    assert sorted(claimed) == sorted(ids)  # every job exactly once, across 4 processes


def test_worker_pool_processes_queued_jobs(monkeypatch):
    done = []

    def fake_run(meeting_id):
        done.append(meeting_id)
        update_status(meeting_id, MeetingStatus.COMPLETED)

    monkeypatch.setattr("backend.app.services.worker.processing_service.run", fake_run)
    a, b = _queued("a.mp3", "h1"), _queued("b.mp3", "h2")

    pool = WorkerPool(2)
    pool.start()
    try:
        assert eventually(lambda: len(done) == 2, timeout=5)
    finally:
        pool.stop()

    assert sorted(done) == sorted([a.id, b.id])  # each job ran exactly once


def test_idle_worker_wakes_as_soon_as_a_job_is_queued(monkeypatch):
    monkeypatch.setattr(
        "backend.app.services.worker._IDLE_POLL_SECONDS", 30
    )  # only a wake-up can explain a fast pickup
    started = []
    monkeypatch.setattr("backend.app.services.worker.processing_service.run", lambda i: started.append(time.time()))

    pool = WorkerPool(1)
    pool.start()
    try:
        time.sleep(0.3)  # let it go idle
        queued_at = time.time()
        _queued("a.mp3")
        assert eventually(lambda: started, timeout=5)
        assert started[0] - queued_at < 1.0
    finally:
        pool.stop()


def test_worker_survives_a_crashing_job(monkeypatch):
    monkeypatch.setattr("backend.app.services.worker._IDLE_POLL_SECONDS", 0.05)
    calls = []

    def flaky(meeting_id):
        calls.append(meeting_id)
        if len(calls) == 1:
            raise RuntimeError("boom")
        update_status(meeting_id, MeetingStatus.COMPLETED)

    monkeypatch.setattr("backend.app.services.worker.processing_service.run", flaky)
    _queued("a.mp3", "h1")
    _queued("b.mp3", "h2")

    pool = WorkerPool(1)
    pool.start()
    try:
        assert eventually(lambda: len(calls) == 2, timeout=5)
    finally:
        pool.stop()


def test_search_pagination_and_owner_scoping():
    mine = create_meeting("a.mp3", "h1", "a/a.mp3", owner_id="me")
    save_transcript(mine.id, "we talked about the quarterly budget and hiring")
    save_summary(mine.id, "Budget review.", [], [], title="Budget Planning")
    other = create_meeting("b.mp3", "h2", "a/b.mp3", owner_id="someone-else")
    save_transcript(other.id, "budget budget budget")
    save_summary(other.id, "Secret.", [], [], title="Their Budget")

    hits = eventually(lambda: list_meetings("me", query="budget"))
    assert [h["id"] for h in hits] == [mine.id]
    assert "[[" in hits[0]["snippet"]
    assert list_meetings("me", query="hir")[0]["id"] == mine.id  # prefix match
    assert list_meetings("me", query='"; db.dropDatabase(); --') == []  # just words, never code
    assert list_meetings("me", query="   ") == []

    for i in range(5):
        create_meeting(f"p{i}.mp3", f"hp{i}", "a/p.mp3", owner_id="pager")
    page1 = list_meetings("pager", limit=3, offset=0)
    page2 = list_meetings("pager", limit=3, offset=3)
    assert len(page1) == 3 and len(page2) == 2
    assert not {m["id"] for m in page1} & {m["id"] for m in page2}
    assert "transcript" not in page1[0]  # list view never loads transcripts


def test_delete_and_purge():
    m = create_meeting("a.mp3", "h1", "a/a.mp3", owner_id="me")
    save_transcript(m.id, "searchable words")
    save_summary(m.id, "s", [], [], title="t")
    update_status(m.id, MeetingStatus.COMPLETED)
    assert eventually(lambda: list_meetings("me", query="searchable"))

    assert delete_meeting(m.id).id == m.id
    assert get_meeting(m.id) is None
    assert eventually(lambda: list_meetings("me", query="searchable") == [])  # removed from the index too
    assert delete_meeting(m.id) is None

    old = create_meeting("o.mp3", "h2", "a/o.mp3", owner_id="me")
    update_status(old.id, MeetingStatus.COMPLETED)
    assert purge_older_than(0)[0].id == old.id
    assert get_meeting(old.id) is None
