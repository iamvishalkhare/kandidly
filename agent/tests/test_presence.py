"""Disconnect handling in InterviewRunner: drop → pause, return → resume,
explicit end or expired grace → finish."""

import asyncio
from types import SimpleNamespace

import datamsg
import worker
from worker import InterviewRunner


class FakeBackend:
    def __init__(self):
        self.statuses, self.beats, self.turns = [], 0, []

    async def set_status(
        self, _id, status, *, end_reason=None, elapsed_active_seconds=None
    ):
        self.statuses.append((status, end_reason))

    async def heartbeat(self, *_):
        self.beats += 1

    async def create_turn(self, _id, *, seq, **_):
        self.turns.append((seq, list(self.statuses)))


class FakeCtx:
    def __init__(self):
        async def publish_data(*_a, **_k):
            pass

        self.room = SimpleNamespace(
            local_participant=SimpleNamespace(publish_data=publish_data)
        )
        self.room_deleted = self.was_shutdown = False

    async def delete_room(self):
        self.room_deleted = True

    def shutdown(self, _reason):
        self.was_shutdown = True


class FakeSession:
    def __init__(self):
        self.replies = 0

    def interrupt(self):
        pass

    def generate_reply(self, **_):
        self.replies += 1


CAND = SimpleNamespace(identity="cand-1")
OBSERVER = SimpleNamespace(identity="obs-1")


def _run(monkeypatch, scenario, **kwargs):
    monkeypatch.setattr(worker, "RESUME_SETTLE_SECONDS", 0)

    async def main():
        r = InterviewRunner(FakeCtx(), FakeBackend(), "iv", 1800, **kwargs)
        r.session = FakeSession()
        task = asyncio.create_task(r.run_presence())
        await scenario(r, task)
        task.cancel()
        return r

    return asyncio.run(main())


def test_drop_pauses_then_rejoin_resumes(monkeypatch):
    async def scenario(r, _task):
        r.on_participant_disconnected(CAND)
        await asyncio.sleep(0.05)
        assert r.paused and r.clock._live_since is None
        r.on_participant_connected(CAND)
        await asyncio.sleep(0.05)
        assert not r.paused and r.clock._live_since is not None

    r = _run(monkeypatch, scenario)
    assert r.backend.statuses == [("paused", None), ("live", None)]
    assert r.session.replies == 1
    assert not r.ctx.was_shutdown


def test_grace_expiry_ends_interview(monkeypatch):
    async def scenario(r, task):
        r.on_participant_disconnected(CAND)
        await asyncio.wait_for(task, 3)

    r = _run(monkeypatch, scenario, rejoin_grace=0.05)
    assert r.backend.statuses == [("paused", None), ("ended", "abandoned")]
    assert r.ctx.room_deleted and r.ctx.was_shutdown


def test_explicit_end_does_not_wait_for_grace(monkeypatch):
    async def scenario(r, task):
        r._candidate_turns = 1
        r.on_data(
            SimpleNamespace(
                participant=CAND,
                topic=datamsg.TOPIC,
                data=datamsg.encode("control.end", {}),
            )
        )
        await asyncio.wait_for(task, 3)

    r = _run(monkeypatch, scenario)
    assert r.backend.statuses == [("ended", "completed")]


def test_only_the_candidate_controls_the_interview(monkeypatch):
    async def scenario(r, _task):
        r.on_participant_disconnected(OBSERVER)
        end = datamsg.encode("control.end", {})
        r.on_data(SimpleNamespace(participant=OBSERVER, topic=datamsg.TOPIC, data=end))
        r.on_data(SimpleNamespace(participant=None, topic=datamsg.TOPIC, data=end))
        r.on_data(SimpleNamespace(participant=CAND, topic=datamsg.TOPIC, data=b"junk"))
        await asyncio.sleep(0.05)

    assert _run(monkeypatch, scenario).backend.statuses == []


def test_queued_turns_are_stored_before_ended(monkeypatch):
    async def scenario(r, _task):
        r._turns.put_nowait((1, "candidate", "last words", None))
        drain = asyncio.create_task(r.drain_turns())
        await r.end("completed")
        drain.cancel()

    r = _run(monkeypatch, scenario)
    assert r.backend.turns == [(1, [])]  # no status had been written yet


def test_heartbeat_continues_while_paused(monkeypatch):
    monkeypatch.setattr(worker, "HEARTBEAT_SECONDS", 0.01)

    async def scenario(r, _task):
        r.on_participant_disconnected(CAND)
        beat = asyncio.create_task(r.run_heartbeat())
        await asyncio.sleep(0.1)
        beat.cancel()

    assert _run(monkeypatch, scenario).backend.beats > 2
