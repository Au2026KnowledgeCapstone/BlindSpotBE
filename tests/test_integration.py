"""Real PostgreSQL service/API tests. Use a disposable BLINDSPOT_TEST_DATABASE_URL."""
import hashlib
import json
import os
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
from decimal import Decimal

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func, event as sa_event
from sqlalchemy.orm import sessionmaker

import main
from app.core.config import get_settings
from app.core.db import get_db
from app.core.deps import ProjectContext, project_access, project_manage, Pagination
from app.core.errors import ServiceError
from app.models import Project, Environment, Requirement, Result, AIUsage, Notification, AnalysisRun
from app.models.integration import Dispatch, Callback
from app.schemas.requirements import RequirementCreate, RequirementUpdate, ApprovalRequest
from app.schemas.runs import RunCreate
from app.schemas.internal import AIUsageReport
from app.services import resources, analysis, callbacks, dashboard
from app.services.dispatch import dispatch_once


@pytest.fixture
def setup(monkeypatch):
    url = os.environ.get("BLINDSPOT_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set BLINDSPOT_TEST_DATABASE_URL to a migrated disposable PostgreSQL database")
    engine = create_engine(url)
    connection = engine.connect()
    transaction = connection.begin()
    sessions = sessionmaker(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    db = sessions()
    monkeypatch.setenv("AI_SERVICE_URL", "http://executor.test")
    monkeypatch.setenv("AI_SERVICE_TOKEN", "intake-secret")
    monkeypatch.setenv("AI_CALLBACK_BASE_URL", "http://backend.test/internal/v1")
    monkeypatch.setenv("DISPATCH_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("AI_ENGINE", "stub")
    get_settings.cache_clear()
    user_id, project_id, environment_id = uuid4(), uuid4(), uuid4()
    context = ProjectContext(str(project_id), SimpleNamespace(user_id=str(user_id)), "owner")
    db.add(Project(id=project_id, owner_id=user_id, name="Example", description="", created_at=analysis.now()))
    db.flush()
    db.add(Environment(id=environment_id, project_id=project_id, name="Staging", kind="staging", base_url="https://example.com",
        revision=1, created_at=analysis.now()))
    db.commit()
    requirement = resources.create_requirement(db, context, RequirementCreate(title="Login", acceptance_criteria=[{"text": "Shows login"}]))
    resources.approve_requirement(db, context, requirement["id"], ApprovalRequest())
    main.app.dependency_overrides[get_db] = lambda: db
    main.app.dependency_overrides[project_access] = lambda: context
    main.app.dependency_overrides[project_manage] = lambda: context
    yield SimpleNamespace(db=db, sessions=sessions, context=context, eid=str(environment_id), rid=requirement["id"], client=TestClient(main.app))
    main.app.dependency_overrides.clear()
    db.close()
    transaction.rollback()
    connection.close()
    engine.dispose()
    get_settings.cache_clear()


def queue(s):
    path = f"/projects/{s.context.project_id}/environments/{s.eid}/runs"
    response = s.client.post(path, json={"requirement_ids": [s.rid]})
    assert response.status_code == 202, response.text
    run = response.json()
    dispatch = s.db.scalar(select(Dispatch).where(Dispatch.run_id == resources.uid(run["id"])))
    envelope = json.loads(analysis.cipher().decrypt(dispatch.encrypted_envelope.encode()))
    return run, dispatch, envelope, path


def send(s, run, envelope, suffix, body, token=None):
    return s.client.post(f'/internal/v1/runs/{run["id"]}/{suffix}', json=body,
        headers={"Authorization": "Bearer " + (token or envelope["callback_token"])})


def event(envelope, sequence, kind, payload):
    return {"event_id": str(uuid4()), "job_id": envelope["job_id"], "attempt": 1, "sequence": sequence,
            "type": kind, "occurred_at": analysis.now().isoformat(), "schema_version": 1, "payload": payload}


def usage(envelope, revision=1, status="reserved", **values):
    return {"event_id": str(uuid4()), "usage_id": "usage-1", "job_id": envelope["job_id"], "attempt": 1,
            "revision": revision, "cost_session_id": "session-1", "provider": "fake", "model": "fake",
            "operation": "test", "tokens": {"reserved_input": 10, "input": None, "output": None},
            "amount": None, "currency": "USD", "status": status,
            "timestamps": {"reserved_at": analysis.now().isoformat(), "finalized_at": analysis.now().isoformat()}, **values}


def test_snapshot_approval_and_project_scoping(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    assert run["run_number"] == 1
    assert envelope["requirements"][0]["criteria"][0]["text"] == "Shows login"
    assert envelope["callback_token"] not in dispatch.encrypted_envelope
    assert "callback_token" not in json.dumps(run)
    resources.update_requirement(s.db, s.context, s.rid, RequirementUpdate(title="Updated"))
    assert envelope["requirements"][0]["title"] == "Login"
    assert s.client.post(path, json={"requirement_ids": [s.rid]}).status_code == 409
    assert s.client.get(f'{path}/{run["id"]}').status_code == 200
    assert s.client.get(path.replace(s.eid, str(uuid4()))).status_code == 404
    assert s.client.post(path, json={"requirement_ids": [s.rid, s.rid]}).status_code == 422
    with pytest.raises(ServiceError) as error:
        resources.delete_requirement(s.db, s.context, s.rid)
    assert error.value.status_code == 409


def test_callback_auth_order_results_and_idempotency(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    running = event(envelope, 1, "job.running", {"status": "running"})
    assert send(s, run, envelope, "execution-events", running, token="wrong").status_code == 401
    assert send(s, run, envelope, "execution-events", running).status_code == 202
    assert send(s, run, envelope, "execution-events", running).status_code == 202
    changed = {**running, "payload": {"status": "running", "changed": True}}
    assert send(s, run, envelope, "execution-events", changed).status_code == 409
    outcome = {"verdict": "inconclusive", "classification": "execution_error", "observed_behavior": "Stub",
               "criterion_verdicts": [{"criterion_id": envelope["requirements"][0]["criteria"][0]["id"], "verdict": "inconclusive",
                   "rationale": "Stub", "source": "engine", "cited_evidence_ids": []}], "actions": []}
    completed = event(envelope, 3, "requirement.completed", {"run_id": run["id"], "requirement_id": s.rid, "outcome": outcome})
    assert send(s, run, envelope, "execution-events", completed).status_code == 202
    finished = event(envelope, 5, "job.finished", {"status": "finished"})
    assert send(s, run, envelope, "execution-events", finished).status_code == 202
    assert send(s, run, envelope, "execution-events", finished).status_code == 202
    assert s.client.get(f'{path}/{run["id"]}/results').json()["items"][0]["criterion_assessments"][0]["criterion_text"] == "Shows login"
    assert s.db.scalar(select(func.count()).select_from(Result)) == 1
    assert s.db.scalar(select(func.count()).select_from(Notification)) == 1
    assert s.client.get(f'{path}/{run["id"]}').json()["status"] == "completed"
    late = event(envelope, 6, "job.running", {"status": "running"})
    assert send(s, run, envelope, "execution-events", late).status_code == 409


def test_usage_revisions_digest_unknown_and_duplicates(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    reserved = usage(envelope)
    assert send(s, run, envelope, "ai-usage", reserved).status_code == 202
    assert send(s, run, envelope, "ai-usage", reserved).status_code == 202
    final = usage(envelope, 2, "succeeded", amount="0.000000000123", tokens={"reserved_input": 10, "input": 3, "output": 2})
    assert send(s, run, envelope, "ai-usage", final).status_code == 202
    assert send(s, run, envelope, "ai-usage", final).status_code == 202
    assert send(s, run, envelope, "ai-usage", {**reserved, "event_id": str(uuid4())}).status_code == 202
    rows = s.db.scalars(select(AIUsage)).all()
    assert len(rows) == 1 and rows[0].amount == Decimal("0.000000000123")
    closure = {"event_id": str(uuid4()), "cost_session_id": "session-1", "revision": 1,
        "final_usage_count": 1, "final_usage_digest": "0" * 64, "closed_at": analysis.now().isoformat()}
    assert send(s, run, envelope, "ai-cost-finalizations", closure).status_code == 503
    closure["final_usage_digest"] = callbacks.usage_digest(rows)
    assert send(s, run, envelope, "ai-cost-finalizations", closure).status_code == 202
    assert send(s, run, envelope, "ai-cost-finalizations", closure).status_code == 202
    cost = s.client.get(f'{path}/{run["id"]}/ai-usage').json()
    assert cost["cost_status"] == "final" and cost["input_tokens"] == 3
    assert cost["estimated_cost_usd"] == 0.000000000123
    assert send(s, run, envelope, "ai-usage", {**final, "usage_id": "new", "event_id": str(uuid4())}).status_code == 409


def test_unknown_is_not_zero_and_empty_closure_is_final_zero(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    unknown = usage(envelope, 2, "unknown")
    assert send(s, run, envelope, "ai-usage", unknown).status_code == 202
    rows = s.db.scalars(select(AIUsage)).all()
    closure = {"event_id": str(uuid4()), "cost_session_id": "session-1", "revision": 1,
        "final_usage_count": 1, "final_usage_digest": callbacks.usage_digest(rows), "closed_at": analysis.now().isoformat()}
    assert send(s, run, envelope, "ai-cost-finalizations", closure).status_code == 202
    cost = s.client.get(f'{path}/{run["id"]}/ai-usage').json()
    assert cost["cost_status"] == "unknown" and cost["estimated_cost_usd"] is None
    second, _, env2, _ = queue(s)
    closure.update(event_id=str(uuid4()), cost_session_id="session-empty", final_usage_count=0, final_usage_digest=callbacks.usage_digest([]))
    assert send(s, second, env2, "ai-cost-finalizations", closure).status_code == 202
    assert s.client.get(f'{path}/{second["id"]}/ai-usage').json()["estimated_cost_usd"] == 0


def test_dispatch_retries_same_envelope_and_cancellation_boundary(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    calls = []
    def handler(request):
        assert request.headers["authorization"] == "Bearer intake-secret"
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(202, json={"job_id": body["job_id"], "run_id": body["run_id"], "duplicate": True})
    assert dispatch_once(s.sessions, httpx.MockTransport(handler))
    s.db.expire_all()
    dispatch = s.db.get(Dispatch, dispatch.id)
    assert dispatch.status == "pending" and dispatch.attempts == 1
    assert s.client.post(f'{path}/{run["id"]}/cancel').status_code == 409
    dispatch.next_attempt_at = analysis.now() - timedelta(seconds=1)
    s.db.commit()
    assert dispatch_once(s.sessions, httpx.MockTransport(handler))
    s.db.expire_all()
    assert s.db.get(Dispatch, dispatch.id).status == "accepted"
    assert calls[0] == calls[1] == envelope
    second, _, _, _ = queue(s)
    assert s.client.post(f'{path}/{second["id"]}/cancel').json()["status"] == "cancelled"


def test_accepted_job_cancellation_waits_for_terminal_callback(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    dispatch.status = "accepted"
    dispatch.attempts = 1
    s.db.commit()
    requests = []

    def ai(request):
        requests.append(request)
        return httpx.Response(200, json={"job_id": envelope["job_id"], "status": "cancelled"})

    s.client.app.state.ai_transport = httpx.MockTransport(ai)
    try:
        response = s.client.post(f'{path}/{run["id"]}/cancel')
        assert response.status_code == 202 and response.json() == {"status": "cancellation_requested"}
        assert requests[0].url.path == f'/v1/jobs/{envelope["job_id"]}/cancel'
        assert requests[0].headers['authorization'] == 'Bearer intake-secret'
        current = s.client.get(f'{path}/{run["id"]}').json()
        assert current['cancel_requested'] is True and current['status'] == 'queued'
        assert s.client.post(f'{path}/{run["id"]}/cancel').json()['status'] == 'cancellation_requested'
        assert len(requests) == 1
        cancelled = event(envelope, 1, 'job.cancelled', {'status': 'cancelled'})
        assert send(s, run, envelope, 'execution-events', cancelled).status_code == 202
        final = s.client.get(f'{path}/{run["id"]}').json()
        assert final['status'] == 'cancelled' and final['cancel_requested'] is False
    finally:
        del s.client.app.state.ai_transport


def test_malformed_cancellation_ack_does_not_mark_run_cancelled(setup):
    s = setup
    run, dispatch, _, path = queue(s)
    dispatch.status = "accepted"
    dispatch.attempts = 1
    s.db.commit()
    s.client.app.state.ai_transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    try:
        response = s.client.post(f'{path}/{run["id"]}/cancel')
        assert response.status_code == 502
        current = s.client.get(f'{path}/{run["id"]}').json()
        assert current['status'] == 'queued' and current['cancel_requested'] is False
    finally:
        del s.client.app.state.ai_transport


def test_criteria_reconciliation_resets_approval_and_rejects_foreign_ids(setup):
    s = setup
    row = resources.scoped(s.db, Requirement, s.context.project_id, s.rid)
    existing = resources.criteria(s.db, row)[0]
    resources.update_requirement(s.db, s.context, s.rid, RequirementUpdate(acceptance_criteria=[{"id": str(existing.id), "text": "Changed"}, {"text": "New"}]))
    assert row.approval_status == "draft"
    assert len(resources.criteria(s.db, row)) == 2
    with pytest.raises(ServiceError):
        resources.update_requirement(s.db, s.context, s.rid, RequirementUpdate(acceptance_criteria=[{"id": str(uuid4()), "text": "Foreign"}]))


def test_requirement_page_loads_related_rows_in_batches(setup):
    s = setup
    second = resources.create_requirement(s.db, s.context, RequirementCreate(
        title="Search", acceptance_criteria=[{"text": "Search is visible"}]))
    statements = []
    def count_query(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    sa_event.listen(s.db.bind, "before_cursor_execute", count_query)
    try:
        page = resources.list_requirements(s.db, s.context, Pagination(None, 50))
    finally:
        sa_event.remove(s.db.bind, "before_cursor_execute", count_query)
    assert {item["id"] for item in page["items"]} == {s.rid, second["id"]}
    assert next(item for item in page["items"] if item["id"] == second["id"])["acceptance_criteria"][0]["text"] == "Search is visible"
    assert len(statements) == 3  # requirements, criteria, and latest results


def test_product_submission_idempotency_and_newest_first_pagination(setup):
    s = setup
    path = f"/projects/{s.context.project_id}/environments/{s.eid}/runs"
    data = {"requirement_ids": [s.rid]}
    first = s.client.post(path, json=data, headers={"Idempotency-Key": "click-1"})
    repeated = s.client.post(path, json=data, headers={"Idempotency-Key": "click-1"})
    assert first.status_code == repeated.status_code == 202
    assert first.json()["id"] == repeated.json()["id"]
    changed = s.client.post(path, json={"requirement_ids": [str(uuid4())]}, headers={"Idempotency-Key": "click-1"})
    assert changed.status_code == 409
    second = s.client.post(path, json=data, headers={"Idempotency-Key": "click-2"}).json()
    assert second["run_number"] == 2
    newest = s.client.get(path, params={"limit": 1}).json()
    assert newest["items"][0]["id"] == second["id"]
    older = s.client.get(path, params={"limit": 1, "cursor": newest["next_cursor"]}).json()
    assert older["items"][0]["id"] == first.json()["id"]


def test_dispatch_permanent_failure_is_visible_and_not_retried(setup):
    s = setup
    run, dispatch, envelope, path = queue(s)
    assert dispatch_once(s.sessions, httpx.MockTransport(lambda request: httpx.Response(401)))
    s.db.expire_all()
    assert s.db.get(Dispatch, dispatch.id).status == "failed"
    assert s.client.get(f'{path}/{run["id"]}').json()["status"] == "failed"
    assert not dispatch_once(s.sessions, httpx.MockTransport(lambda request: pytest.fail("Should not retry permanent failures")))


def test_empty_or_partial_outcomes_cannot_finish_a_run(setup):
    s = setup
    run, _, envelope, _ = queue(s)
    finished = event(envelope, 1, "job.finished", {"status": "finished"})
    assert send(s, run, envelope, "execution-events", finished).status_code == 409
    assert s.db.get(AnalysisRun, resources.uid(run["id"])).status == "queued"


def test_sse_replays_durable_usage_after_execution_cursor(setup, monkeypatch):
    from app.services import events
    s = setup
    run, _, envelope, path = queue(s)
    assert send(s, run, envelope, "execution-events", event(envelope, 1, "job.running", {"status": "running"})).status_code == 202
    assert send(s, run, envelope, "ai-usage", usage(envelope)).status_code == 202
    clock = iter([0, 1, 31])
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    monkeypatch.setattr(events, "SessionLocal", s.sessions)
    response = s.client.get(f'{path}/{run["id"]}/events', headers={"Last-Event-ID": "1"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "id: 2\nevent: usage" in response.text
    assert "id: 1\n" not in response.text
    assert s.client.get(f'{path}/{run["id"]}/events', headers={"Last-Event-ID": "bad"}).status_code == 422


def test_callbacks_cannot_cross_job_or_run_boundary(setup):
    s = setup
    run, _, envelope, _ = queue(s)
    second, _, env2, _ = queue(s)
    body = usage(envelope)
    assert send(s, second, envelope, "ai-usage", body).status_code == 401
    assert send(s, second, env2, "ai-usage", body).status_code == 409
    assert send(s, run, envelope, "ai-usage", body).status_code == 202
    body.update(job_id=env2["job_id"], event_id=str(uuid4()))
    assert send(s, second, env2, "ai-usage", body).status_code == 409


def test_active_dispatch_lease_is_not_claimed_twice(setup):
    s = setup
    _, dispatch, _, _ = queue(s)
    dispatch.lease_until = analysis.now() + timedelta(seconds=60)
    dispatch.lease_token = "another-worker"
    s.db.commit()
    assert not dispatch_once(s.sessions, httpx.MockTransport(lambda _: pytest.fail("Lease must block delivery")))


@pytest.mark.parametrize("url", ["https://user:secret@example.com", "https://example.com:bad", "https://example.com/ bad", "https:///path"])
def test_target_credentials_are_not_accepted_in_urls(url):
    from pydantic import ValidationError
    from app.schemas.environments import EnvironmentCreate, EnvironmentUpdate
    with pytest.raises(ValidationError):
        EnvironmentCreate(name="Unsafe", base_url=url)
    with pytest.raises(ValidationError):
        EnvironmentUpdate(base_url=url)


def test_environment_revision_invalidates_verification_without_exposing_secrets(setup, monkeypatch):
    from app.schemas.environments import EnvironmentUpdate
    s = setup
    monkeypatch.setenv("ENVIRONMENT_CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    environment = resources.scoped(s.db, Environment, s.context.project_id, s.eid)
    environment.verified_at = analysis.now()
    s.db.commit()
    result = resources.update_environment(s.db, s.context, s.eid, EnvironmentUpdate(base_url="https://new.example.com", credentials={"password": "private-password"}))
    assert result["revision"] == 2 and result["verified_at"] is None and result["has_credentials"]
    assert "private-password" not in json.dumps(result, default=str)
    assert "private-password" not in environment.encrypted_credentials


def test_higher_execution_attempt_requires_a_new_product_run(setup):
    s = setup
    run, _, envelope, _ = queue(s)
    body = event(envelope, 1, "job.running", {"status": "running"})
    body["attempt"] = 2
    assert send(s, run, envelope, "execution-events", body).status_code == 409
    metering = usage(envelope)
    metering["attempt"] = 2
    assert send(s, run, envelope, "ai-usage", metering).status_code == 409


def _requirement(s, title, *, approved=True):
    requirement = resources.create_requirement(s.db, s.context, RequirementCreate(title=title, acceptance_criteria=[{"text": "Works"}]))
    if approved:
        resources.approve_requirement(s.db, s.context, requirement["id"], ApprovalRequest())
    return requirement["id"]


def _completed_run(s, number, verdicts, *, minutes, status="completed"):
    """A finished run carrying one result per (requirement, verdict) pair.
    Inserted directly: the dashboard aggregates stored rows, and building these
    through the executor would obscure which verdict belongs to which run."""
    finished = analysis.now() + timedelta(minutes=minutes)
    run = AnalysisRun(id=uuid4(), project_id=resources.uid(s.context.project_id), environment_id=resources.uid(s.eid),
        run_number=number, engine="stub", status=status, requirement_snapshots=[], requested_by=resources.uid(s.context.user.user_id),
        queued_at=finished, started_at=finished, completed_at=finished if status == "completed" else None)
    s.db.add(run)
    s.db.flush()
    for requirement_id, verdict in verdicts:
        s.db.add(Result(id=uuid4(), project_id=run.project_id, analysis_run_id=run.id, requirement_id=resources.uid(requirement_id),
            verdict=verdict, classification="criteria_satisfied" if verdict == "pass" else "criteria_violated",
            observed_behavior="observed"))
    s.db.commit()
    return run


def test_dashboard_counts_latest_result_per_requirement_and_worst_result_per_run(setup):
    s = setup
    # s.rid is already approved by the fixture. Two more approved, one draft.
    second, third = _requirement(s, "Checkout"), _requirement(s, "Search")
    _requirement(s, "Unapproved", approved=False)
    # An earlier run failed s.rid; a later one passed it. Only the later counts.
    _completed_run(s, 1, [(s.rid, "fail"), (second, "fail")], minutes=1)
    _completed_run(s, 2, [(s.rid, "pass")], minutes=2)
    _completed_run(s, 3, [(third, "inconclusive")], minutes=3)

    body = s.client.get(f"/projects/{s.context.project_id}/dashboard")
    assert body.status_code == 200, body.text
    counts = body.json()

    # Four requirements, three approved; `third` is inconclusive, `second` failed.
    assert counts["requirements"] == {
        "total_requirements": 4, "approved_requirements": 3,
        "requirements_tested": 3, "requirements_passed": 1, "requirements_failed": 1,
        "requirements_inconclusive": 1, "requirements_untested": 1,
    }
    page = resources.list_requirements(s.db, s.context, Pagination(None, 50))
    by_id = {item["id"]: item for item in page["items"]}
    assert by_id[s.rid]["latest_result"]["verdict"] == "pass"
    assert by_id[second]["latest_result"]["verdict"] == "fail"
    assert by_id[third]["latest_result"]["verdict"] == "inconclusive"
    # Run 1 holds a fail so it fails outright; run 3 is inconclusive.
    assert counts["runs"] == {"total_runs": 3, "runs_passed": 1, "runs_failed": 1, "runs_inconclusive": 1}


def test_dashboard_ignores_unfinished_runs_and_scopes_to_the_project(setup):
    s = setup
    other = uuid4()
    s.db.add(Project(id=other, owner_id=resources.uid(s.context.user.user_id), name="Other", description="", created_at=analysis.now()))
    s.db.commit()
    # A queued run has no outcome to report, and must not count as inconclusive.
    _completed_run(s, 1, [(s.rid, "pass")], minutes=1, status="queued")
    body = s.client.get(f"/projects/{s.context.project_id}/dashboard").json()
    assert body["runs"] == {"total_runs": 0, "runs_passed": 0, "runs_failed": 0, "runs_inconclusive": 0}
    # A queued run's results still have no completed_at, so coverage stays empty.
    assert body["requirements"]["requirements_tested"] == 0
    assert body["requirements"]["requirements_untested"] == 1

    # The same figures for a project with nothing in it are zeroes, not an error.
    empty = ProjectContext(str(other), SimpleNamespace(user_id=s.context.user.user_id), "owner")
    assert dashboard.project_dashboard(s.db, empty) == {
        "requirements": {"total_requirements": 0, "approved_requirements": 0, "requirements_tested": 0,
                         "requirements_passed": 0, "requirements_failed": 0, "requirements_inconclusive": 0,
                         "requirements_untested": 0},
        "runs": {"total_runs": 0, "runs_passed": 0, "runs_failed": 0, "runs_inconclusive": 0},
    }
