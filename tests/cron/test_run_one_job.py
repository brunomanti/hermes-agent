"""Characterization + unit tests for the `run_one_job` shared helper (Phase 4A).

`tick`'s per-job body (`_process_job`) is the execute → save → deliver → mark
sequence that fires ONE due job. Phase 4A extracts it into a module-level
`run_one_job(job, *, adapters=None, loop=None, verbose=False)` so the external
Chronos provider's `fire_due` can reuse the IDENTICAL body — no duplicated
correctness.

The first test characterizes the sequence as driven through `tick()` (proving
the extraction didn't change `tick`'s behavior); the rest unit-test the
extracted helper directly.
"""
import json

import cron.scheduler as s


def snapshot(**criteria):
    return json.dumps(
        {"schema": "hermes.progress.v1", "criteria": criteria},
        sort_keys=True,
        separators=(",", ":"),
    )


def _patch_pipeline(monkeypatch, *, success=True, output="out", final="final response",
                    error=None, silent_marker_in=None):
    """Patch the job pipeline primitives and record the call order."""
    calls = []

    def fake_run_job(job, *, defer_agent_teardown=None):
        calls.append(("run_job", job["id"]))
        fr = final if silent_marker_in is None else silent_marker_in
        return (success, output, fr, error)

    def fake_save(jid, out):
        calls.append(("save", jid))
        return f"/tmp/{jid}.txt"

    def fake_deliver(job, content, adapters=None, loop=None):
        calls.append(("deliver", job["id"]))
        return None

    def fake_mark(jid, ok, err=None, delivery_error=None, **kwargs):
        calls.append(("mark", jid, ok))
        return {"state": "scheduled"}

    monkeypatch.setattr(s, "run_job", fake_run_job)
    monkeypatch.setattr(s, "save_job_output", fake_save)
    monkeypatch.setattr(s, "_deliver_result", fake_deliver)
    monkeypatch.setattr(s, "mark_job_run", fake_mark)
    return calls


def test_tick_process_job_sequence(monkeypatch):
    """Characterization: a single due job driven through tick() runs the
    sequence run_job → mark → save → deliver, in that order. Bookkeeping
    precedes delivery so delivered state claims are authoritative."""
    calls = _patch_pipeline(monkeypatch)
    monkeypatch.setattr(s, "get_due_jobs", lambda: [{"id": "j1", "name": "t"}])
    monkeypatch.setattr(s, "advance_next_run", lambda jid: True)

    s.tick(verbose=False, sync=True)

    assert [c[0] for c in calls] == ["run_job", "mark", "save", "deliver"]
    assert calls[1] == ("mark", "j1", True)


def test_run_one_job_success_sequence(monkeypatch):
    """The extracted helper runs the same execute→mark→save→deliver sequence
    for a successful job."""
    calls = _patch_pipeline(monkeypatch)

    ok = s.run_one_job({"id": "j2", "name": "t"})

    assert ok is True
    assert [c[0] for c in calls] == ["run_job", "mark", "save", "deliver"]
    assert calls[1] == ("mark", "j2", True)


def test_run_one_job_records_objective_progress_probe(monkeypatch):
    calls = _patch_pipeline(monkeypatch)
    before = snapshot(native_training=False)
    after = snapshot(native_training=True)
    probe_outputs = iter([(True, before), (True, after)])

    def fake_probe(script, workdir=None):
        calls.append(("probe", script))
        return next(probe_outputs)

    def fake_mark(job_id, success, error=None, delivery_error=None, **kwargs):
        calls.append(
            (
                "progress",
                job_id,
                kwargs.get("progress_before"),
                kwargs.get("progress_after"),
            )
        )
        return {"state": "scheduled", "progress_state": {"no_progress_streak": 0}}

    monkeypatch.setattr(s, "_run_job_script", fake_probe)
    monkeypatch.setattr(s, "mark_job_run", fake_mark)

    ok = s.run_one_job(
        {
            "id": "guarded",
            "name": "guarded continuation",
            "progress_probe": {"script": "acceptance.py", "goal": "acceptance"},
            "workdir": "/repo",
        }
    )

    assert ok is True
    assert calls[0] == ("probe", "acceptance.py")
    progress_index = calls.index(("progress", "guarded", before, after))
    deliver_index = next(i for i, call in enumerate(calls) if call[0] == "deliver")
    assert progress_index < deliver_index
    assert [call[0] for call in calls].count("probe") == 2


def test_third_unchanged_run_delivers_pause_explanation(monkeypatch):
    delivered = []
    monkeypatch.setattr(
        s,
        "run_job",
        lambda job, defer_agent_teardown=None: (
            True,
            "ordinary output",
            "Ceremonial third-run update",
            None,
        ),
    )
    unchanged = snapshot(native_training=False)
    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: (True, unchanged))
    monkeypatch.setattr(s, "save_job_output", lambda *a, **k: "/tmp/out")
    monkeypatch.setattr(
        s,
        "mark_job_run",
        lambda *a, **k: {
            "state": "paused",
            "last_status": "stalled",
            "paused_reason": (
                "Paused after three consecutive runs without measurable progress toward "
                "native GPT acceptance. The acceptance evidence did not change; the job "
                "will not keep retrying the same strategy."
            ),
        },
    )
    monkeypatch.setattr(
        s,
        "_deliver_result",
        lambda job, content, **kwargs: delivered.append(content),
    )

    ok = s.run_one_job(
        {
            "id": "guarded-third",
            "name": "guarded continuation",
            "deliver": "origin",
            "progress_probe": {
                "script": "acceptance.py",
                "goal": "native GPT acceptance",
                "pause_after": 3,
            },
            "progress_state": {"no_progress_streak": 2},
        }
    )

    assert ok is True
    assert len(delivered) == 1
    assert "three consecutive runs" in delivered[0]
    assert "native GPT acceptance" in delivered[0]
    assert "Ceremonial" not in delivered[0]


def test_empty_agent_response_does_not_suppress_third_strike_explanation(monkeypatch):
    delivered = []
    monkeypatch.setattr(
        s,
        "run_job",
        lambda job, defer_agent_teardown=None: (True, "", "", None),
    )
    unchanged = snapshot(native_training=False)
    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: (True, unchanged))
    monkeypatch.setattr(s, "save_job_output", lambda *a, **k: "/tmp/out")
    monkeypatch.setattr(
        s,
        "mark_job_run",
        lambda *a, **k: {
            "state": "paused",
            "paused_reason": "Paused after three consecutive runs without measurable progress.",
        },
    )
    monkeypatch.setattr(
        s,
        "_deliver_result",
        lambda job, content, **kwargs: delivered.append(content),
    )

    assert s.run_one_job(
        {
            "id": "empty-third",
            "name": "guarded continuation",
            "deliver": "origin",
            "progress_probe": {"script": "acceptance.py", "goal": "acceptance"},
        }
    ) is True
    assert delivered == ["Paused after three consecutive runs without measurable progress."]


def test_post_probe_failure_preserves_execution_error_and_reconciles_provider(monkeypatch):
    before = snapshot(native_training=False)
    probe_outputs = iter([(True, before), (False, "probe crashed")])
    marked = []
    paused = []
    reconciled = []

    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: next(probe_outputs))
    monkeypatch.setattr(
        s,
        "run_job",
        lambda job, defer_agent_teardown=None: (False, "", "", "compiler crashed"),
    )
    monkeypatch.setattr(
        s,
        "mark_job_run",
        lambda job_id, success, error=None, **kwargs: marked.append((success, error))
        or {"state": "paused"},
    )
    monkeypatch.setattr(
        s,
        "pause_job_for_probe_revision",
        lambda job_id, revision, reason=None: paused.append(reason) or {"state": "paused"},
    )
    monkeypatch.setattr(s, "_notify_provider_jobs_changed", lambda: reconciled.append(True))
    monkeypatch.setattr(s, "save_job_output", lambda *a, **k: "/tmp/out")
    monkeypatch.setattr(s, "_deliver_result", lambda *a, **k: None)

    assert s.run_one_job(
        {
            "id": "post-probe-error",
            "name": "guarded continuation",
            "progress_probe": {"script": "acceptance.py", "goal": "acceptance"},
        }
    ) is True
    assert len(marked) == 1
    assert marked[0][0] is False
    assert "compiler crashed" in marked[0][1]
    assert "probe crashed" in marked[0][1]
    assert paused == [marked[0][1]]
    assert reconciled


def test_stale_pre_probe_failure_cannot_mark_replacement_failed(monkeypatch):
    marked = []
    reconciled = []
    monkeypatch.setattr(
        s, "_run_job_script", lambda *a, **k: (False, "old probe crashed")
    )
    monkeypatch.setattr(s, "pause_job_for_probe_revision", lambda *a, **k: None)
    monkeypatch.setattr(s, "_notify_provider_jobs_changed", lambda: reconciled.append(True))
    monkeypatch.setattr(s, "mark_job_run", lambda *a, **k: marked.append((a, k)))
    monkeypatch.setattr(s, "claim_dispatch", lambda job_id: True)
    monkeypatch.setattr(s, "mark_execution_running", lambda execution_id: None)
    monkeypatch.setattr(s, "finish_execution", lambda *a, **k: None)

    result = s.run_one_job(
        {
            "id": "job-stale-pre",
            "name": "stale-pre",
            "enabled": True,
            "schedule": {"kind": "interval", "value": "15m"},
            "progress_probe": {
                "script": "old.py",
                "goal": "old acceptance",
                "revision": "old-revision",
            },
        }
    )

    assert result is False
    assert marked == []
    assert reconciled == []


def test_stale_post_probe_failure_cannot_pause_replacement(monkeypatch):
    before = snapshot(native_training=False)
    probe_outputs = iter([(True, before), (False, "old probe crashed")])
    marked = []
    delivered = []
    reconciled = []

    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: next(probe_outputs))
    monkeypatch.setattr(
        s,
        "run_job",
        lambda job, defer_agent_teardown=None: (True, "out", "real result", None),
    )
    monkeypatch.setattr(s, "pause_job_for_probe_revision", lambda *a, **k: None)
    def reject_stale_finalization(job_id, success, error=None, **kwargs):
        marked.append((success, error, kwargs))
        raise s.StaleProgressRevisionError("stale revision")

    monkeypatch.setattr(s, "mark_job_run", reject_stale_finalization)
    monkeypatch.setattr(s, "_notify_provider_jobs_changed", lambda: reconciled.append(True))
    monkeypatch.setattr(s, "save_job_output", lambda *a, **k: "/tmp/out")
    monkeypatch.setattr(
        s, "_deliver_result", lambda job, content, **kwargs: delivered.append(content)
    )

    assert s.run_one_job(
        {
            "id": "stale-post-probe",
            "name": "guarded continuation",
            "deliver": "origin",
            "progress_probe": {
                "script": "old.py",
                "goal": "old acceptance",
                "revision": "old-revision",
            },
        }
    ) is False
    assert marked[0][0:2] == (True, None)
    assert marked[0][2]["progress_after"] is None
    assert marked[0][2]["progress_revision"] == "old-revision"
    assert delivered == []
    assert reconciled == []


def test_stale_third_strike_snapshot_cannot_create_false_pause_message(monkeypatch):
    delivered = []
    monkeypatch.setattr(
        s,
        "run_job",
        lambda job, defer_agent_teardown=None: (
            True,
            "ordinary output",
            "Current ordinary result",
            None,
        ),
    )
    unchanged = snapshot(native_training=False)
    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: (True, unchanged))
    monkeypatch.setattr(s, "save_job_output", lambda *a, **k: "/tmp/out")
    monkeypatch.setattr(
        s,
        "mark_job_run",
        lambda *a, **k: {"state": "scheduled", "last_status": "ok"},
    )
    monkeypatch.setattr(
        s,
        "_deliver_result",
        lambda job, content, **kwargs: delivered.append(content),
    )

    ok = s.run_one_job(
        {
            "id": "guard-changed-concurrently",
            "name": "guarded continuation",
            "deliver": "origin",
            "progress_probe": {
                "script": "acceptance.py",
                "goal": "native GPT acceptance",
                "pause_after": 3,
            },
            "progress_state": {"no_progress_streak": 2},
        }
    )

    assert ok is True
    assert delivered == ["Current ordinary result"]


def test_broken_progress_probe_fails_closed_before_agent(monkeypatch):
    agent_started = []
    paused = []
    provider_reconciliations = []
    monkeypatch.setattr(s, "_notify_provider_jobs_changed", lambda: provider_reconciliations.append(True))
    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: (False, "missing probe"))
    monkeypatch.setattr(
        s,
        "run_job",
        lambda *a, **k: agent_started.append(True),
    )
    monkeypatch.setattr(
        s,
        "pause_job_for_probe_revision",
        lambda job_id, revision, reason=None: paused.append((job_id, reason))
        or {"state": "paused"},
        raising=False,
    )

    ok = s.run_one_job(
        {
            "id": "broken-guard",
            "name": "broken guard",
            "progress_probe": {"script": "missing.py", "goal": "acceptance"},
        }
    )

    assert ok is False
    assert agent_started == []
    assert provider_reconciliations == [True]
    assert paused == [
        (
            "broken-guard",
            "Progress probe failed before run: missing probe. The job was paused rather than continuing without an objective progress guard.",
        )
    ]


def test_activity_shaped_progress_probe_pauses_before_agent(monkeypatch):
    agent_started = []
    paused = []
    fraudulent = json.dumps(
        {"schema": "hermes.progress.v1", "criteria": {"commit_count": False}}
    )
    monkeypatch.setattr(s, "_run_job_script", lambda *a, **k: (True, fraudulent))
    monkeypatch.setattr(s, "run_job", lambda *a, **k: agent_started.append(True))
    monkeypatch.setattr(
        s,
        "pause_job_for_probe_revision",
        lambda job_id, revision, reason=None: paused.append((job_id, reason))
        or {"state": "paused"},
    )

    ok = s.run_one_job(
        {
            "id": "fraudulent-guard",
            "name": "fraudulent guard",
            "progress_probe": {"script": "fake.py", "goal": "acceptance"},
        }
    )

    assert ok is False
    assert agent_started == []
    assert len(paused) == 1
    assert paused[0][0] == "fraudulent-guard"
    assert "activity proxy" in paused[0][1]


def test_run_one_job_installs_secret_scope_under_multiplex(monkeypatch, tmp_path):
    """Regression: under profile isolation (multiplex active), run_one_job must
    execute run_job inside a profile secret scope so credential reads
    (resolve_runtime_provider -> get_secret) don't fail-close with
    UnscopedSecretError, and must tear the scope down afterward.

    Behavior contract: a scope is present during run_job and absent after,
    regardless of the concrete secret values.
    """
    from agent import secret_scope as ss

    # Point cron's home resolution at a profile whose .env carries a secret.
    (tmp_path / ".env").write_text("OPENROUTER_BASE_URL=https://openrouter.ai/api/v1\n")
    monkeypatch.setattr(s, "_get_hermes_home", lambda: tmp_path)

    scope_during_run = {}

    def fake_run_job(job, *, defer_agent_teardown=None):
        # This is where resolve_runtime_provider() would read a secret. Prove a
        # scope is installed and the profile's secret resolves without raising.
        scope_during_run["scope"] = ss.current_secret_scope()
        scope_during_run["base_url"] = ss.get_secret("OPENROUTER_BASE_URL")
        return (True, "out", "final", None)

    monkeypatch.setattr(s, "run_job", fake_run_job)
    monkeypatch.setattr(s, "save_job_output", lambda jid, out: f"/tmp/{jid}.txt")
    monkeypatch.setattr(s, "_deliver_result", lambda *a, **k: None)
    monkeypatch.setattr(s, "mark_job_run", lambda *a, **k: None)

    ss.set_multiplex_active(True)
    try:
        ok = s.run_one_job({"id": "j7", "name": "t"})
    finally:
        ss.set_multiplex_active(False)

    assert ok is True
    # Scope was installed during run_job and the profile secret resolved.
    assert scope_during_run["scope"] is not None
    assert scope_during_run["base_url"] == "https://openrouter.ai/api/v1"
    # And it was torn down after run_one_job returned (no leak).
    assert ss.current_secret_scope() is None


