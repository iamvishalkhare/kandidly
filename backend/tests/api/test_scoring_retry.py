"""A provider outage must be retried, never recorded as a score of 0."""

from __future__ import annotations

import pytest
from arq import Retry
from sqlalchemy import select

from app.db.models import CriterionScore, Evaluation, ScoringJob
from app.db.session import SessionLocal
from app.jobs import interviews as jobs
from app.llm.schemas import CriterionScoreOut
from tests.api.test_sweepers import _join_and_stick_in_lobby

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture
def model(monkeypatch):
    """Stand-in for the scoring model; `model["up"]` toggles the outage."""
    import pydantic_ai

    state = {"up": False, "calls": 0}

    class _Agent:
        def __init__(self, *_, **__):
            pass

        async def run(self, *_, **__):
            state["calls"] += 1
            if not state["up"]:
                raise RuntimeError("402 insufficient credits")
            out = CriterionScoreOut(score=4, confidence=0.9, evidence=[], rationale="ok")
            return type("Result", (), {"output": out})()

    async def _no_report(*_, **__):
        return None

    monkeypatch.setattr(pydantic_ai, "Agent", _Agent)
    monkeypatch.setattr(jobs, "ensure_provider_env", lambda _model: None)
    monkeypatch.setattr(jobs, "build_report", _no_report)
    return state


async def _rows(interview_id):
    async with SessionLocal() as db:
        job = (
            await db.execute(select(ScoringJob).where(ScoringJob.interview_id == interview_id))
        ).scalar_one()
        evals = (
            (await db.execute(select(Evaluation).where(Evaluation.interview_id == interview_id)))
            .scalars()
            .all()
        )
        scores = (
            (
                await db.execute(
                    select(CriterionScore).where(CriterionScore.scoring_job_id == job.id)
                )
            )
            .scalars()
            .all()
        )
        return job, evals, scores


async def test_outage_retries_then_scores(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    livekit_creds,
    stub_object_storage,
    model,
):
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)

    with pytest.raises(Retry):
        await jobs.run_scoring({"job_try": 1}, str(interview_id))
    job, evals, scores = await _rows(interview_id)
    assert job.status == "failed" and "no score" in job.error
    assert not evals and not scores

    model["up"] = True
    await jobs.run_scoring({"job_try": 2}, str(interview_id))
    job, evals, scores = await _rows(interview_id)
    assert job.status == "aggregating" and job.error is None
    assert scores and evals


async def test_last_try_stays_failed_without_a_zero_score(
    client,
    admin_headers,
    candidate_headers,
    high_requisition_cap,
    livekit_creds,
    stub_object_storage,
    model,
):
    _, interview_id = await _join_and_stick_in_lobby(client, admin_headers, candidate_headers)
    await jobs.run_scoring({"job_try": 5}, str(interview_id))
    job, evals, _ = await _rows(interview_id)
    assert job.status == "failed"
    assert not evals
