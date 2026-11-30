from backend.app.database import mongo
from backend.app.database.init_db import _all_search_indexes, _covers, init_db
from backend.app.database.meetings_repo import (
    create_meeting,
    find_leader_by_hash,
    get_meeting,
    list_meetings,
    save_segments,
    save_summary,
    save_transcript,
    search_segments,
    update_status,
)
from backend.app.models.meeting import MeetingStatus
from tests.conftest import eventually


def test_create_and_get_meeting():
    meeting = create_meeting("call.mp3", "hash123", "data/audio/call.mp3")

    assert meeting.status == MeetingStatus.UPLOADED
    fetched = get_meeting(meeting.id)
    assert fetched.filename == "call.mp3"
    assert fetched.file_hash == "hash123"


def test_get_meeting_missing_returns_none():
    assert get_meeting("does-not-exist") is None


def test_update_status_sets_timestamps():
    meeting = create_meeting("call.mp3", "hash123", "audio/call.mp3")

    update_status(meeting.id, MeetingStatus.PROCESSING)
    processing = get_meeting(meeting.id)
    assert processing.status == MeetingStatus.PROCESSING
    assert processing.processing_started_at is not None

    update_status(meeting.id, MeetingStatus.FAILED, error_message="ASR timed out")
    failed = get_meeting(meeting.id)
    assert failed.status == MeetingStatus.FAILED
    assert failed.error_message == "ASR timed out"
    assert failed.processing_completed_at is not None


def test_save_transcript_and_summary():
    meeting = create_meeting("call.mp3", "hash123", "audio/call.mp3")

    save_transcript(meeting.id, "hello world")
    save_summary(
        meeting.id,
        "Short summary",
        ["Decision one"],
        [{"task": "Follow up", "assignee": "Alex", "deadline": "Friday"}],
    )

    result = get_meeting(meeting.id)
    assert result.transcript == "hello world"
    assert result.summary == "Short summary"
    assert result.key_decisions == ["Decision one"]
    assert result.action_items[0]["task"] == "Follow up"


def test_find_leader_by_hash_returns_earliest_non_failed_meeting():
    first = create_meeting("call.mp3", "duphash", "audio/call.mp3")
    second = create_meeting("call-copy.mp3", "duphash", "audio/call-copy.mp3")

    # Still just UPLOADED, not completed — the earliest one is still the leader.
    assert find_leader_by_hash("duphash").id == first.id

    update_status(first.id, MeetingStatus.COMPLETED)
    assert find_leader_by_hash("duphash").id == first.id
    assert second.id  # second was never consulted, just documenting it exists


def test_find_leader_by_hash_skips_failed_meetings():
    first = create_meeting("call.mp3", "duphash", "audio/call.mp3")
    second = create_meeting("call-copy.mp3", "duphash", "audio/call-copy.mp3")

    update_status(first.id, MeetingStatus.FAILED, error_message="boom")

    assert find_leader_by_hash("duphash").id == second.id


def test_find_leader_by_hash_returns_none_for_unknown_hash():
    assert find_leader_by_hash("no-such-hash") is None


def test_save_summary_persists_title_and_open_questions():
    meeting = create_meeting("call.mp3", "hash123", "audio/call.mp3")

    save_summary(
        meeting.id,
        "Short summary",
        ["Decision one"],
        [{"task": "Follow up", "assignee": "Alex", "deadline": "Friday"}],
        title="Weekly Sync",
        open_questions=["Who owns the budget review?"],
    )

    result = get_meeting(meeting.id)
    assert result.title == "Weekly Sync"
    assert result.open_questions == ["Who owns the budget review?"]


def test_save_summary_defaults_title_and_open_questions_when_omitted():
    meeting = create_meeting("call.mp3", "hash123", "audio/call.mp3")

    save_summary(meeting.id, "Short summary", ["Decision one"], [])

    result = get_meeting(meeting.id)
    assert result.title is None
    assert result.open_questions == []


def test_documents_missing_newer_fields_still_load():
    # A meeting written before fields like title/usage existed must load with defaults.
    mongo.meetings().insert_one(
        {
            "_id": "legacy-id",
            "filename": "old.mp3",
            "file_hash": "oldhash",
            "audio_path": "audio/old.mp3",
            "status": "COMPLETED",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "some_field_from_the_future": 1,
        }
    )

    preserved = get_meeting("legacy-id")
    assert preserved.filename == "old.mp3"
    assert preserved.title is None
    assert preserved.open_questions == []
    assert preserved.usage == {}


def test_init_db_is_safe_to_run_again(caplog):
    init_db()
    with caplog.at_level("INFO", logger="backend.app.database.init_db"):
        init_db()
    assert not [r for r in caplog.records if "search index" in r.getMessage()]  # nothing created or updated
    for collection, model in _all_search_indexes().items():
        names = [i["name"] for i in mongo.db()[collection].list_search_indexes()]
        assert names.count(model.document["name"]) == 1


def test_index_definitions_compare_against_what_atlas_stores():
    wanted = {"fields": [{"type": "vector", "numDimensions": 512}], "mappings": {"dynamic": False}}
    stored = {
        "fields": [{"type": "vector", "numDimensions": 512, "quantization": "none"}],
        "mappings": {"dynamic": False, "fields": {}},
        "analyzer": "lucene.standard",
    }
    assert _covers(stored, wanted)  # Atlas adds its defaults: still the same index
    assert not _covers({**stored, "fields": [{"type": "vector", "numDimensions": 256}]}, wanted)
    assert not _covers({**stored, "fields": []}, wanted)
    assert not _covers(None, wanted)


def _summarized(owner, title, lines):
    meeting = create_meeting(f"{title}.mp3", title, "a.mp3", owner_id=owner)
    save_segments(meeting.id, [{"start": i * 5.0, "end": i * 5.0 + 5, "text": t} for i, t in enumerate(lines)], 60)
    save_transcript(meeting.id, " ".join(lines))
    save_summary(meeting.id, f"About {title}.", [], [], title=title)
    return meeting


def test_search_matches_word_forms_and_highlights_them():
    m = _summarized("o1", "Planning", ["We reviewed the budgets for next quarter.", "Then lunch."])

    hits = eventually(lambda: list_meetings("o1", query="budget"))
    assert [h["id"] for h in hits] == [m.id]
    assert "[[budgets]]" in hits[0]["snippet"]


def test_search_matches_while_typing_a_word():
    m = _summarized("o1", "Planning", ["We reviewed the budgets for next quarter."])

    assert [h["id"] for h in eventually(lambda: list_meetings("o1", query="budg"))] == [m.id]


def test_search_only_sees_the_owners_meetings():
    _summarized("o1", "Mine", ["budget talk"])
    theirs = _summarized("o2", "Theirs", ["budget talk"])

    assert [h["id"] for h in eventually(lambda: list_meetings("o2", query="budget"))] == [theirs.id]
    assert eventually(lambda: len(list_meetings(None, query="budget")) == 2)


def test_search_ignores_punctuation_only_queries():
    assert list_meetings("o1", query="!!! ???") == []


def test_segment_search_ranks_lines_and_respects_scope():
    a = _summarized("o1", "Alpha", ["Priya sends the budget Friday.", "Unrelated chatter."])
    b = _summarized("o1", "Beta", ["The budget is approved."])
    _summarized("o2", "Other", ["budget budget budget"])

    hits = eventually(lambda: len(search_segments("o1", ["budget"])) == 2 and search_segments("o1", ["budget"]))
    assert {h["meeting_id"] for h in hits} == {a.id, b.id}
    assert all("budget" in h["text"].lower() for h in hits)
    assert {"meeting_id", "title", "filename", "seg_index", "start", "text"} <= set(hits[0])

    only_a = eventually(lambda: search_segments("o1", ["budget"], meeting_id=a.id))
    assert [h["text"] for h in only_a] == ["Priya sends the budget Friday."]
    assert search_segments("o1", []) == []
