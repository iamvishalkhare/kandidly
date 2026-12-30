"""Voices a hiring team can pick for a requisition's interviewer.

The builder shows the same keys, with a recorded sample of each, in
web/src/pages/console/interviewerVoices.ts and web/public/voices/.
"""

from __future__ import annotations

from typing import Any, Literal, NamedTuple

VoiceKey = Literal["tia", "mayur", "rahul", "ranbir", "alisha"]
DEFAULT_VOICE: VoiceKey = "rahul"


class Voice(NamedTuple):
    elevenlabs_id: str
    # Completes "Maintain a … tone" in the interviewer's prompt, so the words
    # match how the voice sounds.
    style: str


VOICES: dict[VoiceKey, Voice] = {
    "tia": Voice("OUBnvvuqEKdDWtapoJFn", "crisp, direct and confident but always respectful"),
    "mayur": Voice("9IAi5SvX5bAamiDIdLdI", "calm, measured and professional"),
    "rahul": Voice("txk8uOzZ0iCh0B9mFSRG", "natural, relaxed and conversational"),
    "ranbir": Voice("9PvnT6XRzlljoaDG6Knu", "warm, friendly and encouraging"),
    "alisha": Voice("ftDdhfYtmfGP0tFlBYA1", "gentle, patient and reassuring"),
}


def voice_for(interview_config: dict[str, Any] | None) -> Voice:
    """The chosen voice; requisitions saved before voices existed get the default."""
    key: Any = (interview_config or {}).get("voice")
    return VOICES.get(key, VOICES[DEFAULT_VOICE])
