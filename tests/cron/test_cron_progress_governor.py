"""Progress governor for continuation cron jobs."""

from datetime import datetime, timedelta, timezone
import json

import pytest

from cron.jobs import (
    create_job,
    get_job,
    mark_job_run,
    normalize_progress_snapshot,
    pause_job_for_probe_revision,
    record_job_progress,
    update_job,
)


def snapshot(**criteria):
    return json.dumps(
        {"schema": "hermes.progress.v1", "criteria": criteria},
        sort_keys=True,
        separators=(",", ":"),
    )


def test_unchanged_acceptance_evidence_backs_off_then_pauses(monkeypatch):
    now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: now)
    job = create_job(
        prompt="Finish native GPT acceptance",
        schedule="every 15m",
        deliver="local",
        progress_script="caffe_acceptance_fingerprint.py",
        progress_goal="native GPT acceptance evidence",
    )
    unchanged = snapshot(native_training=False)

    mark_job_run(job["id"], success=True)
    first = record_job_progress(job["id"], before=unchanged, after=unchanged)
    assert first["progress_state"]["no_progress_streak"] == 1
    assert first["state"] == "scheduled"
    assert datetime.fromisoformat(first["next_run_at"]) == now + timedelta(minutes=15)

    mark_job_run(job["id"], success=True)
    second = record_job_progress(job["id"], before=unchanged, after=unchanged)
    assert second["progress_state"]["no_progress_streak"] == 2
    assert second["state"] == "scheduled"
    assert datetime.fromisoformat(second["next_run_at"]) == now + timedelta(minutes=30)

    mark_job_run(job["id"], success=True)
    third = record_job_progress(job["id"], before=unchanged, after=unchanged)
    assert third["progress_state"]["no_progress_streak"] == 3
    assert third["enabled"] is False
    assert third["state"] == "paused"
    assert third["last_status"] == "stalled"
    assert "native GPT acceptance evidence" in third["paused_reason"]
    assert "three consecutive runs" in third["paused_reason"]


def test_changed_acceptance_evidence_resets_stagnation(monkeypatch):
    now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: now)
    job = create_job(
        prompt="Finish native GPT acceptance",
        schedule="every 15m",
        progress_script="caffe_acceptance_fingerprint.py",
        progress_goal="native GPT acceptance evidence",
    )
    unchanged = snapshot(native_training=False, checkpoint_reload=False)
    advanced = snapshot(native_training=True, checkpoint_reload=False)

    mark_job_run(job["id"], success=True)
    record_job_progress(job["id"], before=unchanged, after=unchanged)
    mark_job_run(job["id"], success=True)
    record_job_progress(job["id"], before=unchanged, after=unchanged)
    mark_job_run(job["id"], success=True)
    changed = record_job_progress(job["id"], before=unchanged, after=advanced)

    assert changed["progress_state"]["no_progress_streak"] == 0
    assert changed["progress_state"]["last_fingerprint"] == advanced
    assert changed["state"] == "scheduled"
    assert changed["enabled"] is True
    assert changed["last_status"] == "ok"
    assert datetime.fromisoformat(changed["next_run_at"]) == now + timedelta(minutes=15)


def test_persistence_api_requires_probe_and_bounded_goal_together():
    with pytest.raises(ValueError, match="must be provided together"):
        create_job(
            prompt="bad",
            schedule="every 15m",
            progress_script="probe.py",
        )
    with pytest.raises(ValueError, match="must be provided together"):
        create_job(
            prompt="bad",
            schedule="every 15m",
            progress_goal="acceptance",
        )


def test_persistence_api_resets_streak_when_probe_changes():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="original.py",
        progress_goal="original bounded acceptance",
    )
    update_job(
        job["id"],
        {"progress_state": {"no_progress_streak": 2, "last_fingerprint": "old"}},
    )
    updated = update_job(
        job["id"],
        {
            "progress_probe": {
                "script": "replacement.py",
                "goal": "replacement bounded acceptance",
                "pause_after": 3,
            }
        },
    )
    assert updated is not None
    assert updated["progress_state"] == {
        "no_progress_streak": 0,
        "last_fingerprint": None,
        "achieved_criteria": [],
        "criterion_names": None,
    }


def test_jobs_without_progress_probe_keep_existing_behavior(monkeypatch):
    now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: now)
    job = create_job(prompt="ordinary reminder", schedule="every 15m")

    mark_job_run(job["id"], success=True)

    stored = get_job(job["id"])
    assert "progress_probe" not in stored
    assert "progress_state" not in stored
    assert stored["state"] == "scheduled"
    assert datetime.fromisoformat(stored["next_run_at"]) == now + timedelta(minutes=15)


def test_progress_snapshot_rejects_activity_counters():
    for criterion in (
        "commit_count",
        "commitCount",
        "build_count",
        "pull_request_opened",
        "coverage_report_written",
        "issue_comment_posted",
        "work_completed",
        "file_count",
        "test_count",
        "run_count",
        "revision_count",
        "status_update",
    ):
        with pytest.raises(ValueError, match="activity proxy"):
            normalize_progress_snapshot(snapshot(**{criterion: False}))


def test_progress_criterion_contract_cannot_expand_between_runs():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="acceptance.py",
        progress_goal="bounded capability",
    )
    initial = snapshot(native_training=False)
    first = record_job_progress(job["id"], before=initial, after=initial)
    assert first is not None
    assert first["progress_state"]["criterion_names"] == ["native_training"]

    expanded_before = snapshot(native_training=False, phase_1_completed=False)
    expanded_after = snapshot(native_training=False, phase_1_completed=True)
    second = record_job_progress(
        job["id"], before=expanded_before, after=expanded_after
    )

    assert second is not None
    assert second["enabled"] is False
    assert second["state"] == "paused"
    assert "criterion names changed from the persisted acceptance contract" in second[
        "paused_reason"
    ]
    assert second["progress_state"]["no_progress_streak"] == 1


def test_progress_snapshot_requires_fixed_boolean_criteria():
    with pytest.raises(ValueError, match="boolean"):
        normalize_progress_snapshot(
            json.dumps(
                {"schema": "hermes.progress.v1", "criteria": {"native_training": 17}}
            )
        )


def test_failed_run_keeps_error_status_while_counting_stagnation(monkeypatch):
    now = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: now)
    job = create_job(
        prompt="Finish native GPT acceptance",
        schedule="every 15m",
        progress_script="acceptance.py",
        progress_goal="native GPT acceptance",
    )
    unchanged = snapshot(native_training=False)

    finalized = mark_job_run(
        job["id"],
        success=False,
        error="compiler crashed",
        progress_before=unchanged,
        progress_after=unchanged,
    )

    assert finalized["last_status"] == "error"
    assert finalized["last_error"] == "compiler crashed"
    assert finalized["progress_state"]["no_progress_streak"] == 1


def test_criterion_cannot_regress_and_be_reearned_across_runs():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="probe.py",
        progress_goal="native training",
    )
    first = record_job_progress(
        job["id"],
        before=snapshot(native_training=False),
        after=snapshot(native_training=True),
    )
    assert first is not None
    assert first["progress_state"]["achieved_criteria"] == ["native_training"]

    replay = record_job_progress(
        job["id"],
        before=snapshot(native_training=False),
        after=snapshot(native_training=True),
    )
    assert replay is not None
    assert replay["state"] == "paused"
    assert replay["enabled"] is False
    assert "previously achieved criteria regressed" in replay["paused_reason"]


def test_inflight_old_probe_cannot_mutate_replacement_state():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="old.py",
        progress_goal="old acceptance",
    )
    old_revision = job["progress_probe"]["revision"]
    replacement = update_job(
        job["id"],
        {
            "progress_probe": {
                "script": "new.py",
                "goal": "new acceptance",
                "pause_after": 3,
            }
        },
    )
    assert replacement is not None
    import cron.jobs as jobs_module

    with pytest.raises(jobs_module.StaleProgressRevisionError):
        mark_job_run(
            job["id"],
            False,
            "stale old probe failed",
            progress_before=snapshot(native_training=False),
            progress_after=snapshot(native_training=False),
            progress_revision=old_revision,
        )

    current = get_job(job["id"])
    assert current is not None
    assert current["progress_probe"]["revision"] == replacement["progress_probe"]["revision"]
    assert current["progress_state"]["no_progress_streak"] == 0
    assert current["last_run_at"] is None
    assert current["last_status"] is None
    assert current["last_error"] is None
    assert current["next_run_at"] == replacement["next_run_at"]


def test_failed_old_probe_cannot_pause_replacement():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="old.py",
        progress_goal="old acceptance",
    )
    old_revision = job["progress_probe"]["revision"]
    replacement = update_job(
        job["id"],
        {
            "progress_probe": {
                "script": "new.py",
                "goal": "new acceptance",
                "pause_after": 3,
            }
        },
    )
    assert replacement is not None

    paused = pause_job_for_probe_revision(
        job["id"], old_revision, "old probe failed"
    )

    assert paused is None
    current = get_job(job["id"])
    assert current is not None
    assert current["enabled"] is True
    assert current["state"] == "scheduled"
    assert current["progress_probe"]["revision"] == replacement["progress_probe"]["revision"]


def test_current_failed_probe_pauses_and_clears_due_time():
    job = create_job(
        prompt="guarded",
        schedule="every 15m",
        progress_script="probe.py",
        progress_goal="bounded acceptance",
    )
    paused = pause_job_for_probe_revision(
        job["id"], job["progress_probe"]["revision"], "probe failed"
    )

    assert paused is not None
    assert paused["enabled"] is False
    assert paused["state"] == "paused"
    assert paused["next_run_at"] is None
    assert paused["paused_reason"] == "probe failed"

    finalized = mark_job_run(job["id"], False, "probe failed")
    assert finalized is not None
    assert finalized["state"] == "paused"
    assert finalized["next_run_at"] is None


def test_external_fire_cannot_bypass_backoff(monkeypatch):
    from cron.scheduler_provider import InProcessCronScheduler
    import cron.scheduler as scheduler

    now = datetime.now(timezone.utc)
    job = create_job(
        prompt="Finish native GPT acceptance",
        schedule="every 15m",
        progress_script="acceptance.py",
        progress_goal="native GPT acceptance",
    )
    update_job(job["id"], {"next_run_at": (now + timedelta(minutes=30)).isoformat()})
    stale_view = dict(job)
    stale_view["next_run_at"] = (now - timedelta(minutes=1)).isoformat()
    monkeypatch.setattr("cron.jobs.get_job", lambda job_id: stale_view)
    started = []
    monkeypatch.setattr(
        scheduler,
        "run_one_job",
        lambda *args, **kwargs: started.append(True) or True,
    )

    assert InProcessCronScheduler().fire_due(job["id"]) is False
    assert started == []
