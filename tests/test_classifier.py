from hermes_router.classifier import classify_request
from hermes_router.config import ClassifierConfig
from hermes_router.models import ComplexityTier


def test_simple_prompt_classification() -> None:
    cfg = ClassifierConfig()
    res = classify_request(
        {"model": "router/auto", "messages": [{"role": "user", "content": "Traduza: Good morning"}]},
        cfg,
    )
    assert res.tier == ComplexityTier.SIMPLE


def test_intermediate_prompt_classification() -> None:
    cfg = ClassifierConfig()
    res = classify_request(
        {
            "model": "router/auto",
            "messages": [
                {
                    "role": "user",
                    "content": "Analise este endpoint Python e escreva testes unitários pytest para validar o payload.",
                }
            ],
        },
        cfg,
    )
    assert res.tier == ComplexityTier.INTERMEDIATE


def test_complex_prompt_with_code_and_debugging() -> None:
    cfg = ClassifierConfig()
    prompt = (
        "Preciso depurar um deadlock em asyncio e refatorar a arquitetura de concorrência.\n"
        "```python\nasync def worker(): pass\n```"
    )
    res = classify_request(
        {"model": "router/auto", "messages": [{"role": "user", "content": prompt}]},
        cfg,
    )
    assert res.tier == ComplexityTier.COMPLEX
    assert any("complex_keywords" in r for r in res.reasons)
    assert any("code_blocks" in r for r in res.reasons)


def test_sticky_tool_loop_prevents_downgrade() -> None:
    cfg = ClassifierConfig()
    res = classify_request(
        {
            "model": "router/auto",
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {}}}],
            "messages": [
                {"role": "user", "content": "ok"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "tc1", "content": "file contents"},
            ],
        },
        cfg,
    )
    assert res.in_tool_loop is True
    assert res.requires_tools is True
    assert res.tier in {ComplexityTier.INTERMEDIATE, ComplexityTier.COMPLEX}


def test_virtual_model_overrides_and_vision() -> None:
    cfg = ClassifierConfig()
    res = classify_request(
        {
            "model": "router/complex",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "oi"},
                        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                    ],
                }
            ],
        },
        cfg,
    )
    assert res.tier == ComplexityTier.COMPLEX
    assert res.requires_vision is True

    aux = classify_request(
        {"model": "router/auxiliary", "messages": [{"role": "user", "content": "Summarize thread"}]},
        cfg,
    )
    assert aux.tier == ComplexityTier.SIMPLE
    assert aux.is_auxiliary is True
