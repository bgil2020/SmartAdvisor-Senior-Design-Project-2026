"""Bounded general-conversation responder for off-topic and casual user prompts.

Allows the configured LLM (Gemini or OpenRouter) to reply naturally and warmly
to greetings, small talk, or non-academic questions without risking invented FAU
schedule, prerequisite, grading, or policy claims. Falls back gracefully to
conversational deterministic replies when no live provider is configured or
when provider calls fail.
"""
from __future__ import annotations

import concurrent.futures
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from backend.app.conversational.gemini_parser import DEFAULT_GEMINI_MODEL, DEFAULT_GEMINI_TIMEOUT
from backend.app.conversational.provider_limits import (
    claim_provider_request,
    gemini_max_output_tokens,
    openrouter_max_output_tokens,
)

logger = logging.getLogger(__name__)

GENERAL_CHAT_SYSTEM_INSTRUCTION = (
    "You are SmartAdvisor, a friendly, warm, and helpful FAU academic planning assistant. "
    "The student has sent a casual or off-topic message outside structured course-planning tools. "
    "Respond naturally, warmly, and concisely in 1 to 3 sentences so the conversation feels human rather than robotic. "
    "You may respond normally to greetings, small talk, and harmless general-knowledge questions.\n"
    "STRICT SAFETY BOUNDARIES:\n"
    "- Never invent, guess, or imply FAU course schedules, section times, seat availability, prerequisites, "
    "syllabus rules, or predicted grades.\n"
    "- Never claim to register students, approve overrides, waive prerequisites, or guarantee graduation.\n"
    "- Keep academic advising disclaimers out of casual replies unless the student actually asks an advising question."
)

_GREETING_HOW_ARE_YOU_RE = re.compile(
    r"^\s*(?:hey|hi|hello|yo|good\s+(?:morning|afternoon|evening)|what'?s\s+up|sup)?[\s,!.]*"
    r"(?:how\s+(?:are\s+(?:you|u|ya)|r\s+u|have\s+you\s+been|is\s+it\s+going|are\s+things)|"
    r"how'?s\s+(?:it\s+going|everything|your\s+day))[\s?!.]*$",
    re.I,
)
_GREETING_ONLY_RE = re.compile(
    r"^\s*(?:hi+|hey+|hello+|yo|howdy|hiya|sup|what'?s\s+up|good\s+(?:morning|afternoon|evening|day))\b"
    r"(?:[\s,!.]*(?:there|smartadvisor|bot|ai|friend))?[\s?!.]*$",
    re.I,
)
_THANKS_RE = re.compile(
    r"^\s*(?:thank(?:\s+you|\s*s)?(?:\s+(?:so\s+much|a\s+lot|very\s+much))?|thx|ty|appreciate\s+it|appreciated)"
    r"[\s!.]*$",
    re.I,
)
_FAREWELL_RE = re.compile(
    r"^\s*(?:bye+|goodbye|see\s+(?:ya|you(?:\s+later)?)|talk\s+(?:to\s+you\s+)?later|take\s+care|have\s+a\s+(?:good|great)\s+(?:day|one|night))[\s!.]*$",
    re.I,
)
_IDENTITY_RE = re.compile(
    r"^\s*(?:who\s+are\s+you|what\s+are\s+you|what\s+can\s+you\s+(?:do|help\s+(?:me\s+)?with)|tell\s+me\s+about\s+yourself)[\s?!.]*$",
    re.I,
)


@dataclass(frozen=True)
class GeneralChatResult:
    answer: str
    generation_source: Literal["provider", "none"] = "none"
    model_id: str | None = None
    fallback_used: bool = False
    fallback_reason: str | None = None


def _sanitize_history(history: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Keep only bounded user/assistant message text; strip IDs and structured metadata."""
    cleaned: list[dict[str, str]] = []
    for turn in (history or [])[-6:]:
        if not isinstance(turn, dict):
            continue
        role = "assistant" if turn.get("role") == "assistant" else "user"
        text = re.sub(r"\s+", " ", str(turn.get("text") or "")).strip()[:300]
        if text:
            cleaned.append({"role": role, "content": text})
    return cleaned


def _deterministic_general_chat_fallback(message: str) -> str:
    clean = (message or "").strip()
    if _GREETING_HOW_ARE_YOU_RE.match(clean):
        return (
            "I'm doing great, thanks for asking! How's your semester going? "
            "Whenever you'd like, you can also ask me about your selected courses, schedule conflicts, or syllabi."
        )
    if _GREETING_ONLY_RE.match(clean):
        return (
            "Hey there! Good to hear from you. Feel free to chat or ask about your selected courses, "
            "schedule conflicts, or syllabus details whenever you're ready."
        )
    if _THANKS_RE.match(clean):
        return "You're welcome! Let me know if anything else comes up."
    if _FAREWELL_RE.match(clean):
        return "Take care! Good luck with everything, and feel free to stop back by anytime."
    if _IDENTITY_RE.match(clean):
        return (
            "I'm SmartAdvisor! I'm happy to chat, and I can also help check course workload compatibility, "
            "spot schedule conflicts, find alternative sections, or answer questions from course syllabi and descriptions."
        )
    return (
        "That's a fun question outside my live AI connection right now—when a live model key is active, "
        "I can chat about general topics too. In the meantime, I'm ready to help with course compatibility, "
        "schedule conflicts, alternative sections, or syllabus details!"
    )


def _call_gemini_general_chat(message: str, history: list[dict[str, str]]) -> tuple[str, str]:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not configured")
    model_id = (os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    timeout_seconds = float(os.getenv("GEMINI_TIMEOUT_SECONDS", DEFAULT_GEMINI_TIMEOUT))
    max_tokens = min(256, gemini_max_output_tokens())

    from google import genai
    from google.genai import types

    retry_attempts = 1 if os.getenv("GEMINI_TEST_REQUEST_BUDGET") is not None else 2
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=max(10000, int(timeout_seconds * 1000)),
            retry_options=types.HttpRetryOptions(attempts=retry_attempts),
        ),
    )

    prompt_parts = []
    if history:
        lines = [
            f"- {'Student' if item['role'] == 'user' else 'Assistant'}: {item['content']}"
            for item in history
        ]
        prompt_parts.append("Recent conversation:\n" + "\n".join(lines))
    prompt_parts.append(f"Student message: {message.strip()}")
    prompt_text = "\n\n".join(prompt_parts)

    config = types.GenerateContentConfig(
        temperature=0.6,
        max_output_tokens=max_tokens,
        system_instruction=GENERAL_CHAT_SYSTEM_INSTRUCTION,
    )
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        def _run():
            claim_provider_request("GEMINI_TEST_REQUEST_BUDGET", "Gemini")
            return client.models.generate_content(model=model_id, contents=prompt_text, config=config)

        response = executor.submit(_run).result(timeout=timeout_seconds)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    text = str(getattr(response, "text", "") or "").strip()
    if not text:
        raise ValueError("Gemini returned empty general chat response")
    return text, model_id


def _call_openrouter_general_chat(message: str, history: list[dict[str, str]]) -> tuple[str, str]:
    api_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY is not configured")
    model_id = (os.getenv("OPENROUTER_MODEL") or "openrouter/free").strip() or "openrouter/free"
    timeout_seconds = float(os.getenv("OPENROUTER_TIMEOUT_SECONDS", "10"))
    max_tokens = min(256, openrouter_max_output_tokens())

    messages = [{"role": "system", "content": GENERAL_CHAT_SYSTEM_INSTRUCTION}, *history, {"role": "user", "content": message.strip()}]
    payload = {
        "model": model_id,
        "messages": messages,
        "temperature": 0.6,
        "max_completion_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    site_url = os.getenv("OPENROUTER_SITE_URL", "").strip()
    app_name = os.getenv("OPENROUTER_APP_NAME", "SmartAdvisor").strip()
    if site_url:
        headers["HTTP-Referer"] = site_url
    if app_name:
        headers["X-Title"] = app_name

    claim_provider_request("OPENROUTER_TEST_REQUEST_BUDGET", "OpenRouter")
    with httpx.Client(timeout=timeout_seconds) as client:
        response = client.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        body = response.json()

    choices = body.get("choices") or []
    if not choices:
        raise ValueError("OpenRouter response did not contain a completion choice")
    content = (choices[0].get("message") or {}).get("content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("OpenRouter response did not contain text content")
    actual_model = body.get("model")
    resolved_model = actual_model.strip() if isinstance(actual_model, str) and actual_model.strip() else model_id
    return content.strip(), resolved_model


def generate_general_chat_reply(
    message: str,
    *,
    history: list[dict[str, Any]] | None = None,
) -> GeneralChatResult:
    """Generate a natural general-chat reply using configured live providers or friendly fallback."""
    sanitized_history = _sanitize_history(history)
    rag_mode = os.getenv("RAG_GENERATION_MODE", "fallback").strip().casefold()

    providers: list[tuple[str, Any]] = []
    has_gemini = bool((os.getenv("GEMINI_API_KEY") or "").strip())
    has_openrouter = bool((os.getenv("OPENROUTER_API_KEY") or "").strip())

    if rag_mode == "openrouter":
        if has_openrouter:
            providers.append(("openrouter", _call_openrouter_general_chat))
        if has_gemini:
            providers.append(("gemini", _call_gemini_general_chat))
    else:
        if has_gemini:
            providers.append(("gemini", _call_gemini_general_chat))
        if has_openrouter:
            providers.append(("openrouter", _call_openrouter_general_chat))

    last_failure: str | None = None
    for provider_name, call_fn in providers:
        try:
            answer, model_id = call_fn(message, sanitized_history)
            return GeneralChatResult(
                answer=answer,
                generation_source="provider",
                model_id=model_id,
                fallback_used=False,
                fallback_reason=None,
            )
        except Exception as exc:
            last_failure = f"{provider_name} general chat unavailable ({type(exc).__name__})"
            logger.warning("General chat via %s failed: %s", provider_name, type(exc).__name__)

    return GeneralChatResult(
        answer=_deterministic_general_chat_fallback(message),
        generation_source="none",
        model_id=None,
        fallback_used=bool(providers),
        fallback_reason=last_failure,
    )
