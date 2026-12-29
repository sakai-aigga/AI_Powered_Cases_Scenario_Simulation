"""Chat Service Layer retrieving all provider settings directly from PostgreSQL
(Admin LLM Configurations & LLM Providers: Local llama.cpp, Gemini, and Groq).
"""

import json
import re
import time
import uuid
import requests
from app.models import db, LLMConfiguration, LLMProvider, LLMTokenUsage

# Safe character budget for a 4,096-token (4.1K) context window (~4 chars/token)
# Reserves ~2,000 tokens for prompt + history and ~1,024 tokens for completion.
MAX_PROMPT_CHARS = 7500


class ChatServiceError(Exception):
    """Plain-language error raised when an LLM provider call fails."""


def _strip_thinking_tags(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def build_bounded_chat_messages(
    scenario_title: str,
    scenario_description: str,
    state_name: str,
    persona_prompt: str,
    history_messages: list,
    max_history_chars: int = MAX_PROMPT_CHARS,
) -> list:
    """Builds a context-bounded OpenAI-format message list safe for a 4.1K token window."""
    system_parts = [
        f"You are roleplaying as a character in the case study '{scenario_title}'.",
        "The user is acting as a consultant advising you. Stay in your assigned role from the scenario.",
    ]
    if scenario_description:
        system_parts.append(f"Case Overview: {scenario_description[:500]}")
    if state_name:
        system_parts.append(f"Current Stage: {state_name}")
    if persona_prompt:
        system_parts.append(f"Persona Instructions: {persona_prompt[:800]}")
    system_parts.append(
        "Stay strictly in character. Reply like a real person in 1 to 3 short, natural sentences "
        "using simple, clear English that is easy for a Nepali audience to understand. "
        "Keep the tone warm, respectful, and relatable to Nepal's community and workplace realities "
        "(avoid heavy idioms or Western-only jargon). Do not list out options, choices, or intents—"
        "just react naturally to what the consultant said. Do not recite scores, numbers, or statistics."
    )

    system_content = "\n".join(system_parts)
    messages = [{"role": "system", "content": system_content}]

    budget = max(1000, max_history_chars - len(system_content))
    selected = []
    used_chars = 0
    for msg in reversed(history_messages):
        content = (msg.content or "").strip()
        if not content:
            continue
        role = "user" if msg.sender == "student" else "assistant"
        if used_chars + len(content) > budget and selected:
            break
        selected.append({"role": role, "content": content[:2000]})
        used_chars += len(content)

    messages.extend(reversed(selected))
    return messages


def _to_uuid(val):
    if val is None or isinstance(val, uuid.UUID):
        return val
    try:
        return uuid.UUID(str(val))
    except (ValueError, TypeError):
        return None


def record_token_usage(
    provider: str,
    model: str,
    operation: str = "chat_reply",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    latency_ms: int = 0,
    status: str = "success",
    error_message: str = None,
    session_id=None,
    user_id=None,
):
    """Persists an LLM API token usage record without breaking the caller on DB errors."""
    try:
        entry = LLMTokenUsage(
            provider=(provider or "unknown")[:50],
            model=(model or "unknown")[:100],
            operation=(operation or "chat_reply")[:50],
            prompt_tokens=max(0, int(prompt_tokens or 0)),
            completion_tokens=max(0, int(completion_tokens or 0)),
            total_tokens=max(0, int(total_tokens or 0)),
            latency_ms=max(0, int(latency_ms or 0)),
            status=(status or "success")[:20],
            error_message=(error_message[:255] if error_message else None),
            session_id=_to_uuid(session_id),
            user_id=_to_uuid(user_id),
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass


def call_llama_cpp(endpoint: str, model: str, messages: list, temperature: float, max_tokens: int, usage_out: dict = None):
    """Calls local llama.cpp OpenAI-compatible /v1/chat/completions endpoint configured in DB."""
    if not endpoint or not model:
        raise ChatServiceError("Local llama.cpp endpoint or model is not configured in Admin LLM settings.")

    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_tokens": int(min(max_tokens, 1024)),
        "chat_template_kwargs": {"enable_thinking": False},
    }
    t0 = time.perf_counter()
    try:
        resp = requests.post(endpoint, json=payload, timeout=60)
    except requests.RequestException as exc:
        raise ChatServiceError(f"Could not connect to local llama.cpp server at {endpoint}: {exc}")

    latency_ms = int((time.perf_counter() - t0) * 1000)
    if resp.status_code != 200:
        raise ChatServiceError(f"llama.cpp returned status {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise ChatServiceError("llama.cpp returned an empty response.")

    msg_obj = choices[0].get("message", {})
    text = _strip_thinking_tags(msg_obj.get("content") or "")
    if not text:
        raise ChatServiceError("llama.cpp returned empty content.")

    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    if usage_out is not None:
        usage_out.update({
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": tokens,
            "model": model,
        })
    return text, tokens, "llamacpp", latency_ms


def _normalize_gemini_model(model: str) -> str:
    m = (model or "").strip()
    if not m or m.lower() == "gemini":
        return "gemini-flash-latest"
    return m


def call_gemini(api_key: str, model: str, messages: list, temperature: float, max_tokens: int, json_mode: bool = False, usage_out: dict = None):
    system_text = "\n".join(m["content"] for m in messages if m["role"] == "system")
    contents = []
    for m in messages:
        if m["role"] == "system":
            continue
        role = "user" if m["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": m["content"]}]})

    model_id = _normalize_gemini_model(model)
    gen_cfg = {
        "temperature": float(temperature),
        "maxOutputTokens": int(max_tokens),
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    payload = {
        "contents": contents,
        "generationConfig": gen_cfg,
    }
    if system_text:
        payload["systemInstruction"] = {"parts": [{"text": system_text}]}

    t0 = time.perf_counter()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}"
    resp = requests.post(url, json=payload, timeout=45)
    if resp.status_code == 404 and model_id != "gemini-flash-latest":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={api_key}"
        resp = requests.post(url, json=payload, timeout=45)

    latency_ms = int((time.perf_counter() - t0) * 1000)
    if resp.status_code != 200:
        raise ChatServiceError(f"Gemini API returned status {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise ChatServiceError("Gemini API returned an empty response.")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts).strip()
    usage = data.get("usageMetadata") or {}
    prompt_tokens = int(usage.get("promptTokenCount") or 0)
    completion_tokens = int(usage.get("candidatesTokenCount") or 0)
    tokens = int(usage.get("totalTokenCount") or (prompt_tokens + completion_tokens))
    if usage_out is not None:
        usage_out.update({
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": tokens,
            "model": model_id,
        })
    return text, tokens, "gemini", latency_ms


def call_groq(api_key: str, model: str, messages: list, temperature: float, max_tokens: int, usage_out: dict = None):
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    t0 = time.perf_counter()
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    if resp.status_code != 200:
        raise ChatServiceError(f"Groq API returned status {resp.status_code}: {resp.text[:200]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise ChatServiceError("Groq API returned an empty response.")
    text = choices[0].get("message", {}).get("content", "").strip()
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    if usage_out is not None:
        usage_out.update({
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": tokens,
            "model": model,
        })
    return text, tokens, "groq", latency_ms


def generate_chat_completion(
    messages: list,
    temperature_override=None,
    max_tokens_override=None,
    operation: str = "chat_reply",
    session_id=None,
    user_id=None,
):
    """Routes chat completion strictly using Admin LLM settings from PostgreSQL.

    Returns: (reply_text, tokens_used, provider_used, latency_ms, error_message)
    """
    cfg = LLMConfiguration.query.first()
    if not cfg:
        return None, 0, None, 0, "LLM configuration is missing. Ask an administrator to configure LLM settings."

    temp = float(temperature_override) if temperature_override is not None else float(cfg.temperature or 0.7)
    max_tok = int(max_tokens_override) if max_tokens_override is not None else int(cfg.max_tokens or 1024)

    order = [cfg.active_provider]
    if cfg.fallback_enabled and cfg.fallback_provider and cfg.fallback_provider != cfg.active_provider:
        order.append(cfg.fallback_provider)

    errors = []
    for provider in order:
        model_used = ""
        usage_out = {}
        try:
            if provider == "llamacpp":
                row = LLMProvider.query.filter_by(provider_name="llamacpp", is_active=True).first()
                if not row:
                    errors.append("Local llama.cpp provider is not configured in Admin LLM settings.")
                    continue
                endpoint = (row.config or {}).get("endpoint_url", "").strip()
                model_used = (row.model_identifier or "").strip()
                res = call_llama_cpp(endpoint, model_used, messages, temp, max_tok, usage_out=usage_out)
                record_token_usage(
                    provider="llamacpp",
                    model=usage_out.get("model", model_used),
                    operation=operation,
                    prompt_tokens=usage_out.get("prompt_tokens", 0),
                    completion_tokens=usage_out.get("completion_tokens", 0),
                    total_tokens=usage_out.get("total_tokens", res[1]),
                    latency_ms=res[3],
                    status="success",
                    session_id=session_id,
                    user_id=user_id,
                )
                return (*res, None)

            if provider == "gemini":
                key = (cfg.gemini_api_key or "").strip()
                model_used = _normalize_gemini_model(cfg.gemini_model)
                if not key:
                    errors.append("Gemini API key is not configured.")
                    continue
                res = call_gemini(key, cfg.gemini_model, messages, temp, max_tok, usage_out=usage_out)
                record_token_usage(
                    provider="gemini",
                    model=usage_out.get("model", model_used),
                    operation=operation,
                    prompt_tokens=usage_out.get("prompt_tokens", 0),
                    completion_tokens=usage_out.get("completion_tokens", 0),
                    total_tokens=usage_out.get("total_tokens", res[1]),
                    latency_ms=res[3],
                    status="success",
                    session_id=session_id,
                    user_id=user_id,
                )
                return (*res, None)

            if provider == "groq":
                key = (cfg.groq_api_key or "").strip()
                model_used = (cfg.groq_model or "").strip()
                if not key:
                    errors.append("Groq API key is not configured.")
                    continue
                res = call_groq(key, cfg.groq_model, messages, temp, max_tok, usage_out=usage_out)
                record_token_usage(
                    provider="groq",
                    model=usage_out.get("model", model_used),
                    operation=operation,
                    prompt_tokens=usage_out.get("prompt_tokens", 0),
                    completion_tokens=usage_out.get("completion_tokens", 0),
                    total_tokens=usage_out.get("total_tokens", res[1]),
                    latency_ms=res[3],
                    status="success",
                    session_id=session_id,
                    user_id=user_id,
                )
                return (*res, None)
        except Exception as exc:
            record_token_usage(
                provider=provider,
                model=model_used or provider,
                operation=operation,
                status="error",
                error_message=str(exc),
                session_id=session_id,
                user_id=user_id,
            )
            errors.append(str(exc))

    return None, 0, None, 0, " ".join(errors) or "No configured LLM provider succeeded."


def suggest_scenario_structure(title: str, description: str, material_text: str = "", user_id=None):
    """Uses the Admin-configured Gemini API key from PostgreSQL to suggest
    Case Factors, Story Stages, Decision Paths, and Grading Criteria from title & description.
    """
    cfg = LLMConfiguration.query.first()
    if not cfg or not (cfg.gemini_api_key or "").strip():
        raise ChatServiceError("Gemini API key is not configured in Admin LLM settings.")

    system_prompt = (
        "You are an educational case-study designer. Based on the instructor's case title and description "
        "(and optional case material), suggest a clean, concise roleplay simulation structure "
        "written in simple, clear English that is easy for Nepali students and relatable to Nepal's community context.\n"
        "Return ONLY valid JSON with these exact 4 keys:\n"
        "1. 'variables': list of 2-3 objects {var_name (plain readable name, <=35 chars), default_value (number), min_value (number), max_value (number)}\n"
        "2. 'states': list of 3 objects {name, state_type ('initial'|'intermediate'|'terminal'), order_index (int starting at 0), persona_prompt (concise 1-2 sentence directive)}\n"
        "   (Must have 1 'initial', 1 'intermediate', and 1 'terminal' state.)\n"
        "3. 'transitions': list of 2-4 objects {from_state (exact state name), to_state (exact state name), trigger_rule (short plain-English choice), variable_mutations (dict mapping 1 variable name to a numeric delta like {\"Trust\": 15})}\n"
        "4. 'rubric_criteria': list of objects matching the variables {name, weight (decimals summing strictly to 1.0), var_name (must match a variable), criteria_type ('benefit'|'cost')}\n"
    )

    user_parts = [
        f"Case Title: {title.strip()}",
        f"Case Description / Brief: {description.strip()}",
    ]
    if material_text:
        user_parts.append(f"Uploaded Case Material Excerpt:\n{material_text.strip()[:5000]}")

    usage_out = {}
    model_used = _normalize_gemini_model(cfg.gemini_model)
    try:
        raw_text, tokens, _, latency_ms = call_gemini(
            api_key=cfg.gemini_api_key.strip(),
            model=cfg.gemini_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            temperature=0.4,
            max_tokens=4096,
            json_mode=True,
            usage_out=usage_out,
        )
    except Exception as exc:
        record_token_usage(
            provider="gemini",
            model=model_used,
            operation="scenario_suggestion",
            status="error",
            error_message=str(exc),
            user_id=user_id,
        )
        raise

    record_token_usage(
        provider="gemini",
        model=usage_out.get("model", model_used),
        operation="scenario_suggestion",
        prompt_tokens=usage_out.get("prompt_tokens", 0),
        completion_tokens=usage_out.get("completion_tokens", 0),
        total_tokens=usage_out.get("total_tokens", tokens),
        latency_ms=latency_ms,
        status="success",
        user_id=user_id,
    )

    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw_text, re.DOTALL)
    candidate = fenced.group(1) if fenced else raw_text
    if not candidate.strip().startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]

    draft = json.loads(candidate)
    return {
        "draft": draft,
        "provider_used": "gemini",
        "tokens_used": tokens,
        "latency_ms": latency_ms,
    }
