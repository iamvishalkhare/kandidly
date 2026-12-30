"""pydantic-ai agent factories, one per non-realtime LLM role (SPEC §3.3, §3.1).

[VERIFY-DOC] The pydantic-ai surface (Agent constructor, `result_type` vs
`output_type`, run methods, TestModel/FunctionModel) MUST be confirmed against
the installed version — the documented API wins over this sketch (SPEC §0.2).
Import of pydantic_ai is lazy so unit tests that inject TestModel don't require
provider keys, and so importing this module never fails when the SDK differs.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, cast

from app.core.config import settings
from app.llm.prompts import PROMPT_VERSIONS, load_prompt
from app.llm.schemas import (
    CriterionScoreOut,
    IntegrityReviewOut,
    QuestionPlanOut,
    ReportDraft,
    SnapshotBatchOut,
    SourceDigest,
    TurnAnnotationOut,
)

# Maps a `provider:model` prefix to the plain env var the provider SDK reads and
# the corresponding KANDIDLY_-prefixed setting. Prefixes are what pydantic-ai's
# model-string inference accepts (SPEC §3.3).
_PROVIDER_ENV: dict[str, tuple[str, str]] = {
    "anthropic": ("ANTHROPIC_API_KEY", "anthropic_api_key"),
    "openai": ("OPENAI_API_KEY", "openai_api_key"),
    "google": ("GOOGLE_API_KEY", "google_api_key"),
    "google-gla": ("GOOGLE_API_KEY", "google_api_key"),
    "google-vertex": ("GOOGLE_API_KEY", "google_api_key"),
    "openrouter": ("OPENROUTER_API_KEY", "openrouter_api_key"),
}


# Reply caps, thinking included. OpenRouter reserves credit for the longest reply a
# call allows, so uncapped parallel calls get refused (402) on a modest balance.
MAX_TOKENS = 16_000
MAX_TOKENS_LIGHT = 4_000


def ensure_provider_env(model: str) -> None:
    """Bridge the KANDIDLY_-prefixed key for `model`'s provider to the plain env
    var the provider SDK (and pydantic-ai) reads. Raises a friendly error when
    that key is absent. Unknown prefixes (e.g. `test:`) are left to pydantic-ai."""
    import os

    from app.core.errors import AppError

    provider = model.split(":", 1)[0]
    entry = _PROVIDER_ENV.get(provider)
    if entry is None:
        return
    env_var, setting_name = entry
    value = getattr(settings, setting_name, "")
    if value and not os.environ.get(env_var):
        os.environ[env_var] = value

    if not os.environ.get(env_var):
        raise AppError(
            "not_ready",
            f"LLM provider '{provider}' not configured — set KANDIDLY_{env_var} "
            "in infra/.env and restart the stack",
            status_code=503,
        )


def _make_agent(model: str, output_type: Any, system_prompt: str, *, light: bool = False):
    """Construct a pydantic-ai Agent.

    `light` caps reasoning for high-volume extraction roles: thinking tokens are
    billed as output and these calls don't need them."""
    from pydantic_ai import Agent  # lazy import
    from pydantic_ai.settings import ModelSettings

    ensure_provider_env(model)
    model_settings: dict[str, Any] = {"max_tokens": MAX_TOKENS_LIGHT if light else MAX_TOKENS}
    if light and model.startswith("openrouter:"):
        model_settings["openrouter_reasoning"] = {"effort": "low"}
    elif light and model.startswith("google:"):
        model_settings["google_thinking_config"] = {"thinking_level": "low"}
    return Agent(
        model,
        output_type=output_type,
        system_prompt=system_prompt,
        model_settings=cast(ModelSettings, model_settings),
    )


@lru_cache
def source_summarizer():
    return _make_agent(settings.extract_llm, SourceDigest, load_prompt("enrich", "v1"), light=True)


@lru_cache
def plan_generator():
    return _make_agent(
        settings.plan_llm, QuestionPlanOut, load_prompt("plan", PROMPT_VERSIONS["plan"])
    )


@lru_cache
def evidence_annotator():
    return _make_agent(
        settings.annotate_llm,
        list[TurnAnnotationOut],
        load_prompt("annotate", "v1"),
        light=True,
    )


@lru_cache
def rubric_scorer():
    # Realtime scoring goes through the Batch API (SPEC §11.3); this single-shot
    # agent is used for the E15 individual-retry fallback and for tests.
    # PromptedOutput to match jobs/interviews.run_scoring: in tool-call mode
    # OpenRouter qwen3 omits `evidence` (defaults to []), which quote
    # verification then turns into an all-zero "Not assessable" assessment.
    from pydantic_ai import PromptedOutput  # lazy import

    return _make_agent(
        settings.score_llm, PromptedOutput(CriterionScoreOut), load_prompt("score", "v1")
    )


@lru_cache
def report_writer():
    return _make_agent(settings.report_llm, ReportDraft, load_prompt("report", "v1"))


@lru_cache
def proctor_vision():
    # Vision-capable model; called with [text, BinaryContent(image/webp), …]
    # batches by jobs/proctor_vision.py. PromptedOutput (JSON-by-instruction)
    # instead of the default tool-calling mode: OpenRouter's vision endpoints
    # (e.g. qwen2.5-vl) often ship without tool support and 404 otherwise.
    from pydantic_ai import PromptedOutput  # lazy import

    return _make_agent(
        settings.vision_llm,
        PromptedOutput(SnapshotBatchOut),
        load_prompt("proctor_vision", "v1"),
        light=True,
    )


@lru_cache
def integrity_reviewer():
    # Text-only: turns the accumulated per-frame analyses into the final
    # 0-100 integrity score (jobs/proctor_vision.review_integrity).
    return _make_agent(settings.integrity_llm, IntegrityReviewOut, load_prompt("integrity", "v1"))
