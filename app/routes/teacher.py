"""Teacher Routes: Chatbot Scenario Authoring Studio, Scenario Management, and Submission Reviews."""

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps
from flask import (
    Blueprint,
    current_app,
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
    RubricCriterion,
    Scenario,
    ScenarioMaterial,
    ScenarioVariable,
    SessionCriterionScore,
    SessionVariable,
    SimulationSession,
    State,
    TeacherReview,
    Transition,
    User,
)
from app.services.file_parser import extract_text_from_file
from app.services.chat_service import suggest_scenario_structure

teacher_bp = Blueprint("teacher", __name__, url_prefix="/teacher")


def teacher_required(f):
    """Restricts access to instructors (and admins extending teacher capabilities)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user_session = session.get("user")
        if not user_session or user_session.get("role") not in ("teacher", "admin"):
            flash("Instructor access required.", "error")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated


def _serialize_scenario_draft(scenario: Scenario) -> dict:
    """Converts an existing Scenario ORM object into the studio's editable JSON structure."""
    state_id_to_name = {s.state_id: s.name for s in scenario.states}
    var_id_to_name = {v.variable_id: v.var_name for v in scenario.variables}

    return {
        "scenario_id": str(scenario.scenario_id),
        "title": scenario.title,
        "description": scenario.description,
        "status": scenario.status,
        "variables": [
            {
                "var_name": v.var_name,
                "default_value": float(v.default_value),
                "min_value": float(v.min_value),
                "max_value": float(v.max_value),
            }
            for v in scenario.variables
        ],
        "states": [
            {
                "name": s.name,
                "state_type": s.state_type,
                "order_index": s.order_index or 0,
                "persona_prompt": s.persona_prompt,
            }
            for s in sorted(scenario.states, key=lambda x: x.order_index or 0)
        ],
        "transitions": [
            {
                "from_state": state_id_to_name.get(t.from_state_id, ""),
                "to_state": state_id_to_name.get(t.to_state_id, ""),
                "trigger_rule": t.trigger_rule,
                "variable_mutations": t.variable_mutations or {},
            }
            for t in scenario.transitions
        ],
        "rubric_criteria": [
            {
                "name": c.name,
                "weight": float(c.weight),
                "var_name": var_id_to_name.get(c.variable_id, ""),
                "criteria_type": c.criteria_type or "benefit",
            }
            for c in scenario.rubric_criteria
        ],
        "materials": [
            {
                "material_id": m.material_id,
                "file_name": m.file_name,
                "extracted_text": m.extracted_text or "",
                "uploaded_at": m.uploaded_at.strftime("%Y-%m-%d %H:%M") if m.uploaded_at else "",
            }
            for m in scenario.materials
        ],
    }


@teacher_bp.route("/create", methods=["GET"])
@teacher_required
def create_simulation():
    """Renders the Create Simulation Chatbot & Editable FSM/SAW Studio."""
    scenario_id = request.args.get("scenario_id")
    initial_prompt = request.args.get("prompt", "").strip()
    existing_draft = None

    if scenario_id:
        scenario = db.session.get(Scenario, scenario_id)
        user_id = session.get("user", {}).get("user_id")
        if not scenario or (
            str(scenario.teacher_id) != str(user_id) and session.get("user", {}).get("role") != "admin"
        ):
            flash("Scenario not found or access denied.", "error")
            return redirect(url_for("teacher.scenarios"))
        existing_draft = _serialize_scenario_draft(scenario)

    return render_template(
        "teacher/create_simulation.html",
        user=session.get("user"),
        existing_draft=existing_draft,
        initial_prompt=initial_prompt,
    )


@teacher_bp.route("/api/extract-material", methods=["POST"])
@teacher_bp.route("/api/draft-chat", methods=["POST"])
@teacher_required
def api_draft_chat():
    """Extracts text from uploaded case material and stores it in scenario_materials."""
    uploaded_file = request.files.get("material")
    scenario_id = (request.form.get("scenario_id") or "").strip() or None

    if not uploaded_file or not uploaded_file.filename:
        return jsonify({"error": "Please select a PDF, DOCX, PPTX, or TXT file."}), 400

    upload_dir = os.path.join(current_app.root_path, "uploads")
    fname, fpath, extracted, err = extract_text_from_file(uploaded_file, upload_dir)
    if err and not extracted:
        return jsonify({"error": err}), 400

    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    try:
        scenario = None
        if scenario_id:
            scenario = db.session.get(Scenario, scenario_id)
            if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
                return jsonify({"error": "Scenario not found or access denied."}), 404
        else:
            # Create a draft Scenario shell so scenario_materials.scenario_id FK is satisfied immediately
            base_title = os.path.splitext(fname)[0].replace("_", " ").strip()[:255] or "Untitled Draft"
            scenario = Scenario(
                teacher_id=teacher_id,
                title=base_title,
                description="",
                status="draft",
            )
            db.session.add(scenario)
            db.session.flush()

        material = ScenarioMaterial(
            scenario_id=scenario.scenario_id,
            file_name=fname[:255],
            file_path=fpath[:500],
            extracted_text=extracted,
        )
        db.session.add(material)
        db.session.commit()

        return jsonify({
            "scenario_id": str(scenario.scenario_id),
            "material_info": {
                "material_id": material.material_id,
                "file_name": material.file_name,
                "extracted_text": material.extracted_text or "",
                "char_count": len(material.extracted_text or ""),
                "uploaded_at": material.uploaded_at.strftime("%Y-%m-%d %H:%M") if material.uploaded_at else "",
            },
        })
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": f"Could not store extracted material: {exc}"}), 500


@teacher_bp.route("/api/material/<int:material_id>/delete", methods=["POST"])
@teacher_required
def delete_material(material_id):
    """Deletes an extracted material record from scenario_materials."""
    material = db.session.get(ScenarioMaterial, material_id)
    if not material:
        return jsonify({"error": "Material not found."}), 404

    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"
    if str(material.scenario.teacher_id) != str(teacher_id) and not is_admin:
        return jsonify({"error": "Access denied."}), 403

    try:
        if material.file_path and os.path.exists(material.file_path):
            os.remove(material.file_path)
    except OSError:
        pass

    db.session.delete(material)
    db.session.commit()
    return jsonify({"success": True})


@teacher_bp.route("/api/suggest-scenario", methods=["POST"])
@teacher_required
def api_suggest_scenario():
    """Uses Gemini API (from Admin DB config) to suggest Case Factors, Story Stages,
    Decision Paths, and Grading Criteria from the case title and description.
    """
    payload = request.get_json(silent=True) or {}
    title = (payload.get("title") or "").strip()
    description = (payload.get("description") or "").strip()
    material_text = (payload.get("extracted_material_text") or "").strip()

    if not title or not description:
        return jsonify({"error": "Please enter both a Case Title and Case Brief before generating suggestions."}), 400

    try:
        result = suggest_scenario_structure(title, description, material_text)
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": f"Could not generate suggestions: {exc}"}), 502


@teacher_bp.route("/api/save-scenario", methods=["POST"])
@teacher_required
def save_scenario():
    """Validates and persists the teacher-reviewed scenario, FSM states, transitions, variables, and SAW rubric."""
    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({"error": "Invalid scenario payload received."}), 400

    title = (payload.get("title") or "").strip()
    description = (payload.get("description") or "").strip()
    status = (payload.get("status") or "draft").strip().lower()
    if status not in ("draft", "published", "archived"):
        status = "draft"

    variables = payload.get("variables") or []
    states = payload.get("states") or []
    transitions = payload.get("transitions") or []
    rubric_criteria = payload.get("rubric_criteria") or []
    material_info = payload.get("material_info")
    scenario_id = payload.get("scenario_id")

    if not title or not description:
        return jsonify({"error": "Scenario title and description are required."}), 400

    if not states:
        return jsonify({"error": "At least one initial state and one terminal state are required."}), 400

    initial_states = [s for s in states if s.get("state_type") == "initial"]
    terminal_states = [s for s in states if s.get("state_type") == "terminal"]
    if len(initial_states) != 1:
        return jsonify({"error": "Please configure exactly one Initial state for the simulation."}), 400
    if len(terminal_states) < 1:
        return jsonify({"error": "Please configure at least one Terminal state to conclude the simulation."}), 400

    if not variables:
        return jsonify({"error": "At least one hidden scenario variable is required for state tracking and scoring."}), 400

    for v in variables:
        try:
            min_v = float(v.get("min_value", 0))
            max_v = float(v.get("max_value", 100))
            if min_v >= max_v:
                return jsonify({"error": f"Variable '{v.get('var_name')}' must have Min Value < Max Value."}), 400
        except (ValueError, TypeError):
            return jsonify({"error": f"Invalid numeric bounds for variable '{v.get('var_name')}'."}), 400

    if not rubric_criteria:
        return jsonify({"error": "At least one weighted rubric criterion is required for SAW evaluation."}), 400

    total_weight = sum(float(c.get("weight", 0)) for c in rubric_criteria)
    if abs(total_weight - 1.0) > 0.02:
        return jsonify({
            "error": f"Rubric weights must sum to 1.00 (currently {total_weight:.2f}). Adjust weights before saving."
        }), 400

    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    try:
        scenario = None
        if scenario_id:
            scenario = db.session.get(Scenario, scenario_id)
            if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
                return jsonify({"error": "Scenario not found or access denied."}), 404
            # Clear previous child definitions cleanly before rewriting teacher-reviewed structure
            scenario.initial_state_id = None
            db.session.flush()
            RubricCriterion.query.filter_by(scenario_id=scenario.scenario_id).delete()
            Transition.query.filter_by(scenario_id=scenario.scenario_id).delete()
            State.query.filter_by(scenario_id=scenario.scenario_id).delete()
            ScenarioVariable.query.filter_by(scenario_id=scenario.scenario_id).delete()
            scenario.title = title[:255]
            scenario.description = description
            scenario.status = status
        else:
            scenario = Scenario(
                teacher_id=teacher_id,
                title=title[:255],
                description=description,
                status=status,
            )
            db.session.add(scenario)
            db.session.flush()

        # Insert Variables
        var_map = {}
        for v in variables:
            v_name = (v.get("var_name") or "").strip()[:50]
            if not v_name:
                continue
            sv = ScenarioVariable(
                scenario_id=scenario.scenario_id,
                var_name=v_name,
                default_value=Decimal(str(float(v.get("default_value", 50)))),
                min_value=Decimal(str(float(v.get("min_value", 0)))),
                max_value=Decimal(str(float(v.get("max_value", 100)))),
            )
            db.session.add(sv)
            db.session.flush()
            var_map[v_name] = sv

        # Insert States
        state_map = {}
        for idx, s in enumerate(states):
            s_name = (s.get("name") or "").strip()[:100]
            s_type = s.get("state_type", "intermediate")
            if s_type not in ("initial", "intermediate", "terminal"):
                s_type = "intermediate"
            st = State(
                scenario_id=scenario.scenario_id,
                name=s_name,
                state_type=s_type,
                persona_prompt=(s.get("persona_prompt") or "Respond in character.").strip(),
                order_index=int(s.get("order_index", idx)),
            )
            db.session.add(st)
            db.session.flush()
            state_map[s_name] = st
            if s_type == "initial":
                scenario.initial_state_id = st.state_id

        # Insert Transitions
        for t in transitions:
            from_st = state_map.get((t.get("from_state") or "").strip())
            to_st = state_map.get((t.get("to_state") or "").strip())
            trigger = (t.get("trigger_rule") or "").strip()[:255]
            if not from_st or not to_st or not trigger:
                continue
            mutations = t.get("variable_mutations") or {}
            if isinstance(mutations, str):
                try:
                    mutations = json.loads(mutations)
                except Exception:
                    mutations = {}
            db.session.add(
                Transition(
                    scenario_id=scenario.scenario_id,
                    from_state_id=from_st.state_id,
                    to_state_id=to_st.state_id,
                    trigger_rule=trigger,
                    variable_mutations=mutations,
                )
            )

        # Insert Rubric Criteria
        for c in rubric_criteria:
            linked_var = var_map.get((c.get("var_name") or "").strip())
            if not linked_var:
                db.session.rollback()
                return jsonify({"error": f"Rubric criterion '{c.get('name')}' references unknown variable '{c.get('var_name')}'."}), 400
            c_type = c.get("criteria_type", "benefit")
            if c_type not in ("benefit", "cost"):
                c_type = "benefit"
            db.session.add(
                RubricCriterion(
                    scenario_id=scenario.scenario_id,
                    name=(c.get("name") or "").strip()[:100],
                    weight=Decimal(f"{float(c.get('weight', 0)):.3f}"),
                    variable_id=linked_var.variable_id,
                    criteria_type=c_type,
                )
            )

        # Attach Uploaded Case Material if not already persisted in scenario_materials
        if material_info and material_info.get("file_name") and not material_info.get("material_id"):
            db.session.add(
                ScenarioMaterial(
                    scenario_id=scenario.scenario_id,
                    file_name=material_info["file_name"][:255],
                    file_path=(material_info.get("file_path") or "")[:500],
                    extracted_text=material_info.get("extracted_text", ""),
                )
            )

        db.session.commit()
        flash(
            f"Scenario '{scenario.title}' saved as {scenario.status.capitalize()}.",
            "success",
        )
        return jsonify({"success": True, "scenario_id": str(scenario.scenario_id), "redirect_url": url_for("teacher.scenarios")})
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": f"Could not save scenario: {exc}"}), 500


@teacher_bp.route("/scenarios")
@teacher_required
def scenarios():
    """Lists all case scenarios authored by the teacher."""
    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    query = Scenario.query.order_by(Scenario.created_at.desc())
    if not is_admin:
        query = query.filter_by(teacher_id=teacher_id)
    scenario_list = query.all()

    return render_template(
        "teacher/scenarios.html",
        user=session.get("user"),
        scenarios=scenario_list,
    )


@teacher_bp.route("/scenarios/<uuid:scenario_id>/status", methods=["POST"])
@teacher_required
def toggle_scenario_status(scenario_id):
    """Publishes or archives a scenario."""
    scenario = db.session.get(Scenario, scenario_id)
    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
        flash("Scenario not found.", "error")
        return redirect(url_for("teacher.scenarios"))

    new_status = request.form.get("status", "published").strip().lower()
    if new_status not in ("draft", "published", "archived"):
        new_status = "published"

    if new_status == "published" and (not scenario.states or not scenario.rubric_criteria):
        flash("Cannot publish a scenario without configured states and rubric criteria.", "error")
        return redirect(url_for("teacher.scenarios"))

    scenario.status = new_status
    db.session.commit()
    flash(f"Scenario '{scenario.title}' status updated to {new_status.capitalize()}.", "success")
    return redirect(url_for("teacher.scenarios"))


@teacher_bp.route("/scenarios/<uuid:scenario_id>/delete", methods=["POST"])
@teacher_required
def delete_scenario(scenario_id):
    """Deletes a scenario if no student sessions depend on it, or archives it."""
    scenario = db.session.get(Scenario, scenario_id)
    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
        flash("Scenario not found.", "error")
        return redirect(url_for("teacher.scenarios"))

    existing_sessions = SimulationSession.query.filter_by(scenario_id=scenario_id).count()
    if existing_sessions > 0:
        scenario.status = "archived"
        db.session.commit()
        flash(
            f"Scenario '{scenario.title}' has {existing_sessions} student session(s), so it was archived to preserve records.",
            "info",
        )
        return redirect(url_for("teacher.scenarios"))

    title = scenario.title
    scenario.initial_state_id = None
    db.session.flush()
    db.session.delete(scenario)
    db.session.commit()
    flash(f"Scenario '{title}' deleted permanently.", "success")
    return redirect(url_for("teacher.scenarios"))


@teacher_bp.route("/submissions")
@teacher_required
def submissions():
    """Lists student simulation attempts grouped student-wise and filterable by assigned batch."""
    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"
    teacher_user = db.session.get(User, teacher_id) if teacher_id else None
    teacher_batch = teacher_user.batch if teacher_user else None

    requested_batch = request.args.get("batch")
    if requested_batch is None:
        selected_batch = teacher_batch if teacher_batch else "all"
    else:
        selected_batch = requested_batch.strip() or "all"

    query = (
        SimulationSession.query.join(Scenario, SimulationSession.scenario_id == Scenario.scenario_id)
        .join(User, SimulationSession.student_id == User.user_id)
    )
    if not is_admin:
        if teacher_batch:
            query = query.filter(db.or_(Scenario.teacher_id == teacher_id, User.batch == teacher_batch))
        else:
            query = query.filter(Scenario.teacher_id == teacher_id)

    if selected_batch != "all":
        query = query.filter(User.batch == selected_batch)

    sessions = query.order_by(SimulationSession.started_at.asc()).all()

    # Compute chronological attempt numbers per (student, scenario) and group student-wise
    per_pair_count = {}
    grouped = {}
    for s in sessions:
        pair_key = (s.student_id, s.scenario_id)
        per_pair_count[pair_key] = per_pair_count.get(pair_key, 0) + 1
        attempt_num = per_pair_count[pair_key]

        stu = s.student
        stu_key = str(s.student_id)
        if stu_key not in grouped:
            grouped[stu_key] = {
                "student": stu,
                "attempts": [],
            }
        grouped[stu_key]["attempts"].append({
            "session": s,
            "attempt_num": attempt_num,
        })

    # Show most recent attempts first inside each student group, and sort students by name
    student_groups = sorted(
        grouped.values(),
        key=lambda g: (g["student"].full_name or "").lower() if g["student"] else "",
    )
    for g in student_groups:
        g["attempts"].reverse()

    distinct_batches = [
        row[0]
        for row in db.session.query(User.batch)
        .filter(User.batch.isnot(None), User.batch != "")
        .distinct()
        .order_by(User.batch.asc())
        .all()
    ]

    return render_template(
        "teacher/submissions.html",
        user=session.get("user"),
        student_groups=student_groups,
        teacher_batch=teacher_batch,
        selected_batch=selected_batch,
        batches=distinct_batches,
    )


@teacher_bp.route("/submissions/<uuid:session_id>", methods=["GET", "POST"])
@teacher_required
def review_submission(session_id):
    """Displays full student transcript, hidden variable state, and teacher review form."""
    sim_session = db.session.get(SimulationSession, session_id)
    if not sim_session:
        flash("Student session not found.", "error")
        return redirect(url_for("teacher.submissions"))

    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"
    teacher_user = db.session.get(User, teacher_id) if teacher_id else None
    same_batch = bool(
        teacher_user and teacher_user.batch and sim_session.student and sim_session.student.batch == teacher_user.batch
    )
    if str(sim_session.scenario.teacher_id) != str(teacher_id) and not same_batch and not is_admin:
        flash("You can only review sessions for your scenarios or your assigned batch.", "error")
        return redirect(url_for("teacher.submissions"))

    if request.method == "POST":
        adjusted_raw = (request.form.get("adjusted_score") or "").strip()
        feedback = (request.form.get("feedback") or "").strip()

        adjusted_val = None
        if adjusted_raw:
            try:
                adjusted_val = Decimal(f"{max(0.0, min(100.0, float(adjusted_raw))):.2f}")
            except (ValueError, TypeError):
                flash("Adjusted score must be a valid number between 0 and 100.", "error")
                return redirect(url_for("teacher.review_submission", session_id=session_id))

        review = TeacherReview.query.filter_by(session_id=session_id, teacher_id=teacher_id).first()
        if review:
            review.adjusted_score = adjusted_val
            review.feedback = feedback
            review.reviewed_at = datetime.now(timezone.utc)
        else:
            review = TeacherReview(
                session_id=session_id,
                teacher_id=teacher_id,
                adjusted_score=adjusted_val,
                feedback=feedback,
            )
            db.session.add(review)

        db.session.commit()
        flash("Instructor review and feedback saved.", "success")
        return redirect(url_for("teacher.review_submission", session_id=session_id))

    criterion_scores = SessionCriterionScore.query.filter_by(session_id=session_id).all()
    session_vars = SessionVariable.query.filter_by(session_id=session_id).all()
    messages = (
        ChatMessage.query.filter_by(session_id=session_id)
        .order_by(ChatMessage.timestamp, ChatMessage.message_id)
        .all()
    )

    return render_template(
        "teacher/submission_detail.html",
        user=session.get("user"),
        sim_session=sim_session,
        criterion_scores=criterion_scores,
        session_vars=session_vars,
        messages=messages,
    )
