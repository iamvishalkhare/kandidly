"""Jobs must be enqueued only after the rows they load are committed: a fast
worker otherwise finds nothing, no-ops, and the job is never retried."""

from __future__ import annotations

import pytest

from app.db.models import Application, FormSubmission, Interview, Turn
from app.db.session import SessionLocal
from tests.api.test_interview_lifecycle import _submitted_application
from tests.api.test_sweepers import _join_and_stick_in_lobby, _set_status

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture
def seen_by_worker(monkeypatch):
    """At enqueue time, load the job's row from a separate session — exactly
    what the worker would see. {job name: row or None}"""
    import app.api.candidate as candidate_api
    import app.api.internal as internal_api

    models = {
        "parse_resume": FormSubmission,
        "generate_plan": Interview,
        "enrich_sources": Interview,
        "annotate_turn": Turn,
        "finalize_interview": Interview,
    }
    seen: dict = {}

    async def _enqueue(job: str, row_id: str, **_):
        async with SessionLocal() as db:
            seen[job] = await db.get(models[job], row_id)

    monkeypatch.setattr(candidate_api, "enqueue", _enqueue)
    monkeypatch.setattr(internal_api, "enqueue", _enqueue)
    return seen


async def test_candidate_jobs_see_committed_rows(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    stub_object_storage,
    seen_by_worker,
):
    app_id, _ = await _submitted_application(client, admin_headers, candidate_headers)
    assert seen_by_worker["generate_plan"] is not None
    assert seen_by_worker["enrich_sources"] is not None

    r = await client.post(
        f"/api/candidate/applications/{app_id}/resume",
        files={"file": ("cv.pdf", b"%PDF-1.4", "application/pdf")},
        headers=candidate_headers,
    )
    assert r.status_code == 200, r.text
    assert seen_by_worker["parse_resume"].resume_parse_status == "pending"


async def test_agent_jobs_see_committed_rows(
    client,
    admin_headers,
    candidate_headers,
    service_headers,
    high_requisition_cap,
    livekit_creds,
    stub_object_storage,
    seen_by_worker,
):
    app_id, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    await _set_status(client, interview_id, "live", service_headers)
    r = await client.post(
        f"/internal/interviews/{interview_id}/turns",
        json={
            "seq": 1,
            "speaker": "candidate",
            "text": "Hello",
            "started_at": "2026-12-28T12:00:00+00:00",
        },
        headers=service_headers,
    )
    assert r.status_code == 200, r.text
    assert seen_by_worker["annotate_turn"] is not None

    await client.post(
        f"/internal/interviews/{interview_id}/status",
        json={"status": "ended", "end_reason": "completed"},
        headers=service_headers,
    )
    assert seen_by_worker["finalize_interview"].status == "ended"
    async with SessionLocal() as db:
        assert (await db.get(Application, app_id)).state == "completed"
