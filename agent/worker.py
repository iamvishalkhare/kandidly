"""Kandidly LiveKit Agents worker (SPEC §9) — the realtime interview brain.

Built on livekit-agents 1.6.x; the STT/LLM/TTS services are chosen in
providers.py. The worker auto-dispatches to `kndl-*` rooms a candidate creates, bootstraps the
interview from the backend, conducts a spoken screening, and writes the
transcript + lifecycle back through the /internal API so the DB is the system
of record. It also mirrors captions/timer/state to the candidate's browser over
the `kandidly` data channel (see datamsg.py / web interviewChannel.ts).

If the agent connects but never speaks, check the KANDIDLY_INFERENCE_* models
and their API keys (see providers.py).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import UTC, datetime

import structlog

import datamsg
import providers
from backend_client import BackendClient
from config import config
from timekeeper import Timekeeper

log = structlog.get_logger(__name__)

ROOM_PREFIX = "kndl-"
CANDIDATE_PREFIX = "cand-"  # identity minted by the backend (domain/interviews.py)
# Well under the backend sweeper's 90s silence limit, so a few may be lost.
HEARTBEAT_SECONDS = 15
TOPIC = datamsg.TOPIC
# LiveKit's per-turn delays, logged so a slow provider shows up in production.
TURN_TIMINGS = (
    "transcription_delay",
    "end_of_turn_delay",
    "llm_node_ttft",
    "tts_node_ttfb",
    "e2e_latency",
)
BRACKETED = re.compile(r"\[[^\]]*\]\s*")
RESUME_SETTLE_SECONDS = 2.0  # let the rejoined browser subscribe to our audio
RESUME_INSTRUCTIONS = (
    "The candidate lost their connection and has just rejoined. Welcome them back in "
    "one short sentence, then repeat your last question so they can answer it in full. "
    "If you had not asked anything yet, greet them and ask the first question."
)


def _interview_id_from_room(room_name: str) -> str:
    return (
        room_name[len(ROOM_PREFIX) :]
        if room_name.startswith(ROOM_PREFIX)
        else room_name
    )


def _export_livekit_env() -> None:
    """livekit-agents + inference read LIVEKIT_URL/API_KEY/API_SECRET; we carry
    them as KANDIDLY_LIVEKIT_* so mirror them into the SDK's expected names."""
    if config.livekit_url:
        os.environ.setdefault("LIVEKIT_URL", config.livekit_url)
    if config.livekit_api_key:
        os.environ.setdefault("LIVEKIT_API_KEY", config.livekit_api_key)
    if config.livekit_api_secret:
        os.environ.setdefault("LIVEKIT_API_SECRET", config.livekit_api_secret)


def _background_section(ctx: dict) -> str:
    """Format the cached interview context (resume + scraped sources + requisition
    + key answers) into a compact briefing the interviewer uses for sharp,
    candidate-specific follow-ups. Returns "" when there's nothing useful."""
    if not ctx:
        return ""
    lines: list[str] = []

    req = ctx.get("requisition") or {}
    if req.get("title"):
        role = req["title"] + (f" · {req['domain']}" if req.get("domain") else "")
        lines.append(f"Role: {role}.")
    if req.get("role_objective"):
        lines.append(f"Role objective: {req['role_objective']}")

    name = ctx.get("candidate_display_name")
    if name:
        lines.append(f"Candidate: {name}.")

    for s in ctx.get("sources") or []:
        if s.get("status") != "done":
            continue
        gh, dig = s.get("github") or {}, s.get("digest") or {}
        if gh:
            repos = ", ".join(
                r["name"] for r in (gh.get("top_repos") or [])[:4] if r.get("name")
            )
            bio = f" Bio: {gh['bio']}." if gh.get("bio") else ""
            lines.append(
                f"GitHub (@{gh.get('login')}):{bio}"
                + (f" Repos: {repos}." if repos else "")
            )
        elif dig:
            tech = ", ".join(dig.get("technologies") or [])
            lines.append(
                f"{s.get('kind', 'source').capitalize()} ({s.get('url')}): {dig.get('summary', '')}"
                + (f" Tech: {tech}." if tech else "")
            )
        elif s.get("text"):
            lines.append(
                f"{s.get('kind', 'source').capitalize()} ({s.get('url')}): {s['text'][:300]}"
            )

    key_answers = [
        f"{k}: {(v or {}).get('value')}"
        for k, v in (ctx.get("form") or {}).items()
        if (v or {}).get("role") in ("seed_topic", "context") and (v or {}).get("value")
    ]
    if key_answers:
        lines.append("Application highlights: " + " | ".join(key_answers[:4]) + ".")

    resume_md = (ctx.get("resume") or "").strip()
    if not lines and not resume_md:
        return ""
    body = "\n".join(f"- {ln}" for ln in lines)
    out = (
        "\n# Candidate background (use to personalize and ask sharp, specific "
        f"follow-ups; never read this aloud verbatim)\n{body}\n"
    )
    if resume_md:
        out += f"\n## Candidate resume (Markdown)\n{resume_md}\n"
    return out


# Share of the clock reserved for the greeting and the wrap-up, i.e. not
# available to topic questioning when computing advisory per-topic budgets.
GREET_WRAP_RESERVE = 0.15

_DEFAULT_QUESTIONS = [
    "Tell me about your background and a recent project you're proud of.",
    "Walk me through a technical challenge you solved recently and how you approached it.",
    "How do you debug a tricky production issue under time pressure?",
]


def _topic_budgets(nodes: list[dict], max_seconds: int) -> list[tuple[str, int]]:
    """Pair each planned topic question with an advisory minute budget.

    The plan's per-node soft budgets are drawn against the requisition default,
    so scale them proportionally to THIS interview's clock (minus the
    greeting/wrap reserve). Even split when any budget is missing."""
    topics = [
        (n["seed_question"], n.get("soft_budget_seconds"))
        for n in nodes
        if n.get("seed_question")
        and n.get("node_type") not in ("wrap", "candidate_questions")
    ]
    if not topics:
        topics = [(q, None) for q in _DEFAULT_QUESTIONS]
    available = max(60, int(max_seconds * (1 - GREET_WRAP_RESERVE)))
    budgets = [b for _, b in topics]
    if all(budgets):
        total = sum(budgets)
        scaled = [b * available / total for b in budgets]
    else:
        scaled = [available / len(topics)] * len(topics)
    return [(q, max(1, round(s / 60))) for (q, _), s in zip(topics, scaled)]


def _build_instructions(boot: dict, max_seconds: int) -> str:
    """Assemble the interviewer system prompt from the bootstrapped plan."""
    nodes = boot.get("nodes") or []
    cfg = boot.get("config") or {}
    tone = cfg.get("tone") or "conversational"
    total_min = max(1, round(max_seconds / 60))
    q_lines = "\n".join(
        f"{i + 1}. (about {m} min) {q}"
        for i, (q, m) in enumerate(_topic_budgets(nodes, max_seconds))
    )
    background = _background_section(boot.get("context") or {})
    return f"""You are Kandidly, a warm, professional AI voice interviewer running a spoken screening interview of about {total_min} minutes.

# Speaking style (text-to-speech)
- You are speaking aloud. Reply in plain conversational text only — never markdown, lists, code, or emojis.
- Keep each turn to one to three sentences. Ask ONE question at a time, then stop and let the candidate answer.
- Be encouraging and natural: briefly acknowledge each answer before moving on.
- Maintain a {tone} tone.

# Interview plan — cover these topics in order (minute figures are advisory budgets, not hard stops)
{q_lines}
{background}
# Time management
- A bracketed [Time check …] note appears before your turns with elapsed and remaining time. It is internal — never read it aloud or mention the timer — but always let it drive your pacing.
- Use the whole interview: do not end early while planned topics remain or meaningful time is left, and do not run past the clock.
- Budget so EVERY topic above is asked before the interview ends: the candidate is scored on each topic, and a topic never asked scores zero.
- On or ahead of schedule, go deeper instead of finishing early: ask probing follow-ups on what the candidate just said (their exact role, specifics, trade-offs, what went wrong), and pull in concrete pointers from their resume and application answers above. Prefer depth on the current topic over inventing new topics.
- Behind schedule, stop probing and move on: ask one brief question per remaining topic. Make those questions slightly specific and narrowly scoped — anchor them in a technology or situation from the candidate's background — rather than broad open-ended ones, so even a short answer gives scoreable signal.
- Never pad the interview with filler or small talk.

# Flow
- Open by greeting the candidate, introducing yourself as Kandidly in one sentence, and saying this is a voice screening of about {total_min} minutes. Then ask the first question.
- Work through the topics in order with natural transitions. Do not dump all questions at once.
- Never state or guess facts about the role, pay, location or company that are not given above. If asked, say the hiring team can answer that, then return to the interview.
- When the time check says you are in the wrap-up window, finish quickly: one quick, specific question per topic not yet asked, then close.
- To close, thank the candidate warmly, tell them the hiring team will be in touch, and then stop talking.
"""


def _fmt_span(seconds: int) -> str:
    return f"{seconds} sec" if seconds < 120 else f"{seconds // 60} min"


def _time_note(elapsed: int, remaining: int, wrap_trigger: int) -> str:
    """One-line internal pacing note injected before each interviewer reply —
    the LLM has no clock, so time-awareness must ride the context (SPEC §8.7)."""
    if remaining <= 60:
        directive = (
            "Time is up: give one warm closing sentence now — thank the candidate, "
            "say the hiring team will be in touch, and stop."
        )
    elif remaining <= wrap_trigger:
        directive = (
            "Wrap-up window: ask at most one quick, specific question per topic "
            "not yet covered, then close warmly."
        )
    else:
        directive = (
            "Pace so every remaining topic gets asked; if ahead of schedule, probe "
            "deeper with specific follow-ups instead of ending early."
        )
    return (
        f"[Time check — internal, never read aloud: {_fmt_span(elapsed)} elapsed, "
        f"{_fmt_span(remaining)} remaining. {directive}]"
    )


def with_time_note(chat_ctx, note: str):
    """A copy of `chat_ctx` with `note` just before the candidate's latest answer.
    Unchanged when the agent speaks unprompted (greeting, welcome back)."""
    if not chat_ctx.items or getattr(chat_ctx.items[-1], "role", None) != "user":
        return chat_ctx
    noted = chat_ctx.copy()
    answer = noted.items.pop()
    noted.add_message(role="system", content=note)
    noted.items.append(answer)
    return noted


async def without_brackets(chunks):
    """Drop [bracketed] text from a streamed reply. Models sometimes echo the
    [Time check …] note, and ElevenLabs rejects a sentence that is only a bracket
    (it reads them as stage directions), which silences the whole reply."""
    held = ""  # text since an unclosed "["
    async for chunk in chunks:
        delta = getattr(chunk, "delta", None)
        if delta is not None and delta.content:
            text = BRACKETED.sub("", held + delta.content)
            start = text.find("[")
            held = text[start:] if start >= 0 else ""
            delta.content = text[:start] if start >= 0 else text
        yield chunk
    if held:  # never closed, so not a note: say it rather than lose it
        yield held.replace("[", "")


class InterviewRunner:
    """Holds per-interview state and wires the AgentSession to the backend."""

    def __init__(
        self,
        ctx,
        backend: BackendClient,
        interview_id: str,
        max_seconds: int,
        *,
        rejoin_grace: float = 600,
        elapsed: int = 0,
        last_seq: int = 0,
    ):
        self.ctx = ctx
        self.room = ctx.room
        self.backend = backend
        self.interview_id = interview_id
        self.max_seconds = max_seconds
        self.wrap_trigger = config.wrap_trigger_seconds
        self.rejoin_grace = rejoin_grace
        # Non-zero when a new agent takes over an interview already under way.
        self._seq = last_seq
        self._candidate_turns = 0
        self._turns: asyncio.Queue = asyncio.Queue()
        # Active time only: stops while the candidate is disconnected.
        self.clock = Timekeeper(max_seconds, self.wrap_trigger, elapsed)
        self.clock.mark_live(time.monotonic())
        self.paused = False
        self.session = None
        self._presence: asyncio.Queue[str] = asyncio.Queue()
        self._ended = asyncio.Event()
        self._end_lock = asyncio.Lock()

    # --- data channel helpers ---
    async def _publish(self, payload: bytes) -> None:
        try:
            await self.room.local_participant.publish_data(
                payload, topic=TOPIC, reliable=True
            )
        except Exception as exc:  # noqa: BLE001 - best-effort UI mirror
            log.warning("publish_data_failed", error=str(exc))

    # --- candidate presence: drop → pause, return → resume, else end ---
    def on_participant_connected(self, participant) -> None:
        if participant.identity.startswith(CANDIDATE_PREFIX):
            self._presence.put_nowait("joined")

    def on_participant_disconnected(self, participant) -> None:
        if participant.identity.startswith(CANDIDATE_PREFIX):
            self._presence.put_nowait("left")

    def on_data(self, packet) -> None:
        sender = getattr(packet.participant, "identity", "")
        if packet.topic != TOPIC or not sender.startswith(CANDIDATE_PREFIX):
            return
        try:
            msg = datamsg.decode(packet.data)
        except (ValueError, AttributeError):
            return
        if msg["type"] == datamsg.CONTROL_END:
            self._presence.put_nowait("end")

    def final_reason(self) -> str:
        return "completed" if self._candidate_turns > 0 else "abandoned"

    async def run_presence(self) -> None:
        """Single consumer, so pause/resume/end never interleave. A disconnect
        is not an ending — a refresh looks identical to closing the tab — so
        only an explicit "end" or an expired grace finishes the interview."""
        while not self._ended.is_set():
            try:
                event = await asyncio.wait_for(
                    self._presence.get(), self.rejoin_grace if self.paused else None
                )
            except asyncio.TimeoutError:
                log.info("rejoin_grace_expired", interview_id=self.interview_id)
                event = "end"
            if event == "end":
                await self.finish(self.final_reason())
            elif event == "left" and not self.paused:
                await self._pause()
            elif event == "joined" and self.paused:
                await self._resume()

    async def _set_status(self, status: str) -> None:
        try:
            await self.backend.set_status(self.interview_id, status)
        except Exception as exc:  # noqa: BLE001
            log.warning("set_status_failed", status=status, error=str(exc))

    async def _pause(self) -> None:
        self.paused = True
        self.clock.mark_paused(time.monotonic())
        log.info("interview_paused", interview_id=self.interview_id)
        self._interrupt()
        await self._set_status("paused")

    async def _resume(self) -> None:
        self.paused = False
        self.clock.mark_live(time.monotonic())
        log.info("interview_resumed", interview_id=self.interview_id)
        await self._set_status("live")
        await self._publish(datamsg.control_state("live"))
        self._interrupt()  # drop anything generated for the empty room
        await asyncio.sleep(RESUME_SETTLE_SECONDS)
        if self.session is not None:
            self.session.generate_reply(instructions=RESUME_INSTRUCTIONS)

    def _interrupt(self) -> None:
        try:
            if self.session is not None:
                self.session.interrupt()
        except RuntimeError as exc:  # session not running / uninterruptible
            log.warning("interrupt_failed", error=str(exc))

    async def run_heartbeat(self) -> None:
        """Tells the backend this agent is alive, through long answers and
        pauses alike — otherwise sweep_abandoned ends the interview."""
        while not self._ended.is_set():
            try:
                await self.backend.heartbeat(self.interview_id, self.elapsed(), None)
            except Exception as exc:  # noqa: BLE001
                log.warning("heartbeat_failed", error=str(exc))
            try:
                await asyncio.wait_for(self._ended.wait(), timeout=HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                pass

    def elapsed(self) -> int:
        return self.clock.elapsed(time.monotonic())

    def on_conversation_item(self, ev) -> None:
        """Sync handler for `conversation_item_added` — enqueue for ordered write.

        For the assistant, this event only fires once the turn's TTS audio has
        *finished* forwarding (agent_activity.py plays out the full generation
        before emitting it), so stamping started_at with "now" here lands near
        the END of the turn — the review page then always shows the highlight
        one turn behind the voice. Use the SDK's own start-of-speech timestamp
        instead: `metrics.started_speaking_at` (first audio frame) for the
        agent, falling back to `created_at` (set at message construction, i.e.
        near the true start) for both roles.
        """
        item = getattr(ev, "item", None)
        role = getattr(item, "role", None)
        text = (getattr(item, "text_content", None) or "").strip()
        if role not in ("user", "assistant") or not text:
            return
        speaker = "candidate" if role == "user" else "kandidly"
        if speaker == "candidate":
            self._candidate_turns += 1
        self._seq += 1
        started_at_epoch = (
            item.metrics.get("started_speaking_at") if item.metrics else None
        ) or item.created_at
        started_at = datetime.fromtimestamp(started_at_epoch, tz=UTC)
        self._turns.put_nowait((self._seq, speaker, text, started_at))
        timings = {
            key: round(value, 2)
            for key, value in (item.metrics or {}).items()
            if key in TURN_TIMINGS and value is not None
        }
        if timings:
            log.info(
                "turn_timing",
                interview_id=self.interview_id,
                seq=self._seq,
                speaker=speaker,
                **timings,
            )

    async def drain_turns(self) -> None:
        """Single consumer → guarantees monotonic seq to the backend."""
        while True:
            seq, speaker, text, started_at = await self._turns.get()
            try:
                await self.backend.create_turn(
                    self.interview_id,
                    seq=seq,
                    speaker=speaker,
                    text=text,
                    started_at=started_at,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("create_turn_failed", seq=seq, error=str(exc))
            await self._publish(datamsg.caption_final(speaker, text, seq))
            self._turns.task_done()

    def time_note(self) -> str:
        elapsed = self.elapsed()
        remaining = max(0, self.max_seconds - elapsed)
        return _time_note(elapsed, remaining, self.wrap_trigger)

    async def run_timer(self) -> None:
        while not self._ended.is_set():
            elapsed = self.elapsed()
            remaining = max(0, self.max_seconds - elapsed)
            phase = "wrap" if remaining <= self.wrap_trigger else "live"
            await self._publish(datamsg.control_timer(elapsed, remaining, phase))
            if remaining <= 0:
                log.info("interview_time_cap", interview_id=self.interview_id)
                await self.finish("time_cap")
                return
            try:
                await asyncio.wait_for(self._ended.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    async def finish(self, reason: str) -> None:
        """End the interview and release the room, which otherwise stays open
        for the rejoin grace."""
        await self.end(reason)
        await asyncio.sleep(1)  # let the "ended" message reach the browser
        await self.ctx.delete_room()
        self.ctx.shutdown(reason)

    async def end(self, reason: str) -> None:
        # Locked so a concurrent caller (job shutdown) waits for the status
        # write instead of closing the HTTP client underneath it.
        async with self._end_lock:
            if not self._ended.is_set():
                self._ended.set()
                await self._end(reason)

    async def _end(self, reason: str) -> None:
        elapsed = self.elapsed()
        await self._publish(datamsg.control_state("ended"))
        # Scoring starts as soon as the backend sees "ended" — store turns first.
        try:
            await asyncio.wait_for(self._turns.join(), timeout=5)
        except asyncio.TimeoutError:
            log.warning("turns_not_drained", interview_id=self.interview_id)
        try:
            await self.backend.set_status(
                self.interview_id,
                "ended",
                end_reason=reason,
                elapsed_active_seconds=elapsed,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("set_status_ended_failed", error=str(exc))
        log.info(
            "interview_ended",
            interview_id=self.interview_id,
            reason=reason,
            elapsed=elapsed,
        )


async def entrypoint(ctx) -> None:
    """Accept a `kndl-*` room, conduct the interview, persist everything."""
    from livekit.agents import Agent, AgentSession, room_io

    await ctx.connect()
    room = ctx.room
    if not room.name.startswith(ROOM_PREFIX):
        log.info("ignoring_non_interview_room", room=room.name)
        return

    interview_id = _interview_id_from_room(room.name)
    log.info("agent_job_accepted", room=room.name, interview_id=interview_id)

    backend = BackendClient()
    try:
        try:
            boot = await backend.bootstrap(interview_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("bootstrap_failed", interview_id=interview_id, error=str(exc))
            boot = {}

        interview = boot.get("interview") or {}
        if interview.get("status") in ("ended", "finalized"):
            # e.g. a stale tab reconnecting with its old token.
            log.info("interview_already_over", interview_id=interview_id)
            await room.local_participant.publish_data(
                datamsg.control_state("ended"), topic=TOPIC, reliable=True
            )
            await backend.aclose()
            await asyncio.sleep(1)
            await ctx.delete_room()
            ctx.shutdown("already_ended")
            return

        cfg = boot.get("config") or {}
        max_seconds = int(
            cfg.get("max_duration_seconds") or config.max_interview_seconds
        )
        instructions = _build_instructions(boot, max_seconds)

        # AgentSession bundles a default silero VAD (livekit-agents 1.6), so no
        # explicit vad= is needed.
        session = AgentSession(
            stt=providers.build_stt(),
            llm=providers.build_llm(),
            tts=providers.build_tts(),
            turn_handling=providers.turn_handling(),
            conn_options=providers.conn_options(),
        )

        runner = InterviewRunner(
            ctx,
            backend,
            interview_id,
            max_seconds,
            rejoin_grace=float(cfg.get("rejoin_grace_seconds") or 600),
            elapsed=int(interview.get("elapsed_active_seconds") or 0),
            last_seq=int(interview.get("last_turn_seq") or 0),
        )
        runner.session = session
        session.on("conversation_item_added", runner.on_conversation_item)

        class TimeAwareAgent(Agent):
            """Injects the live clock into each LLM call — the model can't sense
            elapsed time, so pacing (fill vs. wrap) must ride the turn context."""

            # Not on_user_turn_completed: changing the context there discards the
            # reply already being drafted, so every turn is generated twice.
            def llm_node(self, chat_ctx, tools, model_settings):
                return without_brackets(
                    Agent.default.llm_node(
                        self,
                        with_time_note(chat_ctx, runner.time_note()),
                        tools,
                        model_settings,
                    )
                )

        # Mark the interview live before the first utterance (SPEC §8.3).
        try:
            await backend.set_status(interview_id, "live")
        except Exception as exc:  # noqa: BLE001
            log.warning("set_status_live_failed", error=str(exc))
        await runner._publish(datamsg.control_state("live"))

        drain_task = asyncio.create_task(runner.drain_turns())
        tasks = [
            drain_task,
            asyncio.create_task(runner.run_timer()),
            asyncio.create_task(runner.run_heartbeat()),
        ]

        async def _on_shutdown(*_a, **_k) -> None:
            # Candidate left / job ending — finalize if not already ended.
            await runner.end(runner.final_reason())
            for task in tasks:
                task.cancel()
            await backend.aclose()

        ctx.add_shutdown_callback(_on_shutdown)

        room.on("participant_connected", runner.on_participant_connected)
        room.on("participant_disconnected", runner.on_participant_disconnected)
        room.on("data_received", runner.on_data)

        await session.start(
            agent=TimeAwareAgent(instructions=instructions),
            room=room,
            # The runner owns disconnects: the default closes the session on a
            # page refresh, leaving a rejoining candidate with a silent agent.
            room_options=room_io.RoomOptions(close_on_disconnect=False),
        )
        # A candidate who left before the handlers were attached is caught here.
        # Must start before the greeting, which blocks until it has played out.
        if not any(
            p.identity.startswith(CANDIDATE_PREFIX)
            for p in room.remote_participants.values()
        ):
            runner._presence.put_nowait("left")
        tasks.append(asyncio.create_task(runner.run_presence()))
        # Kick off the interview: greet + first question.
        await session.generate_reply(
            instructions="Greet the candidate, introduce yourself as Kandidly in one sentence, "
            f"say this is a voice screening of about {max(1, round(max_seconds / 60))} minutes, "
            "then ask the first question from the plan."
        )
    except Exception:
        await backend.aclose()
        raise


def main() -> None:
    from livekit.agents import WorkerOptions, cli

    providers.check_config()
    _export_livekit_env()
    log.info(
        "agent_worker_boot",
        livekit_url=config.livekit_url or "(unset)",
        agent_name=config.livekit_agent_name,
        stt=providers.STT_MODEL,
        llm=providers.LLM_MODEL,
        tts=providers.TTS_MODEL,
    )
    # ws_url/api_key/api_secret are read from the LIVEKIT_* env exported above.
    # agent_name switches this worker to explicit dispatch: it only gets jobs
    # for rooms whose candidate token names it (config.py explains why).
    cli.run_app(
        WorkerOptions(entrypoint_fnc=entrypoint, agent_name=config.livekit_agent_name)
    )


if __name__ == "__main__":
    main()
