import asyncio
import time

import pytest

import providers


@pytest.fixture(autouse=True)
def own_keys(monkeypatch):
    monkeypatch.setattr(providers, "ELEVENLABS_API_KEY", "el-key")
    monkeypatch.setattr(
        providers, "LLM_API_KEYS", {"google": "g-key", "openrouter": "or-key"}
    )
    monkeypatch.setattr(providers, "STT_MODEL", "elevenlabs:scribe_v2_realtime")
    monkeypatch.setattr(providers, "LLM_MODEL", "google:gemini-helium")
    monkeypatch.setattr(providers, "TTS_MODEL", "elevenlabs:eleven_v4_turbo")
    monkeypatch.setattr(providers, "TTS_VOICE", "")


def test_scribe_streams_and_commits_on_silence():
    stt = providers.build_stt()
    assert stt.capabilities.streaming
    # Unset, the plugin asks for manual commits and never sends a final transcript.
    silence = stt._opts.server_vad["vad_silence_threshold_secs"]
    assert 0 < silence < providers.turn_handling()["endpointing"]["min_delay"]


def test_v4_voice_goes_over_http_and_flash_over_websocket(monkeypatch):
    from livekit.agents import tts

    v4 = providers.build_tts()
    assert isinstance(v4, tts.StreamAdapter)
    assert v4.model == "eleven_v4_turbo"

    monkeypatch.setattr(providers, "TTS_MODEL", "elevenlabs:eleven_flash_v2_5")
    monkeypatch.setattr(providers, "TTS_VOICE", "voice-1")
    flash = providers.build_tts()
    assert not isinstance(flash, tts.StreamAdapter)
    assert flash._opts.voice_id == "voice-1"
    # The requisition's own voice beats the env file.
    assert providers.build_tts("voice-2")._opts.voice_id == "voice-2"


@pytest.mark.parametrize(
    ("spec", "model", "host", "key"),
    [
        ("google:gemini-helium", "gemini-helium", "googleapis.com", "g-key"),
        (
            "openrouter:google/gemini-helium",
            "google/gemini-helium",
            "openrouter.ai",
            "or-key",
        ),
    ],
)
def test_llm_calls_its_provider_directly(monkeypatch, spec, model, host, key):
    monkeypatch.setattr(providers, "LLM_MODEL", spec)
    llm = providers.build_llm()
    assert llm.model == model
    assert host in str(llm._client.base_url)
    assert llm._client.api_key == key
    assert llm._opts.reasoning_effort == "minimal"
    assert llm._opts.max_completion_tokens == providers.LLM_MAX_TOKENS


def test_livekit_inference_ids_still_work(monkeypatch):
    from livekit.agents import inference

    monkeypatch.setenv("LIVEKIT_API_KEY", "k")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s")
    monkeypatch.setattr(providers, "ELEVENLABS_API_KEY", "")
    monkeypatch.setattr(providers, "LLM_API_KEYS", {"google": "", "openrouter": ""})
    monkeypatch.setattr(providers, "STT_MODEL", "assemblyai/universal-streaming")
    monkeypatch.setattr(providers, "LLM_MODEL", "google/gemini-2.5-flash")
    monkeypatch.setattr(providers, "TTS_MODEL", "cartesia/sonic-2:some-voice")
    providers.check_config()  # no own keys needed
    assert providers.turn_handling() == {}
    assert isinstance(providers.build_stt(), inference.STT)
    assert isinstance(providers.build_llm(), inference.LLM)
    assert isinstance(providers.build_tts(), inference.TTS)


def test_check_config_names_missing_keys(monkeypatch):
    monkeypatch.setattr(providers, "ELEVENLABS_API_KEY", "")
    monkeypatch.setattr(providers, "LLM_API_KEYS", {"google": "", "openrouter": ""})
    with pytest.raises(ValueError, match="ELEVENLABS_API_KEY.*GOOGLE_API_KEY"):
        providers.check_config()


def test_check_config_rejects_unknown_provider(monkeypatch):
    monkeypatch.setattr(providers, "LLM_MODEL", "anthropic:claude")
    with pytest.raises(ValueError, match="unsupported model"):
        providers.check_config()


def test_stalled_llm_call_is_retried_quickly(monkeypatch):
    """A hung provider call must not leave the candidate waiting: the retry answers."""
    asyncio.run(_stalled_call(monkeypatch))


async def _stalled_call(monkeypatch):
    from livekit.agents import llm as lk_llm

    calls = 0

    async def serve(reader, writer):
        nonlocal calls
        calls += 1
        await reader.readuntil(b"\r\n\r\n")
        if calls == 1:
            await asyncio.sleep(5)  # hang without answering
        else:
            chunk = (
                b'data: {"id":"1","object":"chat.completion.chunk","created":1,'
                b'"model":"m","choices":[{"index":0,"delta":{"role":"assistant",'
                b'"content":"Hello."},"finish_reason":null}]}\n\ndata: [DONE]\n\n'
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n" + chunk
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setitem(providers.LLM_URLS, "google", f"http://127.0.0.1:{port}/")
    monkeypatch.setattr(providers, "LLM_STALL_SECONDS", 0.3)

    ctx = lk_llm.ChatContext()
    ctx.add_message(role="user", content="Hi")
    started = time.monotonic()
    text = ""
    async with providers.build_llm().chat(
        chat_ctx=ctx, conn_options=providers.conn_options().llm_conn_options
    ) as stream:
        async for chunk in stream:
            text += (chunk.delta.content or "") if chunk.delta else ""
    assert text == "Hello."
    assert calls == 2
    assert time.monotonic() - started < 2
    server.close()


def test_later_instructions_stay_in_the_conversation_for_google():
    from livekit.agents import llm as lk_llm

    ctx = lk_llm.ChatContext()
    ctx.add_message(role="system", content="You are Kandidly.")
    ctx.add_message(role="system", content="Greet the candidate.")
    out = providers.with_inline_instructions(ctx).items
    assert [m.role for m in out] == ["system", "user"]  # never only system messages
    assert "Greet the candidate." in out[1].text_content
    assert [m.role for m in ctx.items] == ["system", "system"]  # original untouched
