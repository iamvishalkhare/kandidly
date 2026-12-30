"""The interviewer may not end the interview before its time (worker.py)."""

import asyncio

import pytest

from worker import GOODBYE, LAST_RESORT_QUESTION, without_early_goodbye


def run(*replies: str, final_minutes: bool = False) -> tuple[str, list]:
    """Speak through the guard; each generate() call streams the next reply."""
    corrections: list = []
    pending = list(replies)

    def generate(correction):
        corrections.append(correction)
        words = pending.pop(0).split(" ")

        async def stream():
            for i, word in enumerate(words):
                yield word if i == 0 else f" {word}"

        return stream()

    async def speak():
        return "".join(
            [s async for s in without_early_goodbye(generate, 12, final_minutes)]
        )

    return asyncio.run(speak()), corrections


def test_ordinary_reply_is_untouched():
    text = "Makes sense. What if the gateway times out? Take your time."
    assert run(text) == (text, [None])


def test_goodbye_is_replaced_with_a_question():
    spoken, corrections = run(
        "Got it. Thank you so much for your time today. The team will be in touch.",
        "Got it. How would you test that?",
    )
    # Carries on from what was already said, without saying it twice.
    assert spoken.split() == "Got it. How would you test that?".split()
    assert "12 minutes remain" in corrections[1]


@pytest.mark.parametrize(
    "text",
    [
        "That wraps up our questions for today.",
        "That covers everything I wanted to ask today, Asha.",
        "We're right at the end of our time together.",
        "The hiring team will be in touch soon.",
        "Have a great rest of your day!",
    ],
)
def test_goodbyes_are_recognised(text):
    assert GOODBYE.search(text)


def test_goodbye_after_a_question_is_just_dropped():
    spoken, corrections = run("Why Kafka? Have a great day!")
    assert spoken.strip() == "Why Kafka?"
    assert len(corrections) == 1


def test_never_leaves_the_candidate_in_silence():
    bye = "Thanks for your time today. Goodbye!"
    assert run(bye, bye)[0] == LAST_RESORT_QUESTION


def test_asking_for_their_questions_waits_for_the_final_minutes():
    ask = "What questions do you have for the hiring team?"
    assert run(ask, "How would you test that?")[0] == "How would you test that?"
    assert run(ask, final_minutes=True)[0] == ask


@pytest.mark.parametrize(
    "text",
    [
        "The hiring team can answer that.",
        "Suppose you have a great deal of traffic.",
        "How did you follow up with the vendor?",
        "Thanks, that helps.",
        "Your design covers the retry path well.",
        "Let's move to the end of the pipeline.",
    ],
)
def test_ordinary_phrases_are_not_goodbyes(text):
    assert not GOODBYE.search(text)
