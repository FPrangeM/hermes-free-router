"""Three-tier complexity and capability classifier for Hermes Agent requests."""

from __future__ import annotations

import json
import re
from typing import Any

from hermes_router.config import ClassifierConfig
from hermes_router.models import ClassificationResult, ComplexityTier

_COMPLEX_RE = re.compile(
    r"\b("
    r"architect(?:ure)?|arquitetura|refactor(?:ing)?|refatorar|debug(?:ging)?|depurar|"
    r"traceback|stack\s*trace|exception|segfault|race\s*condition|deadlock|"
    r"multi[- ]?step|m[uú]ltiplas\s+etapas|plano\s+de\s+implementa[çc][aã]o|"
    r"root\s*cause|causa\s*raiz|benchmark|algorithm|algoritmo|concurrency|concorr[eê]ncia|"
    r"security\s*audit|auditoria|kubernetes|terraform|migration|migra[çc][aã]o|"
    r"design\s+pattern|microservi[çc]os|state\s+machine|compiler|parser|async\s*io"
    r")\b",
    re.IGNORECASE,
)

_INTERMEDIATE_RE = re.compile(
    r"\b("
    r"implement(?:ar)?|create\s+a\s+script|escreva\s+um\s+script|python|typescript|javascript|"
    r"rust|golang|bash|sql|query|regex|unit\s*test|pytest|compare|comparar|analis[ae]|"
    r"analyze|research|pesquis[ae]|document(?:a[çc][aã]o)?|review|revis[aã]o|"
    r"explain\s+how\s+this\s+code|explique\s+este\s+c[oó]digo|api\s+endpoint|dockerfile"
    r")\b",
    re.IGNORECASE,
)

_SIMPLE_RE = re.compile(
    r"\b("
    r"translat(?:e|ion)|traduz(?:a|ir)|tradu[çc][aã]o|summarize|resum(?:a|o)|"
    r"tldr|define|defina|what\s+is|o\s+que\s+[eé]|oi|ol[aá]|hello|hi|bom\s+dia|"
    r"boa\s+tarde|boa\s+noite|corrija\s+ortografia|fix\s+grammar|sin[oô]nimo"
    r")\b",
    re.IGNORECASE,
)


def _extract_text_and_vision(content: Any) -> tuple[str, bool]:
    """Extract plain text from string or OpenAI multimodal content array."""
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        parts: list[str] = []
        has_image = False
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif itype in {"image_url", "input_image"}:
                has_image = True
        return "\n".join(parts), has_image
    return "", False


def _estimate_tokens(payload: dict[str, Any]) -> int:
    """Fast character-based input token estimate (~3.6 chars/token + tool schemas)."""
    total_chars = 0
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        text, _ = _extract_text_and_vision(msg.get("content"))
        total_chars += len(text) + 24
        if msg.get("tool_calls"):
            total_chars += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    if payload.get("tools"):
        total_chars += len(json.dumps(payload["tools"], ensure_ascii=False))
    return max(1, total_chars // 3)


def classify_request(payload: dict[str, Any], cfg: ClassifierConfig) -> ClassificationResult:
    """Classify a chat completion request into simple, intermediate, or complex."""
    virtual_model = str(payload.get("model") or "router/auto").strip()
    messages = payload.get("messages") or []
    requires_tools = bool(payload.get("tools"))
    requires_json_schema = bool(payload.get("response_format"))
    requires_vision = False
    is_auxiliary = virtual_model == "router/auxiliary"

    # Collect latest user message and inspect recent tool-call loop context
    latest_user_text = ""
    recent_tool_turns = 0
    total_user_chars = 0

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        text, has_img = _extract_text_and_vision(msg.get("content"))
        if has_img:
            requires_vision = True
        if role == "user":
            latest_user_text = text
            total_user_chars += len(text)

    # Check trailing messages after the latest user message for active tool-call loops
    last_user_idx = -1
    for idx, msg in enumerate(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            last_user_idx = idx

    if last_user_idx >= 0:
        for msg in messages[last_user_idx + 1 :]:
            if isinstance(msg, dict) and (msg.get("role") == "tool" or msg.get("tool_calls")):
                recent_tool_turns += 1

    in_tool_loop = recent_tool_turns > 0
    est_tokens = _estimate_tokens(payload)
    reasons: list[str] = []

    # Explicit tier override via virtual model alias
    if virtual_model == "router/simple":
        return ClassificationResult(
            tier=ComplexityTier.SIMPLE,
            reasons=["explicit_virtual_model:router/simple"],
            estimated_input_tokens=est_tokens,
            requires_tools=requires_tools,
            requires_vision=requires_vision,
            requires_json_schema=requires_json_schema,
            in_tool_loop=in_tool_loop,
            is_auxiliary=False,
        )
    if virtual_model == "router/intermediate":
        return ClassificationResult(
            tier=ComplexityTier.INTERMEDIATE,
            reasons=["explicit_virtual_model:router/intermediate"],
            estimated_input_tokens=est_tokens,
            requires_tools=requires_tools,
            requires_vision=requires_vision,
            requires_json_schema=requires_json_schema,
            in_tool_loop=in_tool_loop,
            is_auxiliary=False,
        )
    if virtual_model == "router/complex":
        return ClassificationResult(
            tier=ComplexityTier.COMPLEX,
            reasons=["explicit_virtual_model:router/complex"],
            estimated_input_tokens=est_tokens,
            requires_tools=requires_tools,
            requires_vision=requires_vision,
            requires_json_schema=requires_json_schema,
            in_tool_loop=in_tool_loop,
            is_auxiliary=False,
        )
    if is_auxiliary:
        return ClassificationResult(
            tier=ComplexityTier.SIMPLE,
            reasons=["auxiliary_background_task"],
            estimated_input_tokens=est_tokens,
            requires_tools=requires_tools,
            requires_vision=requires_vision,
            requires_json_schema=requires_json_schema,
            in_tool_loop=False,
            is_auxiliary=True,
        )

    # Score complexity on latest user prompt + structural signals
    text = latest_user_text.strip()
    char_count = len(text)
    word_count = len(text.split())
    code_blocks = text.count("```") // 2
    complex_hits = len(_COMPLEX_RE.findall(text))
    intermediate_hits = len(_INTERMEDIATE_RE.findall(text))
    simple_hits = len(_SIMPLE_RE.findall(text))

    complexity_score = 0

    if complex_hits >= 1:
        complexity_score += 2 + min(2, complex_hits - 1)
        reasons.append(f"complex_keywords:{complex_hits}")
    if code_blocks >= 1:
        complexity_score += 2
        reasons.append(f"code_blocks:{code_blocks}")
    if char_count >= cfg.complex_min_chars:
        complexity_score += 2
        reasons.append(f"long_prompt:{char_count}_chars")
    elif char_count > cfg.simple_max_chars:
        complexity_score += 1
        reasons.append(f"medium_prompt:{char_count}_chars")

    if intermediate_hits >= 1:
        complexity_score += 1
        reasons.append(f"intermediate_keywords:{intermediate_hits}")

    if in_tool_loop:
        # Keep agentic tool-use sessions from downgrading mid-execution
        complexity_score = max(complexity_score, 2)
        reasons.append(f"active_tool_loop:{recent_tool_turns}_steps")

    if requires_tools and complexity_score == 0 and char_count > cfg.simple_max_chars:
        complexity_score += 1
        reasons.append("tools_enabled_medium_prompt")

    if simple_hits >= 1 and complex_hits == 0 and code_blocks == 0 and not in_tool_loop:
        if char_count <= cfg.simple_max_chars and word_count <= cfg.simple_max_words:
            complexity_score = 0
            reasons.append("simple_intent_short_prompt")

    # Em sessões agenticas a última mensagem e apenas um pretenso; o custo
    # real esta no contexto total e na profundidade do loop de tools.
    if est_tokens >= cfg.complex_min_context_tokens or recent_tool_turns >= cfg.complex_min_tool_turns:
        complexity_score = max(complexity_score, 3)
        if est_tokens >= cfg.complex_min_context_tokens:
            reasons.append(f"complex_context:{est_tokens}_tokens")
        if recent_tool_turns >= cfg.complex_min_tool_turns:
            reasons.append(f"complex_tool_loop:{recent_tool_turns}_events")
    elif est_tokens >= cfg.intermediate_min_context_tokens:
        complexity_score = max(complexity_score, 2)
        reasons.append(f"long_context:{est_tokens}_tokens")

    if complexity_score >= 3:
        tier = ComplexityTier.COMPLEX
    elif complexity_score >= 1:
        tier = ComplexityTier.INTERMEDIATE
    else:
        tier = ComplexityTier.SIMPLE
        if not reasons:
            reasons.append(f"short_direct_prompt:{word_count}_words")

    return ClassificationResult(
        tier=tier,
        reasons=reasons,
        estimated_input_tokens=est_tokens,
        requires_tools=requires_tools,
        requires_vision=requires_vision,
        requires_json_schema=requires_json_schema,
        in_tool_loop=in_tool_loop,
        is_auxiliary=False,
    )
