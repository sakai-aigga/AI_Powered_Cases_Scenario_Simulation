"""Finite State Machine (FSM) Engine for Deterministic Scenario Flow (pp.txt §4.5.1).

M = (S, Sigma, delta, S0, F)
Tracks current state and hidden session variables (ready for SAW scoring later,
while leaving SAW calculation skipped for now).
"""

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from app.models import (
    db,
    Scenario,
    State,
    Transition,
    SimulationSession,
    SessionVariable,
    ChatMessage,
)
from app.services.chat_service import build_bounded_chat_messages, generate_chat_completion

CONFIDENCE_THRESHOLD = 0.55


def extract_persona_label(state) -> str:
    """Derives short role label from the scenario state's persona_prompt or name."""
    if not state:
        return "Roleplay Partner"
    prompt = (getattr(state, "persona_prompt", None) or "").strip()
    if prompt:
        # Match common authoring patterns like "You are a/an/the <Role>...", "Act as <Role>..."
        m = re.search(
            r"\b(?:you\s+are|act\s+as|roleplay\s+as|play\s+the\s+role\s+of|respond\s+as)\s+(?:a|an|the)?\s*([^.,;:\n]+)",
            prompt,
            flags=re.IGNORECASE,
        )
        if m:
            role = m.group(1).strip()
            # Stop before trailing clause words
            role = re.split(
                r"\s+(?:who|that|in|at|facing|dealing|handling|trying|responsible|concerned|worried|managing|working|with|from|during|under|about|because|after|before)\b",
                role,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip(" -–—")
            if 2 <= len(role) <= 45:
                return role if role.isupper() else role.title()
    state_name = (getattr(state, "name", None) or "").strip()
    return state_name[:45] if state_name else "Roleplay Partner"


def _extract_json_object(raw_text: str):
    if not raw_text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw_text, re.DOTALL)
    candidate = fenced.group(1) if fenced else raw_text
    if not candidate.strip().startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]
    return json.loads(candidate)


def _classify_student_intent(student_message: str, allowed_intents: list, session_id=None, user_id=None):
    """Classifies student message against the closed transition alphabet, Sigma.

    Receives the student message and allowed intent labels.
    """
    if not allowed_intents:
        return {"intent": None, "confidence": 0.0}

    system_prompt = (
        "You are a strict intent classifier. Given a student message and a closed list of intent labels, "
        "pick the single best matching label and a confidence score from 0.0 to 1.0.\n"
        'Return ONLY valid JSON: {"intent": "<label>", "confidence": <float>}.\n'
        "If the message is ambiguous or does not match any label, return confidence below 0.5."
    )
    user_prompt = (
        f"Allowed Intent Labels: {json.dumps(allowed_intents)}\n"
        f"Student Message: {student_message}"
    )

    raw_reply, _, _, _, err = generate_chat_completion(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature_override=0.1,
        max_tokens_override=100,
        operation="intent_classification",
        session_id=session_id,
        user_id=user_id,
    )

    if not err and raw_reply:
        try:
            parsed = _extract_json_object(raw_reply)
            intent = parsed.get("intent")
            conf = float(parsed.get("confidence", 0.0))
            if intent in allowed_intents:
                return {"intent": intent, "confidence": max(0.0, min(1.0, conf))}
        except Exception:
            pass

    msg_lower = student_message.lower()
    best_intent = None
    best_score = 0.0
    for label in allowed_intents:
        words = [w for w in re.split(r"[_\-\s]+", label.lower()) if len(w) > 2]
        if not words:
            continue
        hits = sum(1 for w in words if w in msg_lower)
        score = hits / len(words)
        if score > best_score:
            best_score = score
            best_intent = label

    if best_intent and best_score >= 0.4:
        return {"intent": best_intent, "confidence": 0.70}

    return {"intent": None, "confidence": 0.25}


def _apply_variable_mutations(session_id, mutations: dict):
    """Updates hidden session_variables clamped within [min_value, max_value]."""
    if not mutations or not isinstance(mutations, dict):
        return

    session_vars = SessionVariable.query.filter_by(session_id=session_id).all()
    by_name = {sv.variable.var_name.lower(): sv for sv in session_vars if sv.variable}

    for key, delta in mutations.items():
        sv = by_name.get(str(key).strip().lower())
        if not sv:
            continue
        try:
            delta_val = float(str(delta).replace("+", ""))
        except (ValueError, TypeError):
            continue

        new_val = float(sv.current_value) + delta_val
        min_v = float(sv.variable.min_value)
        max_v = float(sv.variable.max_value)
        clamped = max(min_v, min(max_v, new_val))
        sv.current_value = Decimal(f"{clamped:.2f}")


def _build_var_narrative_context(session_id) -> str:
    """Returns qualitative mood/situation cues and less of numbers and stats"""
    session_vars = SessionVariable.query.filter_by(session_id=session_id).all()
    if not session_vars:
        return ""
    parts = []
    for sv in session_vars:
        if not sv.variable:
            continue
        val = float(sv.current_value)
        min_v = float(sv.variable.min_value)
        max_v = float(sv.variable.max_value)
        ratio = (val - min_v) / (max_v - min_v) if max_v > min_v else 0.5
        level = "strong" if ratio >= 0.67 else ("mixed" if ratio >= 0.33 else "low")
        parts.append(f"{sv.variable.var_name} feels {level}")
    return ", ".join(parts)


def generate_opening_persona_message(sim_session: SimulationSession):
    """generates persona greeting
    student acts as a consultant while the LLM roleplays the defined character.
    """
    current_state = db.session.get(State, sim_session.current_state_id)
    scenario = db.session.get(Scenario, sim_session.scenario_id)
    if not current_state or not scenario:
        return None, "Scenario or initial state not found."

    var_context = _build_var_narrative_context(sim_session.session_id)
    persona_directive = current_state.persona_prompt or ""
    if var_context:
        persona_directive += f"\nInternal mood/context (do NOT mention numbers or ratings directly): {var_context}"
    persona_directive += (
        "\nThis is the start of the conversation. Greet the consultant naturally in 1 to 3 short sentences, "
        "briefly say who you are and what's on your mind right now, and invite their thoughts."
    )

    bounded_messages = build_bounded_chat_messages(
        scenario_title=scenario.title or "",
        scenario_description=scenario.description or "",
        state_name=current_state.name or "",
        persona_prompt=persona_directive,
        history_messages=[],
    )
    bounded_messages.append({
        "role": "user",
        "content": "Please open the roleplay with your greeting and role introduction.",
    })

    reply_text, tokens_used, _, _, err = generate_chat_completion(
        bounded_messages,
        operation="opening_greeting",
        session_id=sim_session.session_id,
        user_id=sim_session.student_id,
    )
    if err or not reply_text:
        return None, err or "Could not generate opening greeting."

    msg = ChatMessage(
        session_id=sim_session.session_id,
        state_id=current_state.state_id,
        sender="persona",
        content=reply_text,
        tokens_used=tokens_used,
    )
    db.session.add(msg)
    db.session.commit()
    return msg, None


def process_student_turn(session_id, student_message: str):
    """Executes one deterministic FSM turn + bounded persona reply (SAW skipped for now)."""
    sim_session = db.session.get(SimulationSession, session_id)
    if not sim_session:
        return {"error": "Simulation session not found."}
    if sim_session.status != "in_progress":
        return {"error": "This simulation session has already concluded."}

    student_message = (student_message or "").strip()
    if not student_message:
        return {"error": "Please enter a response before sending."}

    current_state = db.session.get(State, sim_session.current_state_id)
    scenario = db.session.get(Scenario, sim_session.scenario_id)

    db.session.add(
        ChatMessage(
            session_id=sim_session.session_id,
            state_id=current_state.state_id,
            sender="student",
            content=student_message,
        )
    )
    db.session.flush()

    outgoing = Transition.query.filter_by(
        scenario_id=sim_session.scenario_id,
        from_state_id=current_state.state_id,
    ).all()
    allowed_intents = [t.trigger_rule for t in outgoing]

    classification = _classify_student_intent(
        student_message,
        allowed_intents,
        session_id=sim_session.session_id,
        user_id=sim_session.student_id,
    )
    intent_label = classification.get("intent")
    confidence = float(classification.get("confidence", 0.0))

    matched_transition = None
    if intent_label and confidence >= CONFIDENCE_THRESHOLD:
        for t in outgoing:
            if t.trigger_rule == intent_label:
                matched_transition = t
                break

    transitioned = False
    target_state = current_state
    if matched_transition:
        _apply_variable_mutations(sim_session.session_id, matched_transition.variable_mutations)
        target_state = db.session.get(State, matched_transition.to_state_id) or current_state
        sim_session.current_state_id = target_state.state_id
        transitioned = True

    needs_clarification = bool(outgoing) and not transitioned

    history = (
        ChatMessage.query.filter_by(session_id=sim_session.session_id)
        .order_by(ChatMessage.timestamp, ChatMessage.message_id)
        .all()
    )
    var_context = _build_var_narrative_context(sim_session.session_id)
    persona_directive = target_state.persona_prompt or ""
    if var_context:
        persona_directive += f"\nInternal mood/context (do NOT mention numbers or ratings directly): {var_context}"
    if needs_clarification:
        persona_directive += (
            "\nNote: It's not quite clear what the consultant is suggesting yet. "
            "Stay in character and gently ask a short follow-up question to understand what they recommend—do not list options."
        )

    bounded_messages = build_bounded_chat_messages(
        scenario_title=scenario.title if scenario else "",
        scenario_description=scenario.description if scenario else "",
        state_name=target_state.name if target_state else "",
        persona_prompt=persona_directive,
        history_messages=history,
    )

    reply_text, tokens_used, provider_used, latency_ms, err = generate_chat_completion(
        bounded_messages,
        operation="chat_reply",
        session_id=sim_session.session_id,
        user_id=sim_session.student_id,
    )
    if err or not reply_text:
        db.session.commit()
        return {"error": err or "Unable to generate a response right now."}

    db.session.add(
        ChatMessage(
            session_id=sim_session.session_id,
            state_id=target_state.state_id,
            sender="persona",
            content=reply_text,
            tokens_used=tokens_used,
        )
    )


    completed = False
    if target_state.state_type == "terminal":
        sim_session.status = "completed"
        sim_session.completed_at = datetime.now(timezone.utc)
        completed = True

    db.session.commit()

    return {
        "persona_reply": reply_text,
        "persona_label": extract_persona_label(target_state),
        "state_name": target_state.name,
        "state_type": target_state.state_type,
        "intent_detected": intent_label,
        "confidence": round(confidence, 2),
        "transitioned": transitioned,
        "needs_clarification": needs_clarification,
        "clarification_message": "Please clarify your decision or proposal for this stage." if needs_clarification else None,
        "completed": completed,
        "tokens_used": tokens_used,
        "provider_used": provider_used,
        "latency_ms": latency_ms,
    }
