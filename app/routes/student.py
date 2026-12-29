"""Student Routes: Active Simulations, Chat UI Shell, and Performance History."""

import uuid
from datetime import datetime, timezone
from functools import wraps
from flask import (
    Blueprint,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from app.models import (
    db,
    ChatMessage,
    Scenario,
    SessionCriterionScore,
    SessionVariable,
    ScenarioVariable,
    SimulationSession,
    State,
    TeacherReview,
    User,
)
from app.services.fsm_engine import (
    extract_persona_label,
    generate_opening_persona_message,
    process_student_turn,
)

student_bp = Blueprint("student", __name__, url_prefix="/student")


def student_required(f):
    """Ensures user is authenticated (student role or general learner access)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user_session = session.get("user")
        if not user_session:
            flash("Please sign in to access simulations.", "info")
            return redirect(url_for("auth.login"))
        if user_session.get("role") == "admin":
            return redirect(url_for("admin.dashboard"))
        return f(*args, **kwargs)
    return decorated


def _can_delete_attempt(sim_session: SimulationSession) -> bool:
    """Students may delete an attempt only if it has not passed stage 1 (initial state)."""
    if not sim_session or sim_session.status == "completed":
        return False
    cur = sim_session.current_state
    if not cur:
        return False
    if cur.state_type == "initial":
        return True
    if sim_session.scenario and sim_session.scenario.initial_state_id == cur.state_id:
        return True
    return False


def _student_can_access_scenario(scenario: Scenario, student_batch: str) -> bool:
    """Returns True if scenario is open to all batches or matches the student's batch."""
    if not scenario.target_batch:
        return True
    if not student_batch:
        return False
    return scenario.target_batch.strip().lower() == student_batch.strip().lower()


@student_bp.route("/simulations")
@student_required
def active_simulations():
    """Shows the student's active in-progress sessions, attempt counts, and batch-assigned scenarios."""
    db.session.expire_all()
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    student_user = db.session.get(User, student_id) if student_id else None
    student_batch = student_user.batch if student_user else session.get("user", {}).get("batch")
    if student_user and session.get("user"):
        session["user"]["batch"] = student_batch
        session.modified = True

    all_sessions = (
        SimulationSession.query.filter_by(student_id=student_id)
        .order_by(SimulationSession.started_at.desc())
        .all()
    )
    in_progress = [s for s in all_sessions if s.status == "in_progress"]
    attempt_counts = {}
    active_by_scenario = {}
    for s in all_sessions:
        attempt_counts[s.scenario_id] = attempt_counts.get(s.scenario_id, 0) + 1
        if s.status == "in_progress" and s.scenario_id not in active_by_scenario:
            active_by_scenario[s.scenario_id] = s

    attempted_ids = list(attempt_counts.keys())
    if attempted_ids:
        raw_scenarios = (
            Scenario.query.filter(
                db.or_(
                    Scenario.status == "published",
                    db.and_(Scenario.status == "archived", Scenario.scenario_id.in_(attempted_ids)),
                )
            )
            .order_by(Scenario.created_at.desc())
            .all()
        )
    else:
        raw_scenarios = (
            Scenario.query.filter_by(status="published")
            .order_by(Scenario.created_at.desc())
            .all()
        )

    published_scenarios = [
        sc for sc in raw_scenarios
        if sc.scenario_id in attempted_ids or _student_can_access_scenario(sc, student_batch)
    ]

    deletable_ids = {s.session_id for s in in_progress if _can_delete_attempt(s)}

    return render_template(
        "student/active_simulations.html",
        user=session.get("user"),
        in_progress=in_progress,
        scenarios=published_scenarios,
        attempt_counts=attempt_counts,
        active_by_scenario=active_by_scenario,
        deletable_ids=deletable_ids,
    )


@student_bp.route("/simulations/<uuid:scenario_id>/start", methods=["POST"])
@student_required
def start_simulation(scenario_id):
    """Initializes a simulation session shell and opens the chat interface."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    student_user = db.session.get(User, student_id) if student_id else None
    student_batch = student_user.batch if student_user else session.get("user", {}).get("batch")
    scenario = db.session.get(Scenario, scenario_id)
    if not scenario or scenario.status != "published":
        flash("This scenario is not available for simulation.", "error")
        return redirect(url_for("student.active_simulations"))

    if not _student_can_access_scenario(scenario, student_batch):
        flash("This scenario is assigned to a different batch.", "error")
        return redirect(url_for("student.active_simulations"))

    if scenario.is_past_due:
        flash("This activity's due date has passed and it is no longer accessible.", "error")
        return redirect(url_for("student.active_simulations"))

    initial_state = None
    if scenario.initial_state_id:
        initial_state = db.session.get(State, scenario.initial_state_id)
    if not initial_state:
        initial_state = (
            State.query.filter_by(scenario_id=scenario_id, state_type="initial").first()
            or State.query.filter_by(scenario_id=scenario_id).order_by(State.order_index).first()
        )
    if not initial_state:
        flash("This scenario has no configured initial state.", "error")
        return redirect(url_for("student.active_simulations"))

    sim_session = SimulationSession(
        student_id=student_id,
        scenario_id=scenario_id,
        current_state_id=initial_state.state_id,
        status="in_progress",
    )
    db.session.add(sim_session)
    db.session.flush()

    for sv in ScenarioVariable.query.filter_by(scenario_id=scenario_id).all():
        db.session.add(
            SessionVariable(
                session_id=sim_session.session_id,
                variable_id=sv.variable_id,
                current_value=sv.default_value,
            )
        )

    db.session.commit()

    # Trigger the LLM persona's opening greeting and role introduction
    _, greeting_err = generate_opening_persona_message(sim_session)
    if greeting_err:
        flash("Started session, but could not generate the opening greeting right now.", "info")

    return redirect(url_for("student.simulation_chat", session_id=sim_session.session_id))


@student_bp.route("/session/<uuid:session_id>")
@student_required
def simulation_chat(session_id):
    """Interactive 1-to-1 AI persona roleplay chat view."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        flash("Simulation session not found.", "error")
        return redirect(url_for("student.active_simulations"))

    if sim_session.status == "completed":
        return redirect(url_for("student.session_report", session_id=session_id))

    if sim_session.scenario and sim_session.scenario.is_past_due:
        flash("This activity's due date has passed and it is no longer accessible.", "error")
        return redirect(url_for("student.active_simulations"))

    messages = (
        ChatMessage.query.filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp, ChatMessage.message_id)
        .all()
    )
    persona_label = extract_persona_label(sim_session.current_state)
    msg_labels = {}
    for m in messages:
        if m.sender != "student" and m.state_id:
            key = str(m.state_id)
            if key not in msg_labels:
                msg_labels[key] = extract_persona_label(m.state) if m.state else persona_label

    return render_template(
        "student/simulation_chat.html",
        user=session.get("user"),
        sim_session=sim_session,
        messages=messages,
        persona_label=persona_label,
        msg_labels=msg_labels,
    )


@student_bp.route("/session/<uuid:session_id>/message", methods=["POST"])
@student_required
def send_message(session_id):
    """Processes a student message through the deterministic FSM + active LLM provider."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        return jsonify({"error": "Simulation session not found."}), 404

    if sim_session.scenario and sim_session.scenario.is_past_due:
        return jsonify({"error": "This activity's due date has passed and it is no longer accessible."}), 403

    payload = request.get_json(silent=True) or {}
    content = (payload.get("message") or request.form.get("message") or "").strip()
    if not content:
        return jsonify({"error": "Please type a response before sending."}), 400

    result = process_student_turn(session_id, content)
    if "error" in result:
        status_code = 502 if "connect" in result["error"].lower() or "unable" in result["error"].lower() else 400
        return jsonify(result), status_code

    if result.get("completed"):
        result["report_url"] = url_for("student.session_report", session_id=session_id)
    return jsonify(result)


@student_bp.route("/session/<uuid:session_id>/abandon", methods=["POST"])
@student_required
def abandon_session(session_id):
    """Marks an active session as abandoned if the student chooses to exit early."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        flash("Simulation session not found.", "error")
        return redirect(url_for("student.active_simulations"))

    if sim_session.status == "in_progress":
        sim_session.status = "abandoned"
        sim_session.completed_at = datetime.now(timezone.utc)
        db.session.commit()
        flash("Simulation session ended.", "info")

    return redirect(url_for("student.performance_history"))


@student_bp.route("/session/<uuid:session_id>/delete", methods=["POST"])
@student_required
def delete_attempt(session_id):
    """Allows a student to permanently delete an attempt that hasn't passed stage 1."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        flash("Simulation session not found.", "error")
        return redirect(url_for("student.active_simulations"))

    if not _can_delete_attempt(sim_session):
        flash("Only attempts that have not passed stage 1 can be deleted.", "error")
        return redirect(request.referrer or url_for("student.active_simulations"))

    scenario_title = sim_session.scenario.title if sim_session.scenario else "Simulation"
    db.session.delete(sim_session)
    db.session.commit()
    flash(f"Deleted attempt for '{scenario_title}'.", "success")

    next_page = request.form.get("next") or ""
    if next_page == "history":
        return redirect(url_for("student.performance_history"))
    return redirect(url_for("student.active_simulations"))


@student_bp.route("/history")
@student_required
def performance_history():
    """Displays the student's past completed and concluded simulation sessions."""
    db.session.expire_all()
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None

    all_sessions_asc = (
        SimulationSession.query.filter_by(student_id=student_id)
        .order_by(SimulationSession.started_at.asc())
        .all()
    )
    attempt_numbers = {}
    per_scenario_counter = {}
    for s in all_sessions_asc:
        per_scenario_counter[s.scenario_id] = per_scenario_counter.get(s.scenario_id, 0) + 1
        attempt_numbers[s.session_id] = per_scenario_counter[s.scenario_id]

    past_sessions = [s for s in reversed(all_sessions_asc) if s.status in ("completed", "abandoned")]
    deletable_ids = {s.session_id for s in past_sessions if _can_delete_attempt(s)}

    return render_template(
        "student/performance_history.html",
        user=session.get("user"),
        sessions=past_sessions,
        attempt_numbers=attempt_numbers,
        deletable_ids=deletable_ids,
    )


@student_bp.route("/history/<uuid:session_id>")
@student_required
def session_report(session_id):
    """Displays the student's evaluation report shell, feedback, and full transcript."""
    raw_student_id = session.get("user", {}).get("user_id")
    try:
        student_id = uuid.UUID(str(raw_student_id)) if raw_student_id else None
    except (ValueError, TypeError):
        student_id = None
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        flash("Session report not found.", "error")
        return redirect(url_for("student.performance_history"))

    criterion_scores = SessionCriterionScore.query.filter_by(session_id=session_id).all()
    reviews = TeacherReview.query.filter_by(session_id=session_id).order_by(TeacherReview.reviewed_at.desc()).all()
    messages = (
        ChatMessage.query.filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp, ChatMessage.message_id)
        .all()
    )

    return render_template(
        "student/session_report.html",
        user=session.get("user"),
        sim_session=sim_session,
        criterion_scores=criterion_scores,
        reviews=reviews,
        messages=messages,
    )
