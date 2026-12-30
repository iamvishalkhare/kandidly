"""Agent heartbeats: when did an interview's voice agent last report in?

Redis-backed so the 15s beat never contends with interview row locks. Losing a
key is safe: sweep_abandoned falls back to the last turn, and a healthy agent
rewrites it within one beat."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from app.core import cache

# Must outlive any rejoin grace, so a dead agent's paused interview is timed
# from its last beat.
_TTL_S = 24 * 3600


def _key(interview_id: UUID) -> str:
    return f"interview:heartbeat:{interview_id}"


async def beat(interview_id: UUID) -> None:
    await cache.set_json(_key(interview_id), {"at": datetime.now(UTC).isoformat()}, ttl=_TTL_S)


async def last_beat(interview_id: UUID) -> datetime | None:
    data = await cache.get_json(_key(interview_id))
    return datetime.fromisoformat(data["at"]) if data else None
