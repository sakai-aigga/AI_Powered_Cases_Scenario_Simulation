"""Teacher Routes: Chatbot Scenario Authoring Studio, Scenario Management, and Submission Reviews."""

import json
import os
import uuid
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
    Batch,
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
    get_teacher_batch_names,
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


def _teacher_available_batches(user_id, role):
    """Returns batches the teacher teaches, or all batches if admin/unassigned."""
    if role == "admin":
        return [b.name for b in Batch.query.order_by(Batch.name.asc()).all()]
    user = db.session.get(User, user_id) if user_id else None
    assigned = get_teacher_batch_names(user_id, user.batch if user else None) if user_id else []
    if assigned:
        return assigned
    return [b.name for b in Batch.query.order_by(Batch.name.asc()).all()]


def _parse_due_date(raw_val):
    """Parses an HTML datetime-local or date string into a naive UTC datetime, or None."""
    text = (raw_val or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _serialize_scenario_draft(scenario: Scenario) -> dict:
    """Converts an existing Scenario ORM object into the studio's editable JSON structure."""
    state_id_to_name = {s.state_id: s.name for s in scenario.states}
    var_id_to_name = {v.variable_id: v.var_name for v in scenario.variables}

    return {
        "scenario_id": str(scenario.scenario_id),
        "title": scenario.title,
        "description": scenario.description,
        "status": scenario.status,
        "target_batch": scenario.target_batch or "",
        "due_date": scenario.due_date.strftime("%Y-%m-%dT%H:%M") if scenario.due_date else "",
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

    user_id = session.get("user", {}).get("user_id")
    role = session.get("user", {}).get("role")
    available_batches = _teacher_available_batches(user_id, role)

    if scenario_id:
        scenario = db.session.get(Scenario, scenario_id)
        if not scenario or (
            str(scenario.teacher_id) != str(user_id) and role != "admin"
        ):
            flash("Scenario not found or access denied.", "error")
            return redirect(url_for("teacher.scenarios"))
        existing_draft = _serialize_scenario_draft(scenario)

    return render_template(
        "teacher/create_simulation.html",
        user=session.get("user"),
        existing_draft=existing_draft,
        initial_prompt=initial_prompt,
        available_batches=available_batches,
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
        teacher_id = session.get("user", {}).get("user_id")
        result = suggest_scenario_structure(title, description, material_text, user_id=teacher_id)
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
    target_batch = (payload.get("target_batch") or "").strip()[:80] or None
    due_date = _parse_due_date(payload.get("due_date"))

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
        scenario_uuid = uuid.UUID(str(scenario_id)) if scenario_id else None
    except (ValueError, TypeError):
        scenario_uuid = None
    try:
        teacher_uuid = uuid.UUID(str(teacher_id)) if teacher_id else None
    except (ValueError, TypeError):
        teacher_uuid = teacher_id

    try:
        scenario = None
        existing_vars = {}
        existing_states = {}
        existing_criteria = {}
        if scenario_uuid:
            scenario = db.session.get(Scenario, scenario_uuid)
            if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
                return jsonify({"error": "Scenario not found or access denied."}), 404
            scenario.title = title[:255]
            scenario.description = description
            scenario.status = status
            scenario.target_batch = target_batch
            if "due_date" in payload:
                scenario.due_date = due_date

            # Index existing child rows so updates preserve primary keys referenced by student sessions
            existing_vars = {
                v.var_name.strip().lower(): v
                for v in ScenarioVariable.query.filter_by(scenario_id=scenario.scenario_id).all()
            }
            existing_states = {
                s.name.strip().lower(): s
                for s in State.query.filter_by(scenario_id=scenario.scenario_id).all()
            }
            existing_criteria = {
                c.name.strip().lower(): c
                for c in RubricCriterion.query.filter_by(scenario_id=scenario.scenario_id).all()
            }
            # Transitions are not referenced by student sessions and can be safely rebuilt
            Transition.query.filter_by(scenario_id=scenario.scenario_id).delete()
        else:
            scenario = Scenario(
                teacher_id=teacher_uuid,
                title=title[:255],
                description=description,
                status=status,
                target_batch=target_batch,
                due_date=due_date,
            )
            db.session.add(scenario)
            db.session.flush()

        # Upsert Variables
        var_map = {}
        kept_var_ids = set()
        for v in variables:
            v_name = (v.get("var_name") or "").strip()[:50]
            if not v_name:
                continue
            v_key = v_name.lower()
            default_v = Decimal(str(float(v.get("default_value", 50))))
            min_v = Decimal(str(float(v.get("min_value", 0))))
            max_v = Decimal(str(float(v.get("max_value", 100))))
            sv = existing_vars.get(v_key)
            if sv:
                sv.var_name = v_name
                sv.default_value = default_v
                sv.min_value = min_v
                sv.max_value = max_v
            else:
                sv = ScenarioVariable(
                    scenario_id=scenario.scenario_id,
                    var_name=v_name,
                    default_value=default_v,
                    min_value=min_v,
                    max_value=max_v,
                )
                db.session.add(sv)
            db.session.flush()
            kept_var_ids.add(sv.variable_id)
            var_map[v_name] = sv

        # Upsert States
        state_map = {}
        kept_state_ids = set()
        new_initial_state_id = None
        for idx, s in enumerate(states):
            s_name = (s.get("name") or "").strip()[:100]
            if not s_name:
                continue
            s_key = s_name.lower()
            s_type = s.get("state_type", "intermediate")
            if s_type not in ("initial", "intermediate", "terminal"):
                s_type = "intermediate"
            s_prompt = (s.get("persona_prompt") or "Respond in character.").strip()
            s_order = int(s.get("order_index", idx))
            st = existing_states.get(s_key)
            if st:
                st.name = s_name
                st.state_type = s_type
                st.persona_prompt = s_prompt
                st.order_index = s_order
            else:
                st = State(
                    scenario_id=scenario.scenario_id,
                    name=s_name,
                    state_type=s_type,
                    persona_prompt=s_prompt,
                    order_index=s_order,
                )
                db.session.add(st)
            db.session.flush()
            kept_state_ids.add(st.state_id)
            state_map[s_name] = st
            if s_type == "initial":
                new_initial_state_id = st.state_id

        if new_initial_state_id is not None:
            scenario.initial_state_id = new_initial_state_id
        elif state_map:
            scenario.initial_state_id = next(iter(state_map.values())).state_id
        db.session.flush()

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

        # Upsert Rubric Criteria
        kept_crit_ids = set()
        for c in rubric_criteria:
            c_name = (c.get("name") or "").strip()[:100]
            linked_var = var_map.get((c.get("var_name") or "").strip())
            if not linked_var:
                db.session.rollback()
                return jsonify({"error": f"Rubric criterion '{c.get('name')}' references unknown variable '{c.get('var_name')}'."}), 400
            c_type = c.get("criteria_type", "benefit")
            if c_type not in ("benefit", "cost"):
                c_type = "benefit"
            c_weight = Decimal(f"{float(c.get('weight', 0)):.3f}")
            rc = existing_criteria.get(c_name.lower())
            if rc:
                rc.name = c_name
                rc.weight = c_weight
                rc.variable_id = linked_var.variable_id
                rc.criteria_type = c_type
            else:
                rc = RubricCriterion(
                    scenario_id=scenario.scenario_id,
                    name=c_name,
                    weight=c_weight,
                    variable_id=linked_var.variable_id,
                    criteria_type=c_type,
                )
                db.session.add(rc)
            db.session.flush()
            kept_crit_ids.add(rc.criterion_id)

        # Safely remove only obsolete child rows that are NOT referenced by existing student records
        if scenario_id:
            used_crit_ids = {
                row[0]
                for row in db.session.query(SessionCriterionScore.criterion_id)
                .filter(SessionCriterionScore.criterion_id.in_(
                    [c.criterion_id for c in existing_criteria.values() if c.criterion_id not in kept_crit_ids]
                ))
                .all()
            } if any(c.criterion_id not in kept_crit_ids for c in existing_criteria.values()) else set()
            for rc in existing_criteria.values():
                if rc.criterion_id not in kept_crit_ids and rc.criterion_id not in used_crit_ids:
                    db.session.delete(rc)

            removed_state_ids = [
                s.state_id for s in existing_states.values() if s.state_id not in kept_state_ids
            ]
            if removed_state_ids:
                used_state_ids = {
                    row[0]
                    for row in db.session.query(SimulationSession.current_state_id)
                    .filter(SimulationSession.current_state_id.in_(removed_state_ids))
                    .all()
                } | {
                    row[0]
                    for row in db.session.query(ChatMessage.state_id)
                    .filter(ChatMessage.state_id.in_(removed_state_ids))
                    .all()
                }
                for st in existing_states.values():
                    if st.state_id not in kept_state_ids and st.state_id not in used_state_ids:
                        db.session.delete(st)

            removed_var_ids = [
                v.variable_id for v in existing_vars.values() if v.variable_id not in kept_var_ids
            ]
            if removed_var_ids:
                used_var_ids = {
                    row[0]
                    for row in db.session.query(SessionVariable.variable_id)
                    .filter(SessionVariable.variable_id.in_(removed_var_ids))
                    .all()
                } | {
                    row[0]
                    for row in db.session.query(RubricCriterion.variable_id)
                    .filter(RubricCriterion.variable_id.in_(removed_var_ids))
                    .all()
                }
                for sv in existing_vars.values():
                    if sv.variable_id not in kept_var_ids and sv.variable_id not in used_var_ids:
                        db.session.delete(sv)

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
    db.session.expire_all()
    raw_teacher_id = session.get("user", {}).get("user_id")
    try:
        teacher_id = uuid.UUID(str(raw_teacher_id)) if raw_teacher_id else None
    except (ValueError, TypeError):
        teacher_id = raw_teacher_id
    is_admin = session.get("user", {}).get("role") == "admin"

    query = Scenario.query.order_by(Scenario.created_at.desc())
    if not is_admin:
        query = query.filter_by(teacher_id=teacher_id)
    scenario_list = query.all()

    available_batches = _teacher_available_batches(teacher_id, "admin" if is_admin else "teacher")

    return render_template(
        "teacher/scenarios.html",
        user=session.get("user"),
        scenarios=scenario_list,
        available_batches=available_batches,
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

    if new_status == "published" and "target_batch" in request.form:
        tb = (request.form.get("target_batch") or "").strip()[:80]
        scenario.target_batch = tb or None

    if new_status == "published" and "due_date" in request.form:
        scenario.due_date = _parse_due_date(request.form.get("due_date"))

    scenario.status = new_status
    db.session.commit()
    batch_note = f" (Batch: {scenario.target_batch})" if new_status == "published" and scenario.target_batch else ""
    flash(f"Scenario '{scenario.title}' status updated to {new_status.capitalize()}{batch_note}.", "success")
    return redirect(url_for("teacher.scenarios"))


@teacher_bp.route("/scenarios/<uuid:scenario_id>/due-date", methods=["POST"])
@teacher_required
def update_scenario_due_date(scenario_id):
    """Updates or clears the due date for an existing scenario."""
    scenario = db.session.get(Scenario, scenario_id)
    teacher_id = session.get("user", {}).get("user_id")
    is_admin = session.get("user", {}).get("role") == "admin"

    if not scenario or (str(scenario.teacher_id) != str(teacher_id) and not is_admin):
        flash("Scenario not found.", "error")
        return redirect(url_for("teacher.scenarios"))

    scenario.due_date = _parse_due_date(request.form.get("due_date"))
    db.session.commit()
    if scenario.due_date:
        flash(f"Updated due date for '{scenario.title}' to {scenario.due_date.strftime('%Y-%m-%d %H:%M')}.", "success")
    else:
        flash(f"Cleared due date for '{scenario.title}'.", "info")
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


def _normalize_dt(dt):
    """Normalizes a datetime to naive UTC for safe comparison and formatting."""
    if not dt:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _session_last_edited(sim_session: SimulationSession):
    """Returns the latest timestamp across session start/completion, chat messages, and reviews."""
    candidates = [
        _normalize_dt(sim_session.started_at),
        _normalize_dt(sim_session.completed_at),
    ]
    if sim_session.messages:
        candidates.append(_normalize_dt(sim_session.messages[-1].timestamp))
    if sim_session.reviews:
        candidates.append(_normalize_dt(sim_session.reviews[0].reviewed_at))
    valid = [c for c in candidates if c is not None]
    return max(valid) if valid else None


@teacher_bp.route("/submissions")
@teacher_required
def submissions():
    """Lists student simulation submissions with one row per student per scenario."""
    db.session.expire_all()
    raw_teacher_id = session.get("user", {}).get("user_id")
    try:
        teacher_id = uuid.UUID(str(raw_teacher_id)) if raw_teacher_id else None
    except (ValueError, TypeError):
        teacher_id = raw_teacher_id
    is_admin = session.get("user", {}).get("role") == "admin"
    teacher_user = db.session.get(User, teacher_id) if teacher_id else None
    teacher_batches = (
        get_teacher_batch_names(teacher_id, teacher_user.batch if teacher_user else None)
        if teacher_id and not is_admin else []
    )
    teacher_batch = teacher_batches[0] if teacher_batches else None

    requested_batch = request.args.get("batch")
    if requested_batch is None:
        selected_batch = "all"
    else:
        selected_batch = requested_batch.strip() or "all"

    query = (
        SimulationSession.query.join(Scenario, SimulationSession.scenario_id == Scenario.scenario_id)
        .join(User, SimulationSession.student_id == User.user_id)
    )
    if not is_admin:
        if teacher_batches:
            query = query.filter(db.or_(Scenario.teacher_id == teacher_id, User.batch.in_(teacher_batches)))
        else:
            query = query.filter(Scenario.teacher_id == teacher_id)

    if selected_batch != "all":
        query = query.filter(User.batch == selected_batch)

    sessions = query.order_by(SimulationSession.started_at.asc()).all()

    # Consolidate sessions into a single row per (scenario, student)
    grouped = {}
    for s in sessions:
        sc = s.scenario
        sc_key = str(s.scenario_id)
        st_key = str(s.student_id)
        if sc_key not in grouped:
            grouped[sc_key] = {
                "scenario": sc,
                "students": {},
            }

        s_last_edited = _session_last_edited(s)
        entry = grouped[sc_key]["students"].get(st_key)
        if entry is None:
            grouped[sc_key]["students"][st_key] = {
                "session": s,
                "attempt_num": 1,
                "last_edited": s_last_edited,
            }
        else:
            entry["attempt_num"] += 1
            if s_last_edited and (not entry["last_edited"] or s_last_edited >= entry["last_edited"]):
                entry["session"] = s
                entry["last_edited"] = s_last_edited

    # Show most recently edited student rows first inside each case group, and sort cases by title
    scenario_groups = []
    for g in grouped.values():
        attempts = sorted(
            g["students"].values(),
            key=lambda item: item["last_edited"] or datetime.min,
            reverse=True,
        )
        scenario_groups.append({
            "scenario": g["scenario"],
            "attempts": attempts,
        })
    scenario_groups.sort(
        key=lambda g: (g["scenario"].title or "").lower() if g["scenario"] else "",
    )

    batch_table_names = [b.name for b in Batch.query.order_by(Batch.name.asc()).all()]
    user_batch_names = [
        row[0]
        for row in db.session.query(User.batch)
        .filter(User.batch.isnot(None), User.batch != "")
        .distinct()
        .all()
    ]
    distinct_batches = sorted(set(batch_table_names) | set(user_batch_names) | set(teacher_batches))

    return render_template(
        "teacher/submissions.html",
        user=session.get("user"),
        scenario_groups=scenario_groups,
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
    teacher_batches = (
        get_teacher_batch_names(teacher_id, teacher_user.batch if teacher_user else None)
        if teacher_id and not is_admin else []
    )
    same_batch = bool(
        teacher_batches and sim_session.student and sim_session.student.batch in teacher_batches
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
