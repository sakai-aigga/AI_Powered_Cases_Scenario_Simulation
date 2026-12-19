"""Database Models for Case-Based Simulation Platform."""

import uuid
from datetime import datetime, timezone
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import UUID, ENUM, JSONB
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()

# Existing PostgreSQL enum types (create_type=False since schema already exists)
user_role_enum = ENUM(
    "student", "teacher", "admin",
    name="user_role",
    create_type=False,
)

scenario_status_enum = ENUM(
    "draft", "published", "archived",
    name="scenario_status",
    create_type=False,
)

state_type_enum = ENUM(
    "initial", "intermediate", "terminal",
    name="state_type_enum",
    create_type=False,
)

criterion_type_enum = ENUM(
    "benefit", "cost",
    name="criterion_type_enum",
    create_type=False,
)

session_status_enum = ENUM(
    "in_progress", "completed", "abandoned",
    name="session_status_enum",
    create_type=False,
)

message_sender_enum = ENUM(
    "student", "persona", "system",
    name="message_sender_enum",
    create_type=False,
)


class User(db.Model):
    __tablename__ = "users"

    user_id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(user_role_enum, nullable=False, default="student")
    batch = db.Column(db.String(80), nullable=True)
    is_active = db.Column(db.String(30), nullable=False, default="Inactive")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __init__(
        self,
        full_name: str = "",
        email: str = "",
        role: str = "student",
        batch: str = None,
        is_active: str = "Inactive",
        password_hash: str = "",
        password: str = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.full_name = full_name
        self.email = email
        self.role = role
        self.batch = batch
        self.is_active = is_active
        if password:
            self.set_password(password)
        elif password_hash:
            self.password_hash = password_hash

    def set_password(self, password: str):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    def is_teacher(self) -> bool:
        return self.role == "teacher"

    def is_student(self) -> bool:
        return self.role == "student"

    def is_admin(self) -> bool:
        return self.role == "admin"

    def __repr__(self):
        return f"<User {self.full_name} ({self.email}) [{self.role}]>"


class Batch(db.Model):
    __tablename__ = "batches"

    batch_id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __init__(self, name: str = "", **kwargs):
        super().__init__(**kwargs)
        self.name = name

    def __repr__(self):
        return f"<Batch {self.name}>"


class TeacherBatch(db.Model):
    """Associates a teacher with multiple batches they teach."""
    __tablename__ = "teacher_batches"

    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    batch_id = db.Column(
        db.Integer,
        db.ForeignKey("batches.batch_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    batch = db.relationship("Batch", foreign_keys=[batch_id], lazy="joined")

    __table_args__ = (
        db.UniqueConstraint("teacher_id", "batch_id", name="uq_teacher_batch"),
    )

    def __init__(self, teacher_id=None, batch_id: int = None, **kwargs):
        super().__init__(**kwargs)
        self.teacher_id = teacher_id
        self.batch_id = batch_id


def get_teacher_batch_names(teacher_id, fallback_batch=None) -> list:
    """Returns sorted list of batch names assigned to a teacher (with legacy fallback)."""
    rows = TeacherBatch.query.filter_by(teacher_id=teacher_id).all()
    names = sorted({r.batch.name for r in rows if r.batch and r.batch.name})
    if not names and fallback_batch:
        names = [fallback_batch]
    return names


class LLMConfiguration(db.Model):
    """LLM Provider and fallback configurations managed by Admin."""
    __tablename__ = "llm_configurations"

    config_id = db.Column(db.Integer, primary_key=True)
    active_provider = db.Column(db.String(50), nullable=False, default="gemini")
    fallback_provider = db.Column(db.String(50), nullable=False, default="groq")
    fallback_enabled = db.Column(db.Boolean, nullable=False, default=True)
    gemini_api_key = db.Column(db.String(255), default="")
    gemini_model = db.Column(db.String(100), nullable=False, default="gemini-1.5-flash")
    groq_api_key = db.Column(db.String(255), default="")
    groq_model = db.Column(db.String(100), nullable=False, default="llama-3.3-70b-versatile")
    temperature = db.Column(db.Numeric(3, 2), nullable=False, default=0.70)
    max_tokens = db.Column(db.Integer, nullable=False, default=1024)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __init__(
        self,
        active_provider: str = "gemini",
        fallback_provider: str = "groq",
        fallback_enabled: bool = True,
        gemini_api_key: str = "",
        gemini_model: str = "gemini-1.5-flash",
        groq_api_key: str = "",
        groq_model: str = "llama-3.3-70b-versatile",
        temperature: float = 0.70,
        max_tokens: int = 1024,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.active_provider = active_provider
        self.fallback_provider = fallback_provider
        self.fallback_enabled = fallback_enabled
        self.gemini_api_key = gemini_api_key
        self.gemini_model = gemini_model
        self.groq_api_key = groq_api_key
        self.groq_model = groq_model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def __repr__(self):
        return f"<LLMConfiguration active={self.active_provider} fallback={self.fallback_provider}>"


class LLMProvider(db.Model):
    __tablename__ = "llm_providers"

    provider_id = db.Column(db.Integer, primary_key=True)
    provider_name = db.Column(db.String(50), nullable=False)
    model_identifier = db.Column(db.String(100), nullable=False)
    api_key_encrypted = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    priority = db.Column(db.Integer, default=1)
    config = db.Column(db.JSON, nullable=True)

    def __init__(self, provider_name: str = "", model_identifier: str = "", **kwargs):
        super().__init__(**kwargs)
        self.provider_name = provider_name
        self.model_identifier = model_identifier


class Scenario(db.Model):
    __tablename__ = "scenarios"

    scenario_id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    teacher_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.user_id"), nullable=False)
    title = db.Column(db.String(255), nullable=False)
    description = db.Column(db.Text, nullable=False)
    status = db.Column(scenario_status_enum, default="draft")
    target_batch = db.Column(db.String(80), nullable=True, index=True)
    due_date = db.Column(db.DateTime, nullable=True)
    initial_state_id = db.Column(UUID(as_uuid=True), db.ForeignKey("states.state_id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    teacher = db.relationship("User", foreign_keys=[teacher_id], lazy="joined")
    states = db.relationship(
        "State",
        foreign_keys="State.scenario_id",
        backref="scenario",
        order_by="State.order_index",
        cascade="all, delete-orphan",
    )
    variables = db.relationship(
        "ScenarioVariable",
        backref="scenario",
        cascade="all, delete-orphan",
    )
    transitions = db.relationship(
        "Transition",
        backref="scenario",
        cascade="all, delete-orphan",
    )
    rubric_criteria = db.relationship(
        "RubricCriterion",
        backref="scenario",
        cascade="all, delete-orphan",
    )
    materials = db.relationship(
        "ScenarioMaterial",
        backref="scenario",
        cascade="all, delete-orphan",
    )

    def __init__(
        self,
        teacher_id=None,
        title: str = "",
        description: str = "",
        status: str = "draft",
        target_batch: str = None,
        due_date=None,
        initial_state_id=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.teacher_id = teacher_id
        self.title = title
        self.description = description
        self.status = status
        self.target_batch = target_batch
        self.due_date = due_date
        self.initial_state_id = initial_state_id

    @property
    def is_past_due(self) -> bool:
        """Returns True if the scenario has a due date that has passed."""
        if not self.due_date:
            return False
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        due = self.due_date.replace(tzinfo=None) if self.due_date.tzinfo else self.due_date
        return now > due

    def __repr__(self):
        return f"<Scenario {self.title} [{self.status}]>"


class ScenarioMaterial(db.Model):
    __tablename__ = "scenario_materials"

    material_id = db.Column(db.Integer, primary_key=True)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    extracted_text = db.Column(db.Text, nullable=True)
    uploaded_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __init__(
        self,
        scenario_id=None,
        file_name: str = "",
        file_path: str = "",
        extracted_text: str = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.scenario_id = scenario_id
        self.file_name = file_name
        self.file_path = file_path
        self.extracted_text = extracted_text


class State(db.Model):
    __tablename__ = "states"

    state_id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    state_type = db.Column(state_type_enum, default="intermediate")
    persona_prompt = db.Column(db.Text, nullable=False)
    order_index = db.Column(db.Integer, default=0)

    def __init__(
        self,
        scenario_id=None,
        name: str = "",
        state_type: str = "intermediate",
        persona_prompt: str = "",
        order_index: int = 0,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.scenario_id = scenario_id
        self.name = name
        self.state_type = state_type
        self.persona_prompt = persona_prompt
        self.order_index = order_index

    def __repr__(self):
        return f"<State {self.name} ({self.state_type})>"


class ScenarioVariable(db.Model):
    __tablename__ = "scenario_variables"

    variable_id = db.Column(db.Integer, primary_key=True)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    var_name = db.Column(db.String(50), nullable=False)
    default_value = db.Column(db.Numeric(10, 2), nullable=False)
    min_value = db.Column(db.Numeric(10, 2), nullable=False)
    max_value = db.Column(db.Numeric(10, 2), nullable=False)

    def __init__(
        self,
        scenario_id=None,
        var_name: str = "",
        default_value=0,
        min_value=0,
        max_value=100,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.scenario_id = scenario_id
        self.var_name = var_name
        self.default_value = default_value
        self.min_value = min_value
        self.max_value = max_value

    def __repr__(self):
        return f"<ScenarioVariable {self.var_name} ({self.min_value}-{self.max_value})>"


class Transition(db.Model):
    __tablename__ = "transitions"

    transition_id = db.Column(db.Integer, primary_key=True)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    from_state_id = db.Column(UUID(as_uuid=True), db.ForeignKey("states.state_id"), nullable=False)
    to_state_id = db.Column(UUID(as_uuid=True), db.ForeignKey("states.state_id"), nullable=False)
    trigger_rule = db.Column(db.String(255), nullable=False)
    variable_mutations = db.Column(JSONB, default=dict)

    from_state = db.relationship("State", foreign_keys=[from_state_id])
    to_state = db.relationship("State", foreign_keys=[to_state_id])

    def __init__(
        self,
        scenario_id=None,
        from_state_id=None,
        to_state_id=None,
        trigger_rule: str = "",
        variable_mutations=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.scenario_id = scenario_id
        self.from_state_id = from_state_id
        self.to_state_id = to_state_id
        self.trigger_rule = trigger_rule
        self.variable_mutations = variable_mutations if variable_mutations is not None else {}


class RubricCriterion(db.Model):
    __tablename__ = "rubric_criteria"

    criterion_id = db.Column(db.Integer, primary_key=True)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    weight = db.Column(db.Numeric(4, 3), nullable=False)
    variable_id = db.Column(db.Integer, db.ForeignKey("scenario_variables.variable_id"), nullable=False)
    criteria_type = db.Column(criterion_type_enum, default="benefit")

    variable = db.relationship("ScenarioVariable", foreign_keys=[variable_id])

    def __init__(
        self,
        scenario_id=None,
        name: str = "",
        weight=0,
        variable_id=None,
        criteria_type: str = "benefit",
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.scenario_id = scenario_id
        self.name = name
        self.weight = weight
        self.variable_id = variable_id
        self.criteria_type = criteria_type


class SimulationSession(db.Model):
    __tablename__ = "simulation_sessions"

    session_id = db.Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    student_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.user_id"), nullable=False)
    scenario_id = db.Column(UUID(as_uuid=True), db.ForeignKey("scenarios.scenario_id"), nullable=False)
    current_state_id = db.Column(UUID(as_uuid=True), db.ForeignKey("states.state_id"), nullable=False)
    status = db.Column(session_status_enum, default="in_progress")
    saw_final_score = db.Column(db.Numeric(5, 2), nullable=True)
    started_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = db.Column(db.DateTime, nullable=True)

    student = db.relationship("User", foreign_keys=[student_id], lazy="joined")
    scenario = db.relationship("Scenario", foreign_keys=[scenario_id], lazy="joined")
    current_state = db.relationship("State", foreign_keys=[current_state_id], lazy="joined")
    variables = db.relationship(
        "SessionVariable",
        backref="session",
        cascade="all, delete-orphan",
    )
    messages = db.relationship(
        "ChatMessage",
        backref="session",
        order_by="ChatMessage.timestamp, ChatMessage.message_id",
        cascade="all, delete-orphan",
    )
    criterion_scores = db.relationship(
        "SessionCriterionScore",
        backref="session",
        cascade="all, delete-orphan",
    )
    reviews = db.relationship(
        "TeacherReview",
        backref="session",
        order_by="TeacherReview.reviewed_at.desc()",
        cascade="all, delete-orphan",
    )

    def __init__(
        self,
        student_id=None,
        scenario_id=None,
        current_state_id=None,
        status: str = "in_progress",
        saw_final_score=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.student_id = student_id
        self.scenario_id = scenario_id
        self.current_state_id = current_state_id
        self.status = status
        self.saw_final_score = saw_final_score


class SessionVariable(db.Model):
    __tablename__ = "session_variables"

    session_var_id = db.Column(db.BigInteger, primary_key=True)
    session_id = db.Column(UUID(as_uuid=True), db.ForeignKey("simulation_sessions.session_id"), nullable=False)
    variable_id = db.Column(db.Integer, db.ForeignKey("scenario_variables.variable_id"), nullable=False)
    current_value = db.Column(db.Numeric(10, 2), nullable=False)

    variable = db.relationship("ScenarioVariable", foreign_keys=[variable_id])

    def __init__(self, session_id=None, variable_id=None, current_value=0, **kwargs):
        super().__init__(**kwargs)
        self.session_id = session_id
        self.variable_id = variable_id
        self.current_value = current_value


class ChatMessage(db.Model):
    __tablename__ = "chat_messages"

    message_id = db.Column(db.BigInteger, primary_key=True)
    session_id = db.Column(UUID(as_uuid=True), db.ForeignKey("simulation_sessions.session_id"), nullable=False)
    state_id = db.Column(UUID(as_uuid=True), db.ForeignKey("states.state_id"), nullable=False)
    sender = db.Column(message_sender_enum, nullable=False)
    content = db.Column(db.Text, nullable=False)
    provider_id = db.Column(db.Integer, db.ForeignKey("llm_providers.provider_id"), nullable=True)
    tokens_used = db.Column(db.Integer, default=0)
    timestamp = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    state = db.relationship("State", foreign_keys=[state_id])

    def __init__(
        self,
        session_id=None,
        state_id=None,
        sender: str = "student",
        content: str = "",
        provider_id=None,
        tokens_used: int = 0,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.session_id = session_id
        self.state_id = state_id
        self.sender = sender
        self.content = content
        self.provider_id = provider_id
        self.tokens_used = tokens_used


class SessionCriterionScore(db.Model):
    __tablename__ = "session_criterion_scores"

    score_entry_id = db.Column(db.BigInteger, primary_key=True)
    session_id = db.Column(UUID(as_uuid=True), db.ForeignKey("simulation_sessions.session_id"), nullable=False)
    criterion_id = db.Column(db.Integer, db.ForeignKey("rubric_criteria.criterion_id"), nullable=False)
    raw_value = db.Column(db.Numeric(10, 2), nullable=False)
    normalized_value = db.Column(db.Numeric(5, 4), nullable=False)
    weighted_score = db.Column(db.Numeric(5, 4), nullable=False)

    criterion = db.relationship("RubricCriterion", foreign_keys=[criterion_id])

    def __init__(
        self,
        session_id=None,
        criterion_id=None,
        raw_value=0,
        normalized_value=0,
        weighted_score=0,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.session_id = session_id
        self.criterion_id = criterion_id
        self.raw_value = raw_value
        self.normalized_value = normalized_value
        self.weighted_score = weighted_score


class TeacherReview(db.Model):
    __tablename__ = "teacher_reviews"

    review_id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(UUID(as_uuid=True), db.ForeignKey("simulation_sessions.session_id"), nullable=False)
    teacher_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.user_id"), nullable=False)
    adjusted_score = db.Column(db.Numeric(5, 2), nullable=True)
    feedback = db.Column(db.Text, nullable=True)
    reviewed_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    teacher = db.relationship("User", foreign_keys=[teacher_id])

    def __init__(
        self,
        session_id=None,
        teacher_id=None,
        adjusted_score=None,
        feedback: str = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.session_id = session_id
        self.teacher_id = teacher_id
        self.adjusted_score = adjusted_score
        self.feedback = feedback


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    log_id = db.Column(db.BigInteger, primary_key=True)
    user_id = db.Column(UUID(as_uuid=True), db.ForeignKey("users.user_id"), nullable=True)
    action = db.Column(db.String(100), nullable=False)
    target_type = db.Column(db.String(50), nullable=True)
    target_id = db.Column(db.Integer, nullable=True)
    entity_affected = db.Column(db.String(50), nullable=False)
    details = db.Column(JSONB, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __init__(self, user_id=None, action: str = "", entity_affected: str = "", **kwargs):
        super().__init__(**kwargs)
        self.user_id = user_id
        self.action = action
        self.entity_affected = entity_affected


class LLMTokenUsage(db.Model):
    """Tracks token consumption, latency, and status for external & local LLM API calls."""
    __tablename__ = "llm_token_usage"

    usage_id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(50), nullable=False, index=True)
    model = db.Column(db.String(100), nullable=False)
    operation = db.Column(db.String(50), nullable=False, default="chat_reply", index=True)
    prompt_tokens = db.Column(db.Integer, nullable=False, default=0)
    completion_tokens = db.Column(db.Integer, nullable=False, default=0)
    total_tokens = db.Column(db.Integer, nullable=False, default=0)
    latency_ms = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="success")
    error_message = db.Column(db.String(255), nullable=True)
    session_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("simulation_sessions.session_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    user = db.relationship("User", foreign_keys=[user_id], lazy="select")

    def __init__(
        self,
        provider: str = "",
        model: str = "",
        operation: str = "chat_reply",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int = 0,
        status: str = "success",
        error_message: str = None,
        session_id=None,
        user_id=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.provider = provider
        self.model = model
        self.operation = operation
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = total_tokens
        self.latency_ms = latency_ms
        self.status = status
        self.error_message = error_message
        self.session_id = session_id
        self.user_id = user_id

    def __repr__(self):
        return f"<LLMTokenUsage {self.provider}/{self.model} {self.total_tokens}tok [{self.status}]>"
