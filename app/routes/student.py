"""Student Routes: Active Simulations, Chat UI Shell, and Performance History."""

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


@student_bp.route("/simulations")
@student_required
def active_simulations():
    """Shows the student's active in-progress sessions, attempt counts, and available scenarios."""
    student_id = session.get("user", {}).get("user_id")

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

    published_scenarios = (
        Scenario.query.filter_by(status="published")
        .order_by(Scenario.created_at.desc())
        .all()
    )

    return render_template(
        "student/active_simulations.html",
        user=session.get("user"),
        in_progress=in_progress,
        scenarios=published_scenarios,
        attempt_counts=attempt_counts,
        active_by_scenario=active_by_scenario,
    )


@student_bp.route("/simulations/<uuid:scenario_id>/start", methods=["POST"])
@student_required
def start_simulation(scenario_id):
    """Initializes a simulation session shell and opens the chat interface."""
    student_id = session.get("user", {}).get("user_id")
    scenario = db.session.get(Scenario, scenario_id)
    if not scenario or scenario.status != "published":
        flash("This scenario is not available for simulation.", "error")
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

    return redirect(url_for("student.simulation_chat", session_id=sim_session.session_id))


@student_bp.route("/session/<uuid:session_id>")
@student_required
def simulation_chat(session_id):
    """Interactive 1-to-1 AI persona roleplay chat view."""
    student_id = session.get("user", {}).get("user_id")
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        flash("Simulation session not found.", "error")
        return redirect(url_for("student.active_simulations"))

    if sim_session.status == "completed":
        return redirect(url_for("student.session_report", session_id=session_id))

    messages = (
        ChatMessage.query.filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp, ChatMessage.message_id)
        .all()
    )

    return render_template(
        "student/simulation_chat.html",
        user=session.get("user"),
        sim_session=sim_session,
        messages=messages,
    )


@student_bp.route("/session/<uuid:session_id>/message", methods=["POST"])
@student_required
def send_message(session_id):
    """Stores the student message cleanly; ready for FSM/LLM chat backend integration."""
    student_id = session.get("user", {}).get("user_id")
    sim_session = db.session.get(SimulationSession, session_id)

    if not sim_session or str(sim_session.student_id) != str(student_id):
        return jsonify({"error": "Simulation session not found."}), 404
    if sim_session.status != "in_progress":
        return jsonify({"error": "This simulation session has already concluded."}), 400

    payload = request.get_json(silent=True) or {}
    content = (payload.get("message") or request.form.get("message") or "").strip()
    if not content:
        return jsonify({"error": "Please type a response before sending."}), 400

    current_state = db.session.get(State, sim_session.current_state_id)
    db.session.add(
        ChatMessage(
            session_id=sim_session.session_id,
            state_id=current_state.state_id,
            sender="student",
            content=content,
        )
    )
    db.session.commit()

    return jsonify({
        "persona_reply": None,
        "state_name": current_state.name,
        "state_type": current_state.state_type,
        "transitioned": False,
        "needs_clarification": False,
        "completed": False,
    })


@student_bp.route("/session/<uuid:session_id>/abandon", methods=["POST"])
@student_required
def abandon_session(session_id):
    """Marks an active session as abandoned if the student chooses to exit early."""
    student_id = session.get("user", {}).get("user_id")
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


@student_bp.route("/history")
@student_required
def performance_history():
    """Displays the student's past completed and concluded simulation sessions."""
    student_id = session.get("user", {}).get("user_id")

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

    return render_template(
        "student/performance_history.html",
        user=session.get("user"),
        sessions=past_sessions,
        attempt_numbers=attempt_numbers,
    )


@student_bp.route("/history/<uuid:session_id>")
@student_required
def session_report(session_id):
    """Displays the student's evaluation report shell, feedback, and full transcript."""
    student_id = session.get("user", {}).get("user_id")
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
