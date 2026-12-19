"""Chat Service Layer retrieving all provider settings directly from PostgreSQL
(Admin LLM Configurations & LLM Providers: Local llama.cpp, Gemini, and Groq).
"""

import json
import re
import time
import requests
from app.models import LLMConfiguration, LLMProvider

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
    ]
    if scenario_description:
        system_parts.append(f"Case Overview: {scenario_description[:500]}")
    if state_name:
        system_parts.append(f"Current Stage: {state_name}")
    if persona_prompt:
        system_parts.append(f"Persona Instructions: {persona_prompt[:800]}")
    system_parts.append("Stay strictly in character and reply concisely in 2 to 4 sentences.")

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


def call_llama_cpp(endpoint: str, model: str, messages: list, temperature: float, max_tokens: int):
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

    tokens = int(data.get("usage", {}).get("total_tokens", 0))
    return text, tokens, "llamacpp", latency_ms


def _normalize_gemini_model(model: str) -> str:
    m = (model or "").strip()
    if not m or m.lower() == "gemini":
        return "gemini-flash-latest"
    return m


def call_gemini(api_key: str, model: str, messages: list, temperature: float, max_tokens: int, json_mode: bool = False):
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
    tokens = int(data.get("usageMetadata", {}).get("totalTokenCount", 0))
    return text, tokens, "gemini", latency_ms


def call_groq(api_key: str, model: str, messages: list, temperature: float, max_tokens: int):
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
    tokens = int(data.get("usage", {}).get("total_tokens", 0))
    return text, tokens, "groq", latency_ms


def generate_chat_completion(messages: list, temperature_override=None, max_tokens_override=None):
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
        try:
            if provider == "llamacpp":
                row = LLMProvider.query.filter_by(provider_name="llamacpp", is_active=True).first()
                if not row:
                    errors.append("Local llama.cpp provider is not configured in Admin LLM settings.")
                    continue
                endpoint = (row.config or {}).get("endpoint_url", "").strip()
                model_id = (row.model_identifier or "").strip()
                return (*call_llama_cpp(endpoint, model_id, messages, temp, max_tok), None)

            if provider == "gemini":
                key = (cfg.gemini_api_key or "").strip()
                if not key:
                    errors.append("Gemini API key is not configured.")
                    continue
                return (*call_gemini(key, cfg.gemini_model, messages, temp, max_tok), None)

            if provider == "groq":
                key = (cfg.groq_api_key or "").strip()
                if not key:
                    errors.append("Groq API key is not configured.")
                    continue
                return (*call_groq(key, cfg.groq_model, messages, temp, max_tok), None)
        except Exception as exc:
            errors.append(str(exc))

    return None, 0, None, 0, " ".join(errors) or "No configured LLM provider succeeded."


def suggest_scenario_structure(title: str, description: str, material_text: str = ""):
    """Uses the Admin-configured Gemini API key from PostgreSQL to suggest
    Case Factors, Story Stages, Decision Paths, and Grading Criteria from title & description.
    """
    cfg = LLMConfiguration.query.first()
    if not cfg or not (cfg.gemini_api_key or "").strip():
        raise ChatServiceError("Gemini API key is not configured in Admin LLM settings.")

    system_prompt = (
        "You are an educational case-study designer. Based on the instructor's case title and description "
        "(and optional case material), suggest a clean, concise roleplay simulation structure.\n"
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
