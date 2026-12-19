import csv
import io
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Blueprint, render_template, request, redirect, url_for, session, flash, Response
from app.models import (
    db,
    User,
    Batch,
    TeacherBatch,
    get_teacher_batch_names,
    LLMConfiguration,
    LLMProvider,
    LLMTokenUsage,
)

EXTERNAL_FREE_PROVIDERS = ("gemini", "groq")

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def admin_required(f):
    """Decorator to restrict view access strictly to administrators."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user_session = session.get("user")
        if not user_session or user_session.get("role") != "admin":
            flash("Administrator access required.", "error")
            return redirect(url_for("auth.login"))
        return f(*args, **kwargs)
    return decorated_function


@admin_bp.route("")
@admin_bp.route("/")
@admin_bp.route("/users")
@admin_required
def dashboard():
    """Admin User Management Dashboard"""
    users = User.query.order_by(User.created_at.desc()).all()
    batches = Batch.query.order_by(Batch.name.asc()).all()

    admins = [u for u in users if u.role == "admin"]
    teachers = [u for u in users if u.role == "teacher"]
    students = [u for u in users if u.role == "student"]

    teacher_batches_map = {
        str(t.user_id): get_teacher_batch_names(t.user_id, t.batch)
        for t in teachers
    }

    stats = {
        "total_users": len(users),
        "students": len(students),
        "teachers": len(teachers),
        "admins": len(admins),
        "active_users": sum(1 for u in users if u.role != "admin" and u.is_active in ("Active", "Away", "Busy")),
    }

    return render_template(
        "admin/admin_dashboard.html",
        user=session.get("user"),
        admins=admins,
        teachers=teachers,
        students=students,
        batches=batches,
        teacher_batches_map=teacher_batches_map,
        stats=stats,
    )


@admin_bp.route("/batches/add", methods=["POST"])
@admin_required
def add_batch():
    """Adds a new grade/batch."""
    name = (request.form.get("batch_name") or "").strip()[:80]
    if not name:
        flash("Batch name cannot be empty.", "error")
        return redirect(url_for("admin.dashboard"))

    existing = Batch.query.filter(db.func.lower(Batch.name) == name.lower()).first()
    if existing:
        flash(f"Batch '{existing.name}' already exists.", "info")
        return redirect(url_for("admin.dashboard"))

    db.session.add(Batch(name=name))
    db.session.commit()
    flash(f"Batch '{name}' added.", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/batches/<int:batch_id>/delete", methods=["POST"])
@admin_required
def delete_batch(batch_id):
    """Removes a batch and unassigns users currently in that batch."""
    batch = db.session.get(Batch, batch_id)
    if not batch:
        flash("Batch not found.", "error")
        return redirect(url_for("admin.dashboard"))

    TeacherBatch.query.filter_by(batch_id=batch_id).delete()
    User.query.filter_by(batch=batch.name).update({"batch": None})
    batch_name = batch.name
    db.session.delete(batch)
    db.session.commit()
    flash(f"Batch '{batch_name}' removed.", "info")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/user/<uuid:user_id>/update-role", methods=["POST"])
@admin_required
def update_user_role(user_id):
    """Update user's role"""
    new_role = request.form.get("role", "").strip().lower()
    if new_role not in ("student", "teacher", "admin"):
        flash("Invalid role specified.", "error")
        return redirect(url_for("admin.dashboard"))

    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("admin.dashboard"))

    # Prevent Admin from changing their role
    if user.role == "admin":
        flash("Administrator roles are protected and cannot be changed.", "error")
        return redirect(url_for("admin.dashboard"))

    current_admin_id = session.get("user", {}).get("user_id")
    if str(user.user_id) == str(current_admin_id):
        flash("You cannot change your own administrative role.", "error")
        return redirect(url_for("admin.dashboard"))

    user.role = new_role
    db.session.commit()

    flash(f"Updated role for {user.full_name} to {new_role.capitalize()}.", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/user/<uuid:user_id>/update-batch", methods=["POST"])
@admin_required
def update_user_batch(user_id):
    """Assigns or updates Grade / Batch"""
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("admin.dashboard"))

    if user.role == "admin":
        flash("Administrators are not assigned to a grade or batch.", "info")
        return redirect(url_for("admin.dashboard"))

    if user.role == "teacher":
        selected_names = [
            b.strip()[:80]
            for b in request.form.getlist("batches")
            if (b or "").strip()
        ]
        # Fallback if single 'batch' param was submitted
        if not selected_names and request.form.get("batch"):
            single = request.form.get("batch").strip()[:80]
            if single:
                selected_names = [single]

        TeacherBatch.query.filter_by(teacher_id=user.user_id).delete()
        assigned_names = []
        if selected_names:
            matching_batches = Batch.query.filter(Batch.name.in_(selected_names)).all()
            for b in matching_batches:
                db.session.add(TeacherBatch(teacher_id=user.user_id, batch_id=b.batch_id))
                assigned_names.append(b.name)

        user.batch = assigned_names[0] if assigned_names else None
        db.session.commit()

        if assigned_names:
            flash(f"Assigned {user.full_name} to batches: {', '.join(sorted(assigned_names))}.", "success")
        else:
            flash(f"Cleared batch assignments for {user.full_name}.", "info")
        return redirect(url_for("admin.dashboard"))

    new_batch = (request.form.get("batch") or "").strip()[:80]
    user.batch = new_batch if new_batch else None
    db.session.commit()

    if user.batch:
        flash(f"Assigned {user.full_name} to '{user.batch}'.", "success")
    else:
        flash(f"Cleared batch assignment for {user.full_name}.", "info")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/user/<uuid:user_id>/toggle-status", methods=["POST"])
@admin_required
def toggle_user_status(user_id):
    """Toggles user status between Active and Inactive via direct query."""
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("admin.dashboard"))

    # Prevent admin from deactivating their account
    current_admin_id = session.get("user", {}).get("user_id")
    if str(user.user_id) == str(current_admin_id):
        flash("Please update your personal status through Profile Settings.", "info")
        return redirect(url_for("admin.dashboard"))

    if user.is_active in ("Active", "Away", "Busy"):
        user.is_active = "Inactive"
    else:
        user.is_active = "Active"

    db.session.commit()

    flash(f"Status for {user.full_name} set to {user.is_active}.", "info")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/user/<uuid:user_id>/delete", methods=["POST"])
@admin_required
def delete_user(user_id):
    """Deletes a user account from PostgreSQL via direct DELETE query."""
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("admin.dashboard"))

    # Prevent admin from deleting their account
    current_admin_id = session.get("user", {}).get("user_id")
    if str(user.user_id) == str(current_admin_id):
        flash("You cannot delete an admin account.", "error")
        return redirect(url_for("admin.dashboard"))

    deleted_name = user.full_name
    db.session.delete(user)
    db.session.commit()

    flash(f"User account '{deleted_name}' has been permanently deleted.", "success")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/llm-config", methods=["GET", "POST"])
@admin_required
def llm_config():
    """Manage external & local LLM API settings stored in PostgreSQL."""
    config = LLMConfiguration.query.first()
    llamacpp_provider = LLMProvider.query.filter_by(provider_name="llamacpp").first()

    if request.method == "POST":
        if not config:
            config = LLMConfiguration()
            db.session.add(config)

        config.active_provider = request.form.get("active_provider", "gemini").strip().lower()
        config.fallback_provider = request.form.get("fallback_provider", "groq").strip().lower()
        config.fallback_enabled = bool(request.form.get("fallback_enabled"))

        config.gemini_api_key = request.form.get("gemini_api_key", "").strip()
        config.gemini_model = request.form.get("gemini_model", "gemini-1.5-flash").strip()

        config.groq_api_key = request.form.get("groq_api_key", "").strip()
        config.groq_model = request.form.get("groq_model", "llama-3.3-70b-versatile").strip()

        llamacpp_endpoint = request.form.get("llamacpp_endpoint", "http://localhost:8080/v1/chat/completions").strip()
        llamacpp_model = request.form.get("llamacpp_model", "unsloth/Qwen3.5-4B-GGUF:Q4_K_M").strip()
        if not llamacpp_provider:
            llamacpp_provider = LLMProvider(provider_name="llamacpp", model_identifier=llamacpp_model)
            db.session.add(llamacpp_provider)
        llamacpp_provider.model_identifier = llamacpp_model
        llamacpp_provider.is_active = True
        llamacpp_provider.config = {"endpoint_url": llamacpp_endpoint}

        try:
            config.temperature = float(request.form.get("temperature", 0.70))
            config.max_tokens = int(request.form.get("max_tokens", 1024))
        except (ValueError, TypeError):
            pass

        db.session.commit()
        flash("LLM configuration parameters saved successfully.", "success")
        return redirect(url_for("admin.llm_config"))

    usage_summary = _build_external_usage_summary()

    return render_template(
        "admin/llm_config.html",
        user=session.get("user"),
        llm_config=config,
        llamacpp_provider=llamacpp_provider,
        usage_summary=usage_summary,
    )


def _usage_time_cutoff(range_key: str):
    now = datetime.now(timezone.utc)
    if range_key == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if range_key == "7d":
        return now - timedelta(days=7)
    if range_key == "30d":
        return now - timedelta(days=30)
    return None


def _apply_usage_filters(query, provider_filter: str, range_key: str):
    if provider_filter == "external":
        query = query.filter(LLMTokenUsage.provider.in_(EXTERNAL_FREE_PROVIDERS))
    elif provider_filter in ("gemini", "groq", "llamacpp"):
        query = query.filter(LLMTokenUsage.provider == provider_filter)

    cutoff = _usage_time_cutoff(range_key)
    if cutoff is not None:
        # Compare naive/aware safely across SQLite and PostgreSQL
        cutoff_naive = cutoff.replace(tzinfo=None)
        query = query.filter(LLMTokenUsage.created_at >= cutoff_naive)
    return query


def _build_external_usage_summary():
    """Returns today & all-time token/request totals for external free-tier APIs (Gemini & Groq)."""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    rows = LLMTokenUsage.query.filter(LLMTokenUsage.provider.in_(EXTERNAL_FREE_PROVIDERS)).all()

    summary = {
        "gemini_tokens": 0,
        "gemini_requests": 0,
        "gemini_today_tokens": 0,
        "gemini_today_requests": 0,
        "groq_tokens": 0,
        "groq_requests": 0,
        "groq_today_tokens": 0,
        "groq_today_requests": 0,
        "total_tokens": 0,
        "total_requests": 0,
    }
    for r in rows:
        created = r.created_at.replace(tzinfo=None) if r.created_at else None
        is_today = bool(created and created >= today_start)
        tok = int(r.total_tokens or 0)
        summary["total_tokens"] += tok
        summary["total_requests"] += 1
        if r.provider == "gemini":
            summary["gemini_tokens"] += tok
            summary["gemini_requests"] += 1
            if is_today:
                summary["gemini_today_tokens"] += tok
                summary["gemini_today_requests"] += 1
        elif r.provider == "groq":
            summary["groq_tokens"] += tok
            summary["groq_requests"] += 1
            if is_today:
                summary["groq_today_tokens"] += tok
                summary["groq_today_requests"] += 1
    return summary


@admin_bp.route("/token-usage")
@admin_required
def token_usage():
    """Dashboard tracking token usage across external free LLM APIs (Gemini, Groq) and local models."""
    provider_filter = (request.args.get("provider") or "external").strip().lower()
    if provider_filter not in ("external", "all", "gemini", "groq", "llamacpp"):
        provider_filter = "external"

    range_key = (request.args.get("range") or "7d").strip().lower()
    if range_key not in ("today", "7d", "30d", "all"):
        range_key = "7d"

    filtered_rows = (
        _apply_usage_filters(LLMTokenUsage.query, provider_filter, range_key)
        .order_by(LLMTokenUsage.created_at.desc(), LLMTokenUsage.usage_id.desc())
        .all()
    )

    total_tokens = sum(int(r.total_tokens or 0) for r in filtered_rows)
    prompt_tokens = sum(int(r.prompt_tokens or 0) for r in filtered_rows)
    completion_tokens = sum(int(r.completion_tokens or 0) for r in filtered_rows)
    total_requests = len(filtered_rows)
    success_rows = [r for r in filtered_rows if r.status == "success"]
    error_requests = total_requests - len(success_rows)
    avg_latency_ms = (
        round(sum(int(r.latency_ms or 0) for r in success_rows) / len(success_rows))
        if success_rows else 0
    )

    # Breakdown by (provider, model)
    pm_map = {}
    op_map = {}
    day_map = {}
    for r in filtered_rows:
        pm_key = (r.provider, r.model)
        if pm_key not in pm_map:
            pm_map[pm_key] = {
                "provider": r.provider,
                "model": r.model,
                "is_external": r.provider in EXTERNAL_FREE_PROVIDERS,
                "requests": 0,
                "errors": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "latency_sum": 0,
                "success_count": 0,
            }
        pm = pm_map[pm_key]
        pm["requests"] += 1
        pm["prompt_tokens"] += int(r.prompt_tokens or 0)
        pm["completion_tokens"] += int(r.completion_tokens or 0)
        pm["total_tokens"] += int(r.total_tokens or 0)
        if r.status == "success":
            pm["latency_sum"] += int(r.latency_ms or 0)
            pm["success_count"] += 1
        else:
            pm["errors"] += 1

        op_key = r.operation or "chat_reply"
        if op_key not in op_map:
            op_map[op_key] = {
                "operation": op_key,
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            }
        op = op_map[op_key]
        op["requests"] += 1
        op["prompt_tokens"] += int(r.prompt_tokens or 0)
        op["completion_tokens"] += int(r.completion_tokens or 0)
        op["total_tokens"] += int(r.total_tokens or 0)

        day_key = r.created_at.strftime("%Y-%m-%d") if r.created_at else "Unknown"
        if day_key not in day_map:
            day_map[day_key] = {
                "date": day_key,
                "gemini_tokens": 0,
                "groq_tokens": 0,
                "llamacpp_tokens": 0,
                "total_tokens": 0,
                "requests": 0,
            }
        d = day_map[day_key]
        d["requests"] += 1
        d["total_tokens"] += int(r.total_tokens or 0)
        if r.provider == "gemini":
            d["gemini_tokens"] += int(r.total_tokens or 0)
        elif r.provider == "groq":
            d["groq_tokens"] += int(r.total_tokens or 0)
        elif r.provider == "llamacpp":
            d["llamacpp_tokens"] += int(r.total_tokens or 0)

    by_provider_model = sorted(pm_map.values(), key=lambda x: x["total_tokens"], reverse=True)
    for item in by_provider_model:
        item["avg_latency_ms"] = (
            round(item["latency_sum"] / item["success_count"]) if item["success_count"] else 0
        )

    by_operation = sorted(op_map.values(), key=lambda x: x["total_tokens"], reverse=True)
    daily_usage = sorted(day_map.values(), key=lambda x: x["date"], reverse=True)[:14]

    return render_template(
        "admin/token_usage.html",
        user=session.get("user"),
        provider_filter=provider_filter,
        range_key=range_key,
        external_summary=_build_external_usage_summary(),
        stats={
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_requests": total_requests,
            "error_requests": error_requests,
            "avg_latency_ms": avg_latency_ms,
        },
        by_provider_model=by_provider_model,
        by_operation=by_operation,
        daily_usage=daily_usage,
        recent_logs=filtered_rows[:50],
    )


@admin_bp.route("/token-usage/export")
@admin_required
def export_token_usage():
    """Exports filtered LLM token usage logs as CSV."""
    provider_filter = (request.args.get("provider") or "external").strip().lower()
    range_key = (request.args.get("range") or "7d").strip().lower()

    rows = (
        _apply_usage_filters(LLMTokenUsage.query, provider_filter, range_key)
        .order_by(LLMTokenUsage.created_at.desc(), LLMTokenUsage.usage_id.desc())
        .limit(5000)
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Timestamp (UTC)",
        "Provider",
        "Model",
        "Operation",
        "Prompt Tokens",
        "Completion Tokens",
        "Total Tokens",
        "Latency (ms)",
        "Status",
        "Error",
        "Session ID",
    ])
    for r in rows:
        writer.writerow([
            r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
            r.provider,
            r.model,
            r.operation,
            r.prompt_tokens,
            r.completion_tokens,
            r.total_tokens,
            r.latency_ms,
            r.status,
            r.error_message or "",
            str(r.session_id) if r.session_id else "",
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=llm_token_usage.csv"},
    )


# Alias to maintain backwards compatibility with any existing endpoint references
update_llm_config = llm_config
