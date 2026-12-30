from pathlib import Path
from typing import get_args

import pytest

from app.domain.voices import DEFAULT_VOICE, VOICES, VoiceKey, voice_for
from app.schemas.interview_config import InterviewConfig


def test_every_voice_key_has_a_voice():
    assert set(VOICES) == set(get_args(VoiceKey))


@pytest.mark.parametrize("config", [None, {}, {"tone": "bar_raiser"}, {"voice": "gone"}])
def test_requisitions_without_a_known_voice_get_the_default(config):
    assert voice_for(config) == VOICES[DEFAULT_VOICE]


def test_config_saved_with_the_old_tone_still_loads():
    config = InterviewConfig(**{"tone": "bar_raiser"})
    assert config.voice == DEFAULT_VOICE


def test_every_voice_has_a_sample_and_a_builder_entry():
    web = Path(__file__).parents[2] / "web"
    if not web.exists():
        pytest.skip("web sources not mounted")
    builder = (web / "src/pages/console/interviewerVoices.ts").read_text()
    for key in VOICES:
        assert (web / f"public/voices/{key}.mp3").stat().st_size > 10_000
        assert f"value: '{key}'" in builder
