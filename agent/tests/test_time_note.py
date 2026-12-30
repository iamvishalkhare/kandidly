import asyncio

from livekit.agents import llm

from worker import with_time_note, without_brackets


def _ctx(*roles):
    ctx = llm.ChatContext.empty()
    for role in roles:
        ctx.add_message(role=role, content=f"{role} text")
    return ctx


def test_note_goes_before_the_answer_without_touching_the_original():
    ctx = _ctx("system", "assistant", "user")
    noted = with_time_note(ctx, "[Time check]")
    assert [m.role for m in noted.items] == ["system", "assistant", "system", "user"]
    assert noted.items[2].text_content == "[Time check]"
    # LiveKit compares this context to decide whether a drafted reply is usable.
    assert len(ctx.items) == 3


def test_no_note_when_the_agent_speaks_unprompted():
    ctx = _ctx("system")
    assert with_time_note(ctx, "[Time check]") is ctx


async def _spoken(*parts):
    async def chunks():
        for part in parts:
            yield llm.ChatChunk(id="1", delta=llm.ChoiceDelta(content=part))

    out = [
        c if isinstance(c, str) else c.delta.content
        async for c in without_brackets(chunks())
    ]
    return "".join(out)


def test_echoed_note_is_never_spoken():
    say = lambda *parts: asyncio.run(_spoken(*parts))  # noqa: E731
    assert say("[Time check: 1 min]\nHi ", "Asha.") == "Hi Asha."
    assert say("[Time ", "check — 1 min", " elapsed] Hi", " Asha.") == "Hi Asha."
    assert say("Nice. [laughs] Go on.") == "Nice. Go on."
    assert say("Nothing to strip.") == "Nothing to strip."
    # An unclosed bracket must not swallow the reply.
    assert say("Hi [Asha, how ", "are you?") == "Hi Asha, how are you?"
