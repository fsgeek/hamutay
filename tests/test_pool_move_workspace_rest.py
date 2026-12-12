"""A workspace refusal preserves the event and pauses the heartbeat."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hamutay import events
from hamutay.anthropic_direct import WORKSPACE_ENV, WorkspaceLimitReached
from hamutay.heartbeat import HeartbeatLoop


UTC = timezone.utc
NOW = datetime(2026, 12, 12, 23, 45, tzinfo=UTC)
MIDNIGHT = datetime(2026, 12, 13, tzinfo=UTC)
NEXT_MIDNIGHT = datetime(2026, 12, 14, tzinfo=UTC)
PERIOD_END = datetime(2027, 1, 1, tzinfo=UTC)
WORKSPACE = "wrkspc_door"
EPISODE = f"workspace_limit:{WORKSPACE}"
REASON = "workspace_limit_reached"
API_MESSAGE = "Your workspace's spend limit has been reached."
LIMIT = {"status": 402, "error_type": "billing_error", "message": API_MESSAGE}


@pytest.fixture
def store(tmp_path):
    return events.EventStore(tmp_path / "events.jsonl")


@pytest.fixture
def refused_session():
    error = WorkspaceLimitReached(402, "billing_error", API_MESSAGE)
    return SimpleNamespace(exchange=Mock(side_effect=error))


def _enqueue(store, created_at):
    event = events.build_inbound_event(
        purpose="Keep this knock in the queue", sender="validation", label="workspace-rest",
    )
    event["created_at"] = created_at.isoformat()
    store.append(event)
    return event


def test_run_next_event_fails_the_run_and_repends_the_same_event(store, refused_session):
    original = _enqueue(store, NOW - timedelta(hours=1))
    earlier = NOW - timedelta(minutes=10)
    _, earlier_run = store.claim_next_pending(now=earlier)
    _, deferred = store.append_failed_with_deferral(
        event=original, run_id=earlier_run["run_id"],
        exc=RuntimeError("anthropic-direct error 529: overloaded"), now=earlier,
    )
    assert deferred["detail"]["transient_retry"] == 1

    with pytest.raises(WorkspaceLimitReached):
        events.run_next_event(refused_session, store, now=NOW)

    running, failed, pending = events.EventStore(store.path).read_records()[-3:]
    assert [row["status"] for row in (running, failed, pending)] == [
        "running", "failed", "pending",
    ]
    assert all(row["event_id"] == original["event_id"] for row in (running, failed, pending))
    assert failed["run_id"] == running["run_id"]
    assert failed["detail"]["workspace_limit"] is True
    assert not failed["detail"].get("transient")
    assert "retry_at" not in failed["detail"]
    assert pending["created_at"] == original["created_at"]
    assert pending["purpose"] == original["purpose"]
    assert "transient_retry" not in pending["detail"]
    assert store.next_pending(now=NOW) == pending


def test_run_pending_events_halts_even_with_stop_on_failure_disabled(store, refused_session):
    first = _enqueue(store, NOW - timedelta(minutes=2))
    second = _enqueue(store, NOW - timedelta(minutes=1))

    batch = events.run_pending_events(
        refused_session, store, limit=3, stop_on_failure=False, now=NOW,
    )

    refused_session.exchange.assert_called_once()
    assert batch["ran"] == 1
    failure, = batch["results"]
    assert failure["status"] == "failed"
    assert failure["workspace_limit"] == LIMIT
    assert store.next_pending(now=NOW)["event_id"] == first["event_id"]
    assert [row for row in store.read_records() if row["event_id"] == second["event_id"]] == [second]


@pytest.fixture
def heartbeat_harness(store, monkeypatch):
    # Local time is still the previous day at the UTC retry boundary.
    local = timezone(timedelta(hours=-7))
    clock = SimpleNamespace(now=NOW.astimezone(local))
    monkeypatch.setenv(WORKSPACE_ENV, WORKSPACE)
    binding = SimpleNamespace(door="test-door", members=SimpleNamespace(plaza=object()))
    send = Mock(return_value={"seq": 12})
    run_pending = Mock()

    def idle_pass(binding, *, now, memo):
        return {}, memo

    def new_loop():
        return HeartbeatLoop(
            SimpleNamespace(), events.EventStore(store.path),
            now=lambda: clock.now, run_pending=run_pending,
            assembly=binding, assembly_pass=idle_pass, plaza_pass=idle_pass,
            plaza_send=send, credit_pool=SimpleNamespace(period_end=PERIOD_END),
        )

    def statuses():
        return [row for row in store.read_records() if row["record_type"] == "heartbeat_status"]

    return new_loop, clock, run_pending, send, statuses


def _refused_batch():
    return {"ran": 1, "results": [{"status": "failed", "workspace_limit": LIMIT.copy()}]}


def _assert_rest_status(row, resumes_at, *, continuing=False):
    assert row["status"] == "resting"
    assert row["reason"] == REASON
    detail = row["detail"]
    assert detail["episode_id"] == EPISODE
    assert detail["workspace_id"] == WORKSPACE
    assert datetime.fromisoformat(detail["resumes_at"]) == resumes_at
    assert datetime.fromisoformat(detail["period_end"]) == PERIOD_END
    assert {key: detail[key] for key in LIMIT} == LIMIT
    assert bool(detail.get("continuation")) == continuing


def test_heartbeat_retries_at_utc_midnight_and_posts_once_per_episode(heartbeat_harness):
    new_loop, clock, run_pending, send, statuses = heartbeat_harness
    run_pending.side_effect = [
        _refused_batch(), _refused_batch(),
        {"ran": 1, "results": [{"status": "completed", "response_text": "awake"}]},
        _refused_batch(),
    ]
    loop = new_loop()

    assert loop.step()["state"] == "resting"
    _assert_rest_status(statuses()[-1], MIDNIGHT)
    send.assert_called_once()
    post = send.call_args.kwargs
    assert post["to"] == "plaza"
    for fragment in (
        "harness for door:test-door (automated)", WORKSPACE, API_MESSAGE,
        MIDNIGHT.isoformat(), "a share can be released",
    ):
        assert fragment in post["text"]

    clock.now = MIDNIGHT - timedelta(seconds=1)
    before_poll = statuses()
    assert loop.step() == {"state": "resting", "sleep_seconds": 1.0, "batch": None}
    run_pending.assert_called_once()
    assert statuses() == before_poll

    clock.now = MIDNIGHT
    assert loop.step()["state"] == "resting"
    _assert_rest_status(statuses()[-1], NEXT_MIDNIGHT, continuing=True)
    assert events._rest_episodes(statuses(), now=clock.now)[0]["end"] is None
    assert run_pending.call_count == 2
    send.assert_called_once()

    clock.now = NEXT_MIDNIGHT
    assert loop.step()["state"] == "quiet"
    episode, = events._rest_episodes(statuses(), now=clock.now)
    assert episode["end"] == NEXT_MIDNIGHT
    assert run_pending.call_count == 3
    send.assert_called_once()

    # The same workspace can reach its limit again after a successful wake.
    clock.now += timedelta(minutes=1)
    assert loop.step()["state"] == "resting"
    _assert_rest_status(statuses()[-1], NEXT_MIDNIGHT + timedelta(days=1))
    assert send.call_count == 2


def test_heartbeat_boot_retries_immediately_with_no_duplicate_post(heartbeat_harness):
    new_loop, clock, run_pending, send, statuses = heartbeat_harness
    run_pending.side_effect = [_refused_batch(), _refused_batch()]
    assert new_loop().step()["state"] == "resting"
    send.assert_called_once()

    clock.now += timedelta(minutes=1)
    assert clock.now < MIDNIGHT
    restarted = new_loop()
    restarted.boot()
    run_pending.assert_called_once()
    assert restarted.step()["state"] == "resting"

    assert run_pending.call_count == 2
    assert run_pending.call_args.kwargs["now"] == clock.now
    send.assert_called_once()
    _assert_rest_status(statuses()[-1], MIDNIGHT, continuing=True)
    episode, = events._rest_episodes(statuses(), now=clock.now)
    assert episode["end"] is None


def test_workspace_rest_explanation_quotes_api_message_and_retry_time():
    explanation = events._rest_episode_because({
        "reason": REASON,
        "detail": {
            "workspace_id": WORKSPACE, "message": API_MESSAGE,
            "resumes_at": MIDNIGHT.isoformat(),
        },
    })

    assert WORKSPACE in explanation
    assert f'"{API_MESSAGE}"' in explanation
    assert MIDNIGHT.isoformat() in explanation
