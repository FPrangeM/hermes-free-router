from hermes_router.guardrails import FreeOnlyEnforcer
from hermes_router.models import CandidateModel


def test_blocks_paid_openrouter_models_offline_and_online() -> None:
    enforcer = FreeOnlyEnforcer(strict_free_only=True)
    ok_paid, reason_paid = enforcer.verify(
        CandidateModel(provider="openrouter", model_id="openai/gpt-4o")
    )
    assert ok_paid is False
    assert reason_paid == "blocked_non_free_openrouter_suffix"

    ok_free, _ = enforcer.verify(
        CandidateModel(provider="openrouter", model_id="qwen/qwen3-coder:free")
    )
    assert ok_free is True

    # Now simulate live catalog sync where model has non-zero pricing
    enforcer.openrouter_catalog_synced = True
    enforcer.openrouter_catalog = {
        "qwen/qwen3-coder:free": {"pricing": {"prompt": "0.0001", "completion": "0"}},
        "meta-llama/llama-3.3-70b-instruct:free": {"pricing": {"prompt": "0", "completion": "0"}},
    }
    ok_sneaky, reason_sneaky = enforcer.verify(
        CandidateModel(provider="openrouter", model_id="qwen/qwen3-coder:free")
    )
    assert ok_sneaky is False
    assert reason_sneaky == "blocked_openrouter_nonzero_pricing"

    ok_legit, _ = enforcer.verify(
        CandidateModel(provider="openrouter", model_id="meta-llama/llama-3.3-70b-instruct:free")
    )
    assert ok_legit is True

    ok_meta, _ = enforcer.verify(
        CandidateModel(provider="openrouter", model_id="openrouter/free")
    )
    assert ok_meta is True


def test_gemini_and_nous_guardrails() -> None:
    enforcer = FreeOnlyEnforcer(strict_free_only=True)

    assert enforcer.verify(CandidateModel(provider="gemini", model_id="gemini-2.5-flash"))[0] is True
    assert enforcer.verify(CandidateModel(provider="gemini", model_id="gemini-2.5-flash-lite"))[0] is True
    assert enforcer.verify(CandidateModel(provider="gemini", model_id="gemini-2.5-pro"))[0] is True
    assert enforcer.verify(CandidateModel(provider="gemini", model_id="veo-2.0-generate"))[0] is False
    assert enforcer.verify(CandidateModel(provider="gemini", model_id="imagen-3.0-generate"))[0] is False

    assert enforcer.verify(CandidateModel(provider="nous", model_id="nous/welcome"))[0] is True
    assert enforcer.verify(CandidateModel(provider="nous", model_id="anthropic/claude-sonnet-4"))[0] is False
    assert enforcer.verify(CandidateModel(provider="ollama", model_id="qwen2.5:7b"))[0] is True
