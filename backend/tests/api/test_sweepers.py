"""sweep_abandoned coverage for the 2026-07-19 incident: a candidate joins
(interview -> lobby, application -> in_interview) but the LiveKit agent never
dispatches into the room, so the interview never reaches "live". Before this
fix that left it stuck in "lobby" forever — sweep_abandoned only watched
live/paused/wrap_up, and the console ledger only shows `ended_at IS NOT
NULL` rows, so the interview was invisible with no automatic cleanup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.db.models import Application, Interview
from app.db.session import SessionLocal
from app.jobs.sweepers import sweep_abandoned
from tests.api.test_interview_lifecycle import (
    _insert_ready_plan,
    _submitted_application,
    _upload_selfie,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _join_and_stick_in_lobby(client, admin_headers, candidate_headers) -> tuple[str, str]:
    """Drive a real application up through a successful /join, leaving the
    interview in "lobby" — exactly where a dispatch-less agent leaves it."""
    app_id, interview_id = await _submitted_application(client, admin_headers, candidate_headers)
    await client.post(
        f"/api/candidate/applications/{app_id}/consent",
        json={"consent_version": "v1-2026-07", "recording_ack": True, "monitoring_ack": True},
        headers=candidate_headers,
    )
    await _insert_ready_plan(interview_id)
    await _upload_selfie(client, app_id, candidate_headers)
    r = await client.post(f"/api/candidate/applications/{app_id}/join", headers=candidate_headers)
    assert r.status_code == 200, r.text
    return app_id, interview_id


async def _backdate(interview_id: str, seconds: int) -> None:
    """Age every timestamp the sweeper can fall back on."""
    then = datetime.now(UTC) - timedelta(seconds=seconds)
    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
        interview.created_at = then
        if interview.started_at is not None:
            interview.started_at = then
        app = await db.get(Application, interview.application_id)
        if "in_interview" in app.state_timestamps:
            app.state_timestamps = {**app.state_timestamps, "in_interview": then.isoformat()}
        await db.commit()


async def _status(interview_id: str) -> str:
    async with SessionLocal() as db:
        return (await db.get(Interview, interview_id)).status


async def _set_status(client, interview_id: str, status: str, headers) -> None:
    r = await client.post(
        f"/internal/interviews/{interview_id}/status", json={"status": status}, headers=headers
    )
    assert r.status_code == 200, r.text


async def test_stuck_lobby_interview_gets_swept_abandoned(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
):
    app_id, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    await _backdate(interview_id, 200)  # past _STALE_PRELIVE_SECONDS (120)

    await sweep_abandoned({})

    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
        app = await db.get(Application, app_id)
    assert interview.status == "ended"
    assert interview.ended_at is not None
    assert interview.end_reason == "abandoned"
    assert app.state == "abandoned"
    assert ("finalize_interview", (interview_id,)) in jobs


async def test_fresh_lobby_interview_not_swept(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
):
    """A candidate who just joined and is still (legitimately) waiting on the
    agent to dispatch must not be abandoned out from under them."""
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)

    await sweep_abandoned({})

    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
    assert interview.status == "lobby"
    assert interview.ended_at is None
    # Scoped to this interview: the sweep may legitimately finalize stale
    # lobby interviews left behind by earlier tests in the shared DB.
    assert ("finalize_interview", (interview_id,)) not in jobs


async def test_requisition_creator_sees_swept_interview_in_console(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
):
    """The point of the fix: it now shows up on /console/interviews instead of
    vanishing (org-scoped ledger query, backend/app/api/console.py:939)."""
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    await _backdate(interview_id, 200)
    await sweep_abandoned({})

    r = await client.get("/api/admin/console/interviews", headers=admin_headers)
    assert r.status_code == 200
    assert interview_id in {row["id"] for row in r.json()}


async def test_slow_lobby_candidate_not_swept(
    client, admin_headers, candidate_headers, high_requisition_cap, jobs
):
    """The interview row exists from form submit; taking an hour over consent
    and device checks must not end it."""
    _, interview_id = await _submitted_application(client, admin_headers, candidate_headers)
    await _backdate(interview_id, 3600)

    await sweep_abandoned({})

    assert await _status(interview_id) == "created"
    assert ("finalize_interview", (interview_id,)) not in jobs


async def test_joining_late_restarts_the_lobby_clock(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
):
    """An old interview row that was joined just now is still fresh."""
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
        interview.created_at = datetime.now(UTC) - timedelta(hours=1)
        await db.commit()

    await sweep_abandoned({})

    assert await _status(interview_id) == "lobby"


@pytest.mark.parametrize("status", ["live", "paused"])
async def test_heartbeat_keeps_silent_interview_alive(
    client,
    admin_headers,
    candidate_headers,
    service_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
    status,
):
    """No turn for a long time is a long answer (or a pause the agent is
    timing) as long as the agent keeps beating; without beats it's dead."""
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    await _set_status(client, interview_id, "live", service_headers)
    if status == "paused":
        await _set_status(client, interview_id, "paused", service_headers)
    await _backdate(interview_id, 3600)
    r = await client.post(
        f"/internal/interviews/{interview_id}/heartbeat",
        json={"elapsed_active_seconds": 300},
        headers=service_headers,
    )
    assert r.status_code == 200

    await sweep_abandoned({})
    assert await _status(interview_id) == status

    from app.core import cache
    from app.domain import liveness

    await cache.delete(liveness._key(interview_id))
    await sweep_abandoned({})
    assert await _status(interview_id) == "ended"


async def test_join_refused_once_interview_ended(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    jobs,
    livekit_creds,
    stub_object_storage,
):
    app_id, interview_id = await _submitted_application(client, admin_headers, candidate_headers)
    await client.post(
        f"/api/candidate/applications/{app_id}/consent",
        json={"consent_version": "v1-2026-07", "recording_ack": True, "monitoring_ack": True},
        headers=candidate_headers,
    )
    await _insert_ready_plan(interview_id)
    await _upload_selfie(client, app_id, candidate_headers)
    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
        interview.status = "ended"
        interview.ended_at = datetime.now(UTC)
        await db.commit()

    r = await client.post(f"/api/candidate/applications/{app_id}/join", headers=candidate_headers)
    assert r.status_code == 409
    assert r.json()["code"] == "conflict"
