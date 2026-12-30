"""Speech and LLM providers for the live interview.

KANDIDLY_INFERENCE_STT / _LLM / _TTS each hold one of:
  - `elevenlabs:<model>`, `google:<model>` or `openrouter:<model>`: called directly,
    with our own key
  - `<provider>/<model>`: served and billed by LiveKit Cloud inference
so a provider can be swapped, or rolled back, from the env file alone.
"""

from __future__ import annotations

import os
from typing import Any

from livekit.agents import APIConnectOptions, inference, llm, tokenize, tts
from livekit.agents.voice.agent_session import SessionConnectOptions
from livekit.plugins import elevenlabs, openai

STT_MODEL = os.environ.get("KANDIDLY_INFERENCE_STT") or "elevenlabs:scribe_v2_realtime"
LLM_MODEL = os.environ.get("KANDIDLY_INFERENCE_LLM") or "google:gemini-helium"
TTS_MODEL = os.environ.get("KANDIDLY_INFERENCE_TTS") or "elevenlabs:eleven_v4_turbo"
TTS_VOICE = os.environ.get("KANDIDLY_INFERENCE_TTS_VOICE", "")
# The candidate waits in silence while the model thinks, so think as little as
# the model allows. Empty omits the option, for models that reject it.
LLM_REASONING = os.environ.get("KANDIDLY_INFERENCE_LLM_REASONING", "minimal")
LANGUAGE = os.environ.get("KANDIDLY_LANGUAGE", "en")
# Far above a one-to-three sentence reply plus its thinking. OpenRouter reserves
# credit for the longest reply a call allows, and uncapped calls get refused (402)
# when the balance is low.
LLM_MAX_TOKENS = 2000
# Roughly one call in thirty to Google hangs for 20 seconds or more, while a healthy
# one starts within about 3. Give up early and retry instead of leaving the candidate
# in silence for LiveKit's default 10 seconds.
LLM_STALL_SECONDS = 4.0
# Both speak the OpenAI chat API.
LLM_URLS = {
    "google": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "openrouter": "https://openrouter.ai/api/v1",
}

ELEVENLABS_API_KEY = os.environ.get("KANDIDLY_ELEVENLABS_API_KEY", "")
LLM_API_KEYS = {
    "google": os.environ.get("KANDIDLY_GOOGLE_API_KEY", ""),
    "openrouter": os.environ.get("KANDIDLY_OPENROUTER_API_KEY", ""),
}

# "Sarah", one of ElevenLabs' premade voices.
DEFAULT_ELEVENLABS_VOICE = "EXAVITQu4vr4xnSDxMaL"
# Silence before Scribe finalises a phrase. Must be sent explicitly: without it
# the plugin asks for manual commits and no final transcript ever arrives. It
# doesn't end the candidate's turn; the session's turn detector decides that.
SCRIBE_SILENCE_SECONDS = 0.3  # the API's minimum
# Shortest silence that ends the candidate's turn with Scribe. Must outlast Scribe's final
# transcript (0.5-0.9s after speech): one arriving later counts as the candidate
# talking again and cuts the interviewer off. The reply is drafted during this
# wait, so it adds little delay.
MIN_TURN_SILENCE_SECONDS = 1.1


def _split(spec: str, *own_key_providers: str) -> tuple[str, str] | None:
    """(provider, bare model id) if `spec` uses our own key, None for LiveKit inference."""
    provider, sep, model = spec.partition(":")
    if sep and provider in own_key_providers:
        return provider, model
    # LiveKit ids look like `provider/model`, optionally with a `:voice` suffix.
    if "/" not in provider:
        allowed = " or ".join(f"'{p}:<model>'" for p in own_key_providers)
        raise ValueError(
            f"unsupported model {spec!r}: use {allowed}, "
            "or a LiveKit inference id like 'provider/model'"
        )
    return None


def check_config() -> None:
    """Raise at startup rather than leave a candidate with a silent interviewer."""
    missing = set()
    for spec in (STT_MODEL, TTS_MODEL):
        if _split(spec, "elevenlabs") and not ELEVENLABS_API_KEY:
            missing.add("KANDIDLY_ELEVENLABS_API_KEY")
    own = _split(LLM_MODEL, *LLM_URLS)
    if own and not LLM_API_KEYS[own[0]]:
        missing.add(f"KANDIDLY_{own[0].upper()}_API_KEY")
    if missing:
        raise ValueError(f"set {', '.join(sorted(missing))} in the env file")


def build_stt() -> Any:
    own = _split(STT_MODEL, "elevenlabs")
    if own is None:
        return inference.STT(model=STT_MODEL, language=LANGUAGE)
    return elevenlabs.STT(
        api_key=ELEVENLABS_API_KEY,
        model_id=own[1],
        language_code=LANGUAGE,
        server_vad={"vad_silence_threshold_secs": SCRIBE_SILENCE_SECONDS},
    )


def turn_handling() -> Any:
    if _split(STT_MODEL, "elevenlabs") is None:
        return {}  # LiveKit's defaults suit its own speech-to-text
    return {"endpointing": {"min_delay": MIN_TURN_SILENCE_SECONDS}}


def conn_options() -> SessionConnectOptions:
    return SessionConnectOptions(
        llm_conn_options=APIConnectOptions(timeout=LLM_STALL_SECONDS)
    )


def with_inline_instructions(chat_ctx: llm.ChatContext) -> llm.ChatContext:
    """A copy with every system message after the first turned into a user message.

    Google pulls system messages out of the conversation, so later ones lose their
    place, and a chat of only system messages (the greeting) is refused as empty."""
    items: list[Any] = []
    seen_first = False
    for item in chat_ctx.items:
        if item.type == "message" and item.role in ("system", "developer"):
            if seen_first:
                item = llm.ChatMessage(
                    role="user",
                    content=[f"<instructions>\n{item.text_content}\n</instructions>"],
                    created_at=item.created_at,
                )
            seen_first = True
        items.append(item)
    return llm.ChatContext(items)


class GoogleLLM(openai.LLM):
    # Not livekit-plugins-google: it only sends a thinking level to models named
    # gemini-3*, so Helium would think for longer before every reply.
    def chat(self, *, chat_ctx: llm.ChatContext, **kwargs: Any) -> Any:
        return super().chat(chat_ctx=with_inline_instructions(chat_ctx), **kwargs)


def build_llm() -> Any:
    own = _split(LLM_MODEL, *LLM_URLS)
    if own is None:
        return inference.LLM(model=LLM_MODEL)
    provider, model = own
    options: dict[str, Any] = {}
    if LLM_REASONING:
        options["reasoning_effort"] = LLM_REASONING
    # Not LLM.with_openrouter(): it can't cap the reply length.
    llm_class = GoogleLLM if provider == "google" else openai.LLM
    return llm_class(
        model=model,
        api_key=LLM_API_KEYS[provider],
        base_url=LLM_URLS[provider],
        max_completion_tokens=LLM_MAX_TOKENS,
        **options,
    )


def build_tts(voice_id: str = "") -> Any:
    """`voice_id` is the requisition's ElevenLabs voice; LiveKit-served models have
    their own voices, so they only follow the env file."""
    own = _split(TTS_MODEL, "elevenlabs")
    if own is None:
        voice = {"voice": TTS_VOICE} if TTS_VOICE else {}
        return inference.TTS(model=TTS_MODEL, language=LANGUAGE, **voice)
    model = own[1]
    voice_tts = elevenlabs.TTS(
        api_key=ELEVENLABS_API_KEY,
        model=model,
        voice_id=voice_id or TTS_VOICE or DEFAULT_ELEVENLABS_VOICE,
        encoding="pcm_24000",  # the plugin's default is a 32 kbps mp3
        language=LANGUAGE,
    )
    if model.startswith(("eleven_v3", "eleven_v4")):
        # ElevenLabs rejects these on the websocket the plugin streams over
        # (HTTP 400), so stream each sentence over HTTP instead.
        return tts.StreamAdapter(
            tts=voice_tts,
            sentence_tokenizer=tokenize.blingfire.SentenceTokenizer(retain_format=True),
        )
    return voice_tts
