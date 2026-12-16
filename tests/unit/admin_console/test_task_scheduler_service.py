import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED

from apps.admin_console.database.repositories.schedule_status_repository import (
    ScheduleStatusRepository,
)
from apps.admin_console.database.repositories.task_preset_repository import (
    TaskPresetRepository,
)
from apps.admin_console.services import task_scheduler_service as scheduler_module
from apps.admin_console.services.task_scheduler_service import TaskSchedulerService
from apps.admin_console.services.schedule_alert_service import STAGE_LAUNCH, STAGE_MISSED


def _preset_row(preset_id="preset-1", **overrides):
    row = {
        "id": preset_id,
        "title": "Test Preset",
        "description": "d",
        "goal": "Do the thing",
        "profile": "flash",
        "category": "flash",
        "tag": "Test",
        "apps": [],
        "required_packages": [],
        "match_mode": "any",
        "priority": 60,
        "is_builtin": False,
        "created_at": "2026-09-23T00:00:00+00:00",
        "updated_at": "2026-09-23T00:00:00+00:00",
    }
    row.update(overrides)
    return row


class _FakeTaskQueueService:
    def __init__(self):
        self.calls = []
        # When set, returned verbatim instead of the default success response,
        # so tests can simulate rejection responses.
        self.next_response = None

    async def enqueue_tasks(self, goals, profile="flash", **kwargs):
        self.calls.append({"goals": goals, "profile": profile, **kwargs})
        if self.next_response is not None:
            return self.next_response
        return {"status": "queued"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    preset_repo = TaskPresetRepository(tmp_path / "presets.db")
    preset_repo.create(_preset_row("preset-1", title="Test Preset"))
    preset_repo.create(_preset_row("preset-2", title="Other Preset"))
    status_repo = ScheduleStatusRepository(tmp_path / "status.db")
    fake_queue = _FakeTaskQueueService()

    monkeypatch.setattr(scheduler_module, "task_preset_repository", preset_repo)
    monkeypatch.setattr(scheduler_module, "schedule_status_repository", status_repo)
    monkeypatch.setattr(scheduler_module, "task_queue_service", fake_queue)

    svc = TaskSchedulerService(db_path=tmp_path / "jobs.db")
    monkeypatch.setattr(scheduler_module, "task_scheduler_service", svc)
    svc.start()
    yield SimpleNamespace(
        service=svc, preset_repo=preset_repo, status_repo=status_repo, queue=fake_queue
    )
    svc.shutdown()


def test_create_schedule_cron_returns_serialized_job(env):
    result = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * 1,3,5")

    assert result["schedule_type"] == "cron"
    assert result["cron_expression"] == "0 9 * * 1,3,5"
    assert result["preset_title"] == "Test Preset"
    assert result["next_run_time"] is not None
    assert result["paused"] is False


def test_create_schedule_once_returns_serialized_job(env):
    run_at = (datetime.now() + timedelta(days=1)).isoformat()

    result = env.service.create_schedule("preset-1", "once", run_at=run_at)

    assert result["schedule_type"] == "once"
    assert result["run_at"] is not None
    assert result["cron_expression"] is None


def test_once_schedule_run_at_round_trips_through_update(env):
    """The `run_at` a create returns must be accepted verbatim by update().

    Regression: `DateTrigger` localizes a naive run_date, so serializing it
    with `.isoformat()` produced an offset-bearing string that (a) renders
    blank in `<input type="datetime-local">` and (b) blew up in
    `_build_trigger` with an uncaught `TypeError` (aware vs. naive compare)
    when the UI saved it straight back -- surfacing as a 500 on edit.
    """
    run_at = (datetime.now() + timedelta(days=1)).isoformat()
    created = env.service.create_schedule("preset-1", "once", run_at=run_at)

    # Exactly what the UI puts in the datetime-local input and sends back.
    assert "+" not in created["run_at"]
    assert created["run_at"] == datetime.strptime(created["run_at"], "%Y-%m-%dT%H:%M").strftime(
        "%Y-%m-%dT%H:%M"
    )

    updated = env.service.update_schedule(
        created["id"], "preset-1", "once", run_at=created["run_at"]
    )

    assert updated is not None
    assert updated["schedule_type"] == "once"
    assert updated["run_at"] == created["run_at"]


@pytest.mark.parametrize("offset_hours", [0, 8, -5])
def test_build_trigger_accepts_timezone_aware_run_at(offset_hours):
    """An offset-bearing `run_at` must not blow up the past-datetime check.

    Regression: `run_date <= datetime.now()` compared an aware datetime to a
    naive one, raising `TypeError` -- which the router's `except ValueError`
    does not catch, so it surfaced as a 500 instead of a 422.
    """
    tz = timezone(timedelta(hours=offset_hours))
    future = (datetime.now(tz) + timedelta(days=1)).isoformat()
    past = (datetime.now(tz) - timedelta(days=1)).isoformat()

    assert scheduler_module._build_trigger("once", future, None) is not None
    with pytest.raises(ValueError):
        scheduler_module._build_trigger("once", past, None)


def test_create_schedule_returns_none_for_unknown_preset(env):
    assert (
        env.service.create_schedule("does-not-exist", "cron", cron_expression="0 9 * * *") is None
    )


def test_create_schedule_rejects_bad_cron_expression(env):
    with pytest.raises(ValueError):
        env.service.create_schedule("preset-1", "cron", cron_expression="not a cron")


def test_create_schedule_rejects_past_run_at(env):
    past = (datetime.now() - timedelta(days=1)).isoformat()

    with pytest.raises(ValueError):
        env.service.create_schedule("preset-1", "once", run_at=past)


def test_list_schedules_returns_all_created(env):
    env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.service.create_schedule("preset-1", "cron", cron_expression="0 18 * * *")

    assert len(env.service.list_schedules()) == 2


def test_get_schedule_returns_none_for_missing_id(env):
    assert env.service.get_schedule("does-not-exist") is None


def test_update_schedule_changes_preset_and_trigger(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    updated = env.service.update_schedule(
        created["id"], "preset-2", "cron", cron_expression="0 18 * * *"
    )

    assert updated["preset_id"] == "preset-2"
    assert updated["preset_title"] == "Other Preset"
    assert updated["cron_expression"] == "0 18 * * *"


def test_update_schedule_returns_none_for_missing_id(env):
    assert (
        env.service.update_schedule(
            "does-not-exist", "preset-1", "cron", cron_expression="0 9 * * *"
        )
        is None
    )


def test_update_schedule_returns_none_for_unknown_new_preset(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    assert (
        env.service.update_schedule(
            created["id"], "does-not-exist", "cron", cron_expression="0 9 * * *"
        )
        is None
    )


def test_delete_schedule_removes_job_and_status_row(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.status_repo.set(created["id"], "2026-09-23T00:00:00", "queued")

    assert env.service.delete_schedule(created["id"]) is True
    assert env.service.get_schedule(created["id"]) is None
    assert env.status_repo.get(created["id"]) is None


def test_delete_schedule_returns_false_for_missing_id(env):
    assert env.service.delete_schedule("does-not-exist") is False


def test_pause_and_resume_cron_schedule(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    paused = env.service.pause_schedule(created["id"])
    assert paused["paused"] is True

    resumed = env.service.resume_schedule(created["id"])
    assert resumed["paused"] is False


def test_pause_once_schedule_raises_value_error(env):
    run_at = (datetime.now() + timedelta(days=1)).isoformat()
    created = env.service.create_schedule("preset-1", "once", run_at=run_at)

    with pytest.raises(ValueError):
        env.service.pause_schedule(created["id"])


def test_pause_returns_none_for_missing_id(env):
    assert env.service.pause_schedule("does-not-exist") is None


@pytest.mark.asyncio
async def test_run_scheduled_task_enqueues_and_records_status(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert env.queue.calls == [
        {
            "goals": ["Do the thing"],
            "profile": "flash",
            "schedule_id": created["id"],
            "schedule_preset_title": "Test Preset",
        }
    ]
    status = env.status_repo.get(created["id"])
    assert status["last_status"] == "queued"
    assert status["last_run_at"] is not None


@pytest.mark.asyncio
async def test_job_fires_via_real_scheduler_loop(tmp_path, monkeypatch):
    """A `once` schedule actually fires through APScheduler's own timer.

    Deliberately self-contained (no `env` fixture): `start()` must be called
    from *inside* a running event loop so `asyncio.get_running_loop()`
    succeeds and the scheduler binds to the real loop -- the production path
    taken by `on_startup()`. Every other test here starts the service
    synchronously, which takes the unbound-loop fallback branch where
    triggers never fire, and invokes `run_scheduled_task` as a plain call.
    """
    preset_repo = TaskPresetRepository(tmp_path / "presets.db")
    preset_repo.create(_preset_row("preset-1", title="Test Preset"))
    status_repo = ScheduleStatusRepository(tmp_path / "status.db")
    fake_queue = _FakeTaskQueueService()

    monkeypatch.setattr(scheduler_module, "task_preset_repository", preset_repo)
    monkeypatch.setattr(scheduler_module, "schedule_status_repository", status_repo)
    monkeypatch.setattr(scheduler_module, "task_queue_service", fake_queue)

    svc = TaskSchedulerService(db_path=tmp_path / "jobs.db")
    monkeypatch.setattr(scheduler_module, "task_scheduler_service", svc)
    svc.start()
    assert svc._owned_event_loop is None, "start() should have bound to the running loop"

    try:
        run_at = (datetime.now() + timedelta(seconds=1)).isoformat()
        created = svc.create_schedule("preset-1", "once", run_at=run_at)

        # Generous margin: this assertion is about *whether* the scheduler
        # fires the job at all, not about its timing precision. Poll on the
        # queue call rather than the status row: a fired `once` job's status
        # row is deleted again immediately (it was auto-removed from the
        # scheduler by the time run_scheduled_task's cleanup check runs), so
        # it is not a reliable "did it fire" signal to poll on.
        for _ in range(40):
            await asyncio.sleep(0.1)
            if fake_queue.calls:
                break

        assert fake_queue.calls == [
            {
                "goals": ["Do the thing"],
                "profile": "flash",
                "schedule_id": created["id"],
                "schedule_preset_title": "Test Preset",
            }
        ]
        assert svc.get_schedule(created["id"]) is None, "fired once-job should be auto-removed"
        assert status_repo.get(created["id"]) is None, (
            "fired once-job's status row should be cleaned up"
        )
    finally:
        svc.shutdown()


@pytest.mark.asyncio
async def test_run_scheduled_task_cleans_up_status_for_a_removed_once_job(env):
    """A fired one-shot's status row is cleaned up, not left orphaned.

    Manually removing the job simulates what APScheduler's own firing
    machinery does to a `once` job right after it runs -- deterministic and
    fast, unlike waiting on the real timer (covered separately by
    `test_job_fires_via_real_scheduler_loop`).
    """
    run_at = (datetime.now() + timedelta(days=1)).isoformat()
    created = env.service.create_schedule("preset-1", "once", run_at=run_at)
    env.service.scheduler.remove_job(created["id"])

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert env.queue.calls == [
        {
            "goals": ["Do the thing"],
            "profile": "flash",
            "schedule_id": created["id"],
            "schedule_preset_title": "Test Preset",
        }
    ]
    assert env.status_repo.get(created["id"]) is None


@pytest.mark.asyncio
async def test_run_scheduled_task_keeps_status_for_a_still_scheduled_cron_job(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    status = env.status_repo.get(created["id"])
    assert status["last_status"] == "queued"


@pytest.mark.asyncio
async def test_run_scheduled_task_handles_deleted_preset(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.preset_repo.delete("preset-1")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    status = env.status_repo.get(created["id"])
    assert status["last_status"] == "error: preset deleted"
    assert env.service.get_schedule(created["id"]) is None
    assert env.queue.calls == []


def test_handle_scheduler_event_records_missed(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id="sched_missed_1")
    )

    status = env.status_repo.get("sched_missed_1")
    assert status is not None
    assert status["last_status"] == "missed"
    assert status["last_run_at"] is not None


def test_handle_scheduler_event_records_error(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_err_1", exception=ValueError("boom"))
    )

    assert env.status_repo.get("sched_err_1")["last_status"] == "error: boom"


def test_handle_scheduler_event_flattens_and_truncates(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(
            code=EVENT_JOB_ERROR,
            job_id="sched_err_2",
            exception=RuntimeError("line1\nline2\n" + "x" * 300),
        )
    )

    stored = env.status_repo.get("sched_err_2")["last_status"]
    assert "\n" not in stored
    assert len(stored) <= 207  # "error: " prefix + at most 200 chars of message


def test_handle_scheduler_event_ignores_other_event_codes(env):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_EXECUTED, job_id="sched_ok_1", exception=None)
    )

    assert env.status_repo.get("sched_ok_1") is None


@pytest.mark.asyncio
async def test_run_scheduled_task_passes_schedule_id(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert env.queue.calls[0]["schedule_id"] == created["id"]


@pytest.mark.asyncio
async def test_run_scheduled_task_records_rejected_enqueue(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.queue.next_response = {"status": "rejected", "error": "device not attached"}

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    status = env.status_repo.get(created["id"])
    assert status["last_status"].startswith("error:")
    assert "device not attached" in status["last_status"]


@pytest.mark.asyncio
async def test_run_scheduled_task_treats_duplicate_response_as_queued(env):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    # A duplicate submission short-circuit: the task is already queued, so
    # this response must not be mistaken for a rejection.
    env.queue.next_response = {
        "status": "queued",
        "enqueued_count": 0,
        "tasks": [],
        "total_queued": 1,
    }

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert env.status_repo.get(created["id"])["last_status"] == "queued"


@pytest.mark.asyncio
async def test_run_scheduled_task_rejected_once_keeps_error_row(env):
    run_at = (datetime.now() + timedelta(days=1)).isoformat()
    created = env.service.create_schedule("preset-1", "once", run_at=run_at)
    # Simulate what APScheduler's firing machinery does to a `once` job right
    # after it runs (deterministic, unlike waiting on the real timer): the
    # job is gone, but a rejected enqueue's error row must survive the
    # once-job cleanup instead of vanishing silently.
    env.service.scheduler.remove_job(created["id"])
    env.queue.next_response = {"status": "rejected", "error": "device not attached"}

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    status = env.status_repo.get(created["id"])
    assert status is not None
    assert status["last_status"].startswith("error:")


@pytest.mark.asyncio
async def test_job_error_event_writes_status_via_real_scheduler_loop(tmp_path, monkeypatch):
    """An enqueue exception surfaces as an error status row via EVENT_JOB_ERROR.

    Self-contained like `test_job_fires_via_real_scheduler_loop`: start() must
    run inside a real event loop so the job actually fires, the fake queue
    raises, and the listener registered in start() records the failure.
    """
    preset_repo = TaskPresetRepository(tmp_path / "presets.db")
    preset_repo.create(_preset_row("preset-1", title="Test Preset"))
    status_repo = ScheduleStatusRepository(tmp_path / "status.db")

    class _RaisingQueue:
        def __init__(self):
            self.calls = []

        async def enqueue_tasks(self, goals, profile="flash", **kwargs):
            self.calls.append({"goals": goals, "profile": profile, **kwargs})
            raise ValueError("device pool offline")

    fake_queue = _RaisingQueue()

    monkeypatch.setattr(scheduler_module, "task_preset_repository", preset_repo)
    monkeypatch.setattr(scheduler_module, "schedule_status_repository", status_repo)
    monkeypatch.setattr(scheduler_module, "task_queue_service", fake_queue)

    svc = TaskSchedulerService(db_path=tmp_path / "jobs.db")
    monkeypatch.setattr(scheduler_module, "task_scheduler_service", svc)
    svc.start()

    try:
        run_at = (datetime.now() + timedelta(seconds=1)).isoformat()
        created = svc.create_schedule("preset-1", "once", run_at=run_at)

        row = None
        for _ in range(40):
            await asyncio.sleep(0.1)
            row = status_repo.get(created["id"])
            if row is not None:
                break

        assert fake_queue.calls, "job should have fired and called enqueue_tasks"
        assert row is not None, "EVENT_JOB_ERROR listener should have written a status row"
        assert row["last_status"] == "error: device pool offline"
        assert svc.get_schedule(created["id"]) is None, "failed once-job should be auto-removed"
    finally:
        svc.shutdown()


def test_handle_scheduler_event_ignores_missing_exception(env):
    """A malformed event without an `exception` attribute must not raise."""
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_malformed_1")
    )

    assert env.status_repo.get("sched_malformed_1") is None


def test_handle_scheduler_event_ignores_missing_code(env):
    """A malformed event without a `code` attribute must not raise."""
    scheduler_module._handle_scheduler_event(SimpleNamespace(job_id="sched_malformed_2"))

    assert env.status_repo.get("sched_malformed_2") is None


@pytest.fixture
def alert_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler_module.schedule_alert_service, "is_enabled", lambda: True)
    monkeypatch.setattr(
        scheduler_module.schedule_alert_service,
        "submit_schedule_failure",
        lambda **kwargs: calls.append(kwargs),
    )
    return calls


@pytest.fixture(autouse=True)
def _no_live_alerts(monkeypatch):
    """Never let a test post to a developer's real GitHub, even if .env configures it."""
    monkeypatch.delenv("ARTEMIS_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ARTEMIS_GITHUB_ISSUE_REPO", raising=False)


@pytest.mark.asyncio
async def test_run_scheduled_task_reports_deleted_preset_failure(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    env.preset_repo.delete("preset-1")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert alert_calls == [
        dict(
            schedule_name="(preset deleted)",
            stage=STAGE_LAUNCH,
            reason="preset deleted",
            goal=None,
        )
    ]


@pytest.mark.asyncio
async def test_run_scheduled_task_reports_rejected_enqueue_with_full_reason(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    long_reason = "device not attached " * 20  # well past the 200-char status cap
    env.queue.next_response = {"status": "rejected", "error": long_reason}

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert alert_calls == [
        dict(
            schedule_name="Test Preset",
            stage=STAGE_LAUNCH,
            reason=long_reason,
            goal="Do the thing",
        )
    ]


@pytest.mark.asyncio
async def test_run_scheduled_task_does_not_alert_when_queued(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    await scheduler_module.run_scheduled_task("preset-1", created["id"])

    assert alert_calls == []


def test_handle_scheduler_event_reports_missed(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id=created["id"])
    )

    assert alert_calls == [
        dict(
            schedule_name="Test Preset",
            stage=STAGE_MISSED,
            reason="错过了触发时间（服务器可能当时未运行）",
            goal="Do the thing",
            schedule_id=None,
        )
    ]


def test_handle_scheduler_event_reports_error_with_untruncated_reason(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    message = "line1\nline2 " + "x" * 300

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id=created["id"], exception=RuntimeError(message))
    )

    call = alert_calls[0]
    assert call["schedule_name"] == "Test Preset"
    assert call["stage"] == STAGE_LAUNCH
    assert "\n" not in call["reason"]
    assert len(call["reason"]) == 312


def test_handle_scheduler_event_reports_unknown_job_name(env, alert_calls):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id="no-such-job")
    )

    assert alert_calls[0]["schedule_name"] == "(未知 schedule)"
    assert alert_calls[0]["schedule_id"] == "no-such-job"


def test_handle_scheduler_event_does_not_alert_without_exception(env, alert_calls):
    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_x", exception=None)
    )

    assert alert_calls == []


def test_handle_scheduler_event_reports_goal(env, alert_calls):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id=created["id"])
    )

    assert alert_calls[0]["goal"] == "Do the thing"


def test_handle_scheduler_event_keeps_context_after_job_removal(env, alert_calls, monkeypatch):
    """A `once` job is removed before its failure event is delivered; the alert must still name it."""
    monkeypatch.setattr(scheduler_module, "_schedule_contexts", {})
    created = env.service.create_schedule("preset-1", "once", run_at=_tomorrow())
    env.service.scheduler.remove_job(created["id"])

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id=created["id"], exception=ValueError("boom"))
    )

    assert alert_calls[0]["schedule_name"] == "Test Preset"
    assert alert_calls[0]["goal"] == "Do the thing"
    assert alert_calls[0]["schedule_id"] is None  # the name is known, so no id is needed


def test_start_remembers_persisted_jobs(env, monkeypatch):
    """Jobs already in the job store when the scheduler starts are known to the alert too."""
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    monkeypatch.setattr(scheduler_module, "_schedule_contexts", {})
    svc = TaskSchedulerService(db_path=env.service.db_path)
    monkeypatch.setattr(scheduler_module, "task_scheduler_service", svc)
    svc.start()
    try:
        assert scheduler_module._schedule_contexts[created["id"]]["title"] == "Test Preset"
    finally:
        svc.shutdown()


def test_scheduler_event_alert_does_nothing_when_disabled(env, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("no schedule lookup or dispatch expected while alerts are disabled")

    monkeypatch.setattr(scheduler_module.schedule_alert_service, "is_enabled", lambda: False)
    monkeypatch.setattr(
        scheduler_module.schedule_alert_service, "submit_schedule_failure", unexpected
    )
    monkeypatch.setattr(env.service, "scheduler", None)

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_ERROR, job_id="sched_1", exception=ValueError("boom"))
    )


def test_scheduler_event_alert_survives_lookup_error(env, alert_calls, monkeypatch):
    created = env.service.create_schedule("preset-1", "cron", cron_expression="0 9 * * *")
    monkeypatch.setattr(scheduler_module, "_schedule_contexts", {})
    monkeypatch.setattr(
        scheduler_module.task_preset_repository,
        "get",
        lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("db locked")),
    )

    scheduler_module._handle_scheduler_event(
        SimpleNamespace(code=EVENT_JOB_MISSED, job_id=created["id"])
    )

    assert alert_calls[0]["schedule_name"] == "(未知 schedule)"
    assert alert_calls[0]["schedule_id"] == created["id"]


@pytest.mark.asyncio
async def test_job_error_event_reports_once_schedule_name_and_goal(tmp_path, monkeypatch):
    """A failing `once` job fires, is auto-removed, and its alert still names it."""
    preset_repo = TaskPresetRepository(tmp_path / "presets.db")
    preset_repo.create(_preset_row("preset-1", title="Test Preset"))
    status_repo = ScheduleStatusRepository(tmp_path / "status.db")

    class _RaisingQueue:
        async def enqueue_tasks(self, goals, profile="flash", **kwargs):
            raise ValueError("device pool offline")

    calls = []
    monkeypatch.setattr(scheduler_module, "task_preset_repository", preset_repo)
    monkeypatch.setattr(scheduler_module, "schedule_status_repository", status_repo)
    monkeypatch.setattr(scheduler_module, "task_queue_service", _RaisingQueue())
    monkeypatch.setattr(scheduler_module.schedule_alert_service, "is_enabled", lambda: True)
    monkeypatch.setattr(
        scheduler_module.schedule_alert_service,
        "submit_schedule_failure",
        lambda **kwargs: calls.append(kwargs),
    )

    svc = TaskSchedulerService(db_path=tmp_path / "jobs.db")
    monkeypatch.setattr(scheduler_module, "task_scheduler_service", svc)
    svc.start()
    try:
        run_at = (datetime.now() + timedelta(seconds=1)).isoformat()
        created = svc.create_schedule("preset-1", "once", run_at=run_at)

        for _ in range(40):
            await asyncio.sleep(0.1)
            if calls:
                break

        assert calls, "the failed once-job should have raised an alert"
        assert calls[0]["schedule_name"] == "Test Preset"
        assert calls[0]["goal"] == "Do the thing"
        assert calls[0]["stage"] == STAGE_LAUNCH
    finally:
        svc.shutdown()


def _tomorrow():
    return (datetime.now() + timedelta(days=1)).isoformat()
