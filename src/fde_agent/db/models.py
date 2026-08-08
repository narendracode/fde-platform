"""SQLAlchemy ORM models for the agent platform."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

try:
    from pgvector.sqlalchemy import Vector as _Vector

    _VECTOR_TYPE = _Vector(1536)
except ImportError:
    _Vector = None
    _VECTOR_TYPE = None


class Base(DeclarativeBase):
    pass


class Agent(Base):
    """Registered agent configuration."""

    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[str] = mapped_column(String(20), default="1.0.0")
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    runs: Mapped[list[AgentRun]] = relationship("AgentRun", back_populates="agent", lazy="dynamic")


class AgentRun(Base):
    """Record of a single agent invocation."""

    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id"), nullable=False, index=True
    )
    # LangGraph thread ID for conversation continuity
    thread_id: Mapped[str | None] = mapped_column(String(100), index=True)
    # pending | running | completed | failed | cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    task_id: Mapped[str | None] = mapped_column(String(100), index=True)  # Celery task ID
    input: Mapped[dict | None] = mapped_column(JSONB)
    output: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    # Token accounting
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    # LangSmith links — set when tracing is enabled
    langsmith_run_id: Mapped[str | None] = mapped_column(String(100), index=True)
    langsmith_trace_url: Mapped[str | None] = mapped_column(Text)
    # OpenTelemetry — trace ID (32-char hex) + full Jaeger deep-link URL
    otel_trace_id: Mapped[str | None] = mapped_column(String(32), index=True)
    otel_trace_url: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    agent: Mapped[Agent] = relationship("Agent", back_populates="runs")


class Order(Base):
    """Pharma distributor order pending shipment mode assignment."""

    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_ref: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    retailer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    medicine_name: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price_usd: Mapped[float] = mapped_column(Float, nullable=False)
    order_amount_usd: Mapped[float] = mapped_column(Float, nullable=False)
    margin_percent: Mapped[float] = mapped_column(Float, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)

    # Workflow state
    # pending → pending_review → ready_to_dispatch → dispatched
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    shipment_mode: Mapped[str | None] = mapped_column(String(20))  # air | train | road
    decided_by: Mapped[str | None] = mapped_column(String(20))  # human | ai

    # AI recommendation fields (populated in human-in-the-loop mode)
    ai_recommended_mode: Mapped[str | None] = mapped_column(String(20))
    ai_confidence: Mapped[str | None] = mapped_column(String(20))  # high | medium | low
    ai_reasoning: Mapped[str | None] = mapped_column(Text)

    # Links back to the agent run that made this decision
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))

    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgentAction(Base):
    """A proposed action from an agent awaiting human review.

    Self-describing: display_data drives the UI, approval_action drives execution.
    The platform calls approval_action on human approval — no domain-specific code needed.
    """

    __tablename__ = "agent_actions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # Provenance
    agent_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id"), nullable=True, index=True
    )

    # What to show the human
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[str | None] = mapped_column(String(20), nullable=True)  # high|medium|low
    display_data: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    tags: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    # What to execute on approval: {method, url, url_params?, body?, body_schema?}
    approval_action: Mapped[dict] = mapped_column(JSONB, nullable=False)
    rejection_action: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Lifecycle: pending_review | approved | rejected | approval_failed | expired | stale | drifted
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending_review", index=True
    )
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    override_body: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    approval_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Staleness: agent captures resource state at propose time; platform auto-marks stale at inbox load
    expected_state: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    stale_after_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stale_marked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Drift detection: platform re-checks resource state at approval time
    drift_detected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    drift_details: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    drift_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgentRefineSession(Base):
    """A conversational refinement session attached to an AgentAction.

    Created when a planner opens the 'Refine with AI' canvas on a pending action.
    One active session per action at a time; past sessions kept for LLMOps audit.
    """

    __tablename__ = "agent_refine_session"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    action_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_actions.id"), nullable=False, index=True
    )
    refinement_agent: Mapped[str] = mapped_column(String(100), nullable=False)
    # active | approved | closed
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    opened_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentRefineMessage(Base):
    """A single message turn (user or assistant) inside a refinement session."""

    __tablename__ = "agent_refine_message"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_refine_session.id"), nullable=False, index=True
    )
    # user | assistant | system
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    tool_calls: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    context_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    langsmith_run_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    langsmith_trace_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlatformSettings(Base):
    """Key-value store for platform-level feature flags and operational settings."""

    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Sandhar Production Planning Models ────────────────────────────────────────


class SandharEmployee(Base):
    __tablename__ = "sandhar_employees"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    department: Mapped[str | None] = mapped_column(String(50))
    designation: Mapped[str | None] = mapped_column(String(50))
    grade: Mapped[str | None] = mapped_column(String(20))
    shift_group: Mapped[str | None] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), default="active")
    joining_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharLine(Base):
    __tablename__ = "sandhar_lines"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    line_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    line_name: Mapped[str] = mapped_column(String(100), nullable=False)
    area: Mapped[str | None] = mapped_column(String(100))
    capacity_per_shift: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharMachine(Base):
    __tablename__ = "sandhar_machines"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    machine_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    machine_name: Mapped[str] = mapped_column(String(100), nullable=False)
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True
    )
    machine_type: Mapped[str | None] = mapped_column(String(50))
    capacity_per_hour: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharCustomer(Base):
    __tablename__ = "sandhar_customers"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    customer_name: Mapped[str] = mapped_column(String(100), nullable=False)
    priority_level: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharProduct(Base):
    __tablename__ = "sandhar_products"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_code: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String(100), nullable=False)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_customers.id"), nullable=True
    )
    standard_cycle_time: Mapped[float | None] = mapped_column(Float)
    standard_manpower: Mapped[int | None] = mapped_column(Integer)
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharShift(Base):
    __tablename__ = "sandhar_shifts"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    shift_code: Mapped[str] = mapped_column(String(10), unique=True, nullable=False)
    shift_name: Mapped[str | None] = mapped_column(String(50))
    start_time: Mapped[str | None] = mapped_column(String(10))
    end_time: Mapped[str | None] = mapped_column(String(10))
    working_hours: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandharEmployeeSkill(Base):
    __tablename__ = "sandhar_employee_skill_matrix"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_employees.id"), nullable=False, index=True
    )
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True, index=True
    )
    machine_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_machines.id"), nullable=True, index=True
    )
    skill_level: Mapped[int | None] = mapped_column(Integer)
    certification_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    active_flag: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharAttendance(Base):
    __tablename__ = "sandhar_attendance"
    __table_args__ = (
        # UniqueConstraint handled in migration; ORM doesn't need it for functionality
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_employees.id"), nullable=False, index=True
    )
    attendance_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_code: Mapped[str] = mapped_column(String(10), nullable=False)
    check_in_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    check_out_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str | None] = mapped_column(String(20))
    is_manual_override: Mapped[bool] = mapped_column(Boolean, default=False)
    override_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharWorkOrder(Base):
    __tablename__ = "sandhar_work_orders"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wo_number: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_customers.id"), nullable=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_products.id"), nullable=True
    )
    order_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    priority: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="open")
    quality_hold: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharWorkOrderOperation(Base):
    __tablename__ = "sandhar_work_order_operations"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wo_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_work_orders.id"), nullable=False, index=True
    )
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True
    )
    machine_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_machines.id"), nullable=True
    )
    planned_qty: Mapped[int | None] = mapped_column(Integer)
    sequence_no: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandharMachineStatus(Base):
    __tablename__ = "sandhar_machine_status"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    machine_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_machines.id"), nullable=False, index=True
    )
    status_datetime: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    machine_status: Mapped[str | None] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(500))
    estimated_restore_datetime: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reported_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandharMaterialAvailability(Base):
    __tablename__ = "sandhar_material_availability"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_products.id"), nullable=False
    )
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    available_qty: Mapped[float | None] = mapped_column(Float)
    required_qty: Mapped[float | None] = mapped_column(Float)
    shortfall_qty: Mapped[float | None] = mapped_column(Float)
    constraint_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharQualityHold(Base):
    __tablename__ = "sandhar_quality_hold"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    wo_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_work_orders.id"), nullable=True, index=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_products.id"), nullable=True, index=True
    )
    hold_reason: Mapped[str | None] = mapped_column(String(500))
    hold_status: Mapped[str] = mapped_column(String(20), default="active")
    raised_by: Mapped[str | None] = mapped_column(String(100))
    released_by: Mapped[str | None] = mapped_column(String(100))
    raised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SandharPlanHeader(Base):
    __tablename__ = "sandhar_plan_header"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_code: Mapped[str] = mapped_column(String(10), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft")
    confidence: Mapped[str | None] = mapped_column(String(20))
    planner_id: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharPlanDetail(Base):
    __tablename__ = "sandhar_plan_detail"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_header_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_plan_header.id"), nullable=False, index=True
    )
    wo_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_work_orders.id"), nullable=True
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_products.id"), nullable=True
    )
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True, index=True
    )
    planned_qty: Mapped[int | None] = mapped_column(Integer)
    planned_manpower: Mapped[int | None] = mapped_column(Integer)
    available_manpower: Mapped[int | None] = mapped_column(Integer)
    manpower_gap: Mapped[int | None] = mapped_column(Integer)
    supervisor_employee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_employees.id"), nullable=True
    )
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="planned")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharResourceAllocation(Base):
    __tablename__ = "sandhar_resource_allocation"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_code: Mapped[str] = mapped_column(String(10), nullable=False)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_employees.id"), nullable=False, index=True
    )
    line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True
    )
    machine_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_machines.id"), nullable=True
    )
    wo_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_work_orders.id"), nullable=True
    )
    allocation_status: Mapped[str] = mapped_column(String(20), default="allocated")
    plan_header_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_plan_header.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharProductionActual(Base):
    __tablename__ = "sandhar_production_actual"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_detail_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_plan_detail.id"), nullable=False, index=True
    )
    shift_code: Mapped[str | None] = mapped_column(String(10))
    produced_qty: Mapped[int] = mapped_column(Integer, default=0)
    rejected_qty: Mapped[int] = mapped_column(Integer, default=0)
    rework_qty: Mapped[int] = mapped_column(Integer, default=0)
    downtime_minutes: Mapped[int] = mapped_column(Integer, default=0)
    achievement_pct: Mapped[float | None] = mapped_column(Float)
    submitted_by: Mapped[str | None] = mapped_column(String(100))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SandharAlert(Base):
    __tablename__ = "sandhar_alert"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    alert_type: Mapped[str | None] = mapped_column(String(50))
    alert_message: Mapped[str | None] = mapped_column(String(1000))
    severity: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="active")
    plan_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    shift_code: Mapped[str | None] = mapped_column(String(10))
    related_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_lines.id"), nullable=True
    )
    related_wo_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_work_orders.id"), nullable=True
    )
    related_employee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_employees.id"), nullable=True
    )
    related_machine_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sandhar_machines.id"), nullable=True
    )
    acknowledged_by: Mapped[str | None] = mapped_column(String(100))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(100))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SandharDailyKpi(Base):
    __tablename__ = "sandhar_daily_kpi"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kpi_date: Mapped[date] = mapped_column(Date, nullable=False)
    shift_code: Mapped[str] = mapped_column(String(10), nullable=False)
    total_planned_qty: Mapped[int | None] = mapped_column(Integer)
    total_produced_qty: Mapped[int | None] = mapped_column(Integer)
    plan_achievement_pct: Mapped[float | None] = mapped_column(Float)
    manpower_utilization_pct: Mapped[float | None] = mapped_column(Float)
    line_utilization_pct: Mapped[float | None] = mapped_column(Float)
    rejection_rate_pct: Mapped[float | None] = mapped_column(Float)
    total_downtime_minutes: Mapped[int | None] = mapped_column(Integer)
    oee: Mapped[float | None] = mapped_column(Float)
    skill_gap_count: Mapped[int | None] = mapped_column(Integer)
    active_alert_count: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Propguru Property Evaluation Models ───────────────────────────────────────


class PropguruChannelPartner(Base):
    __tablename__ = "propguru_channel_partners"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    cp_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    cp_type: Mapped[str | None] = mapped_column(String(20))  # sourcing | distribution | both
    phone: Mapped[str | None] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(100))
    city: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="active")
    commission_pct: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruEvaluationCriteria(Base):
    __tablename__ = "propguru_evaluation_criteria"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    criterion_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str | None] = mapped_column(
        String(30)
    )  # amenity | location | property | society
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    scoring_type: Mapped[str] = mapped_column(
        String(20), nullable=False
    )  # boolean | scale_1_5 | proximity_km
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PropguruProperty(Base):
    __tablename__ = "propguru_properties"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    property_code: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    address_line1: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    locality: Mapped[str | None] = mapped_column(String(150))
    pincode: Mapped[str | None] = mapped_column(String(10))
    property_type: Mapped[str | None] = mapped_column(String(30))  # apartment | independent_house
    carpet_area_sqft: Mapped[float | None] = mapped_column(Float)
    built_up_area_sqft: Mapped[float | None] = mapped_column(Float)
    bedrooms: Mapped[int | None] = mapped_column(Integer)
    bathrooms: Mapped[int | None] = mapped_column(Integer)
    floor_number: Mapped[int | None] = mapped_column(Integer)
    total_floors: Mapped[int | None] = mapped_column(Integer)
    building_age_years: Mapped[int | None] = mapped_column(Integer)
    facing: Mapped[str | None] = mapped_column(String(20))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    # Which geocode_with_fallback cascade level actually resolved (design
    # doc §39) — "society" | "micro_market" | "locality" | "city" | "manual"
    # (an analyst-entered PATCH). Persisted (not just a local variable in
    # whichever call happened to geocode) so pre_evaluate's LOCATION-score
    # "approximate" notes stay accurate even on a run that DIDN'T just
    # geocode the property itself (proximity-accuracy fix) — e.g. right
    # after a manual /regeocode or a direct lat/lon correction, both of
    # which set this too.
    geocode_precision: Mapped[str | None] = mapped_column(String(20))
    # Copied from the source inventory's society at intake (Phase 9) — needed
    # by propguru-builder-scorer, which otherwise has no way to know the
    # builder name (it lived only on propguru_inventory.reference before).
    builder: Mapped[str | None] = mapped_column(String(255))
    # Soft reference to propguru_inventory.reference.inventory_id (Phase 3, design
    # doc §3.4) — deliberately no FK constraint; see migration 024 for rationale.
    source_inventory_id: Mapped[str | None] = mapped_column(String(50), index=True)
    # Provenance for carpet_area_sqft, same "small marker column" pattern as
    # geocode_precision above — "mirror" (real MySQL/enrichment data),
    # "bhk_default" (PropguruBhkDefaultSize fallback, added 2026-08-08 after
    # a property with no real area at all silently produced a ₹0 base_price),
    # or "analyst" (a manual PATCH). Purely informational — carpet_area_sqft
    # itself is always the one editable value; this just says how sure to be.
    carpet_area_source: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruSocietyLocation(Base):
    """Verified per-society location cache (production-accuracy fix).

    Free automated geocoders (Nominatim; even Google, once enabled) cannot
    be unconditionally guaranteed to resolve every society to building-
    exact precision — confirmed live that Nominatim has no entry at all for
    a real, currently-selling development ("Birla Navya Amoda 2," and even
    the bare locality "Sector 63A" itself, in Gurugram), and Overpass (the
    raw-OSM-data query engine, a separate index from Nominatim's search)
    couldn't corroborate one either. Since every unit within the same
    society shares the identical coordinate, the actual production answer
    isn't "keep trying to auto-geocode every single unit better" — it's
    "verify a society's location ONCE (a human confirms it, e.g. by
    checking the exact spot on a map), then reuse that verified point for
    every property in that society, forever." Checked FIRST, before any
    automated geocoding attempt — the only source ever treated as fully
    trusted (never shown with pre_evaluate's "approximate" caveat).
    """

    __tablename__ = "propguru_society_locations"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    society_name: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    micro_market_name: Mapped[str | None] = mapped_column(String(200))
    locality_name: Mapped[str | None] = mapped_column(String(200))
    city_name: Mapped[str | None] = mapped_column(String(100))
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    # Free text — who/what confirmed this, e.g. "analyst: narendracode" or
    # "site visit" — informational only, no fixed vocabulary enforced.
    verified_by: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruDeal(Base):
    __tablename__ = "propguru_deals"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deal_code: Mapped[str] = mapped_column(String(30), unique=True, nullable=False, index=True)
    property_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_properties.id"), nullable=True
    )
    sourcing_cp_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_channel_partners.id"), nullable=True
    )
    sourcing_cp_commission_pct: Mapped[float | None] = mapped_column(Float)
    stage: Mapped[str] = mapped_column(String(30), default="lead", index=True)
    lead_source: Mapped[str | None] = mapped_column(String(50))
    notes: Mapped[str | None] = mapped_column(Text)
    target_acquisition_price: Mapped[float | None] = mapped_column(Float)
    final_sale_price: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruEvaluationReport(Base):
    __tablename__ = "propguru_evaluation_reports"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    deal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_deals.id"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    market_rate_per_sqft: Mapped[float | None] = mapped_column(Float)
    base_price: Mapped[float | None] = mapped_column(Float)
    score_factor: Mapped[float | None] = mapped_column(Float)
    price_premium_pct: Mapped[float | None] = mapped_column(Float)
    # X/Y/Z pricing model (Phase 5, design doc §7) — price_ceiling_y is a direct
    # rename of the old single recommended_price (acquisition ceiling, unchanged
    # formula); price_floor_x is the acquisition floor; listing_price_z is a
    # preliminary RESALE listing estimate — a separate transaction from the
    # acquisition X/Y range, not a negotiation buffer on it (confirmed with user).
    price_floor_x: Mapped[float | None] = mapped_column(Float)
    price_ceiling_y: Mapped[float | None] = mapped_column(Float)
    listing_price_z: Mapped[float | None] = mapped_column(Float)
    final_price: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[str | None] = mapped_column(String(20))
    agent_reasoning: Mapped[str | None] = mapped_column(Text)
    analyst_notes: Mapped[str | None] = mapped_column(Text)
    approved_by: Mapped[str | None] = mapped_column(String(100))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Verification loop (Phase 1 — code grader)
    verification_retries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    grader_flags: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Verification loop (Phase 2 — model grader)
    model_grader_retries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruEvaluationScore(Base):
    __tablename__ = "propguru_evaluation_scores"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_evaluation_reports.id"), nullable=False, index=True
    )
    criterion_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_evaluation_criteria.id"), nullable=False
    )
    score: Mapped[float | None] = mapped_column(Float)
    raw_value: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(20), default="agent")
    notes: Mapped[str | None] = mapped_column(Text)
    # Evidence for a derived/searched/scraped value — same shape as
    # propguru_inventory.enrichment's own source_url/title/excerpt
    # (migrations 032/033). Web-search-driven derive agents cite the page
    # they found the answer on; deterministic LOCATION criteria cite a maps
    # link to the actual POI found. All optional — an analyst-entered score
    # or a vastu answer (no web source) simply leaves these null.
    source_url: Mapped[str | None] = mapped_column(String(500))
    source_title: Mapped[str | None] = mapped_column(String(300))
    source_excerpt: Mapped[str | None] = mapped_column(Text)
    # False = this criterion was genuinely attempted (an agent/pre_evaluate
    # checked for supporting data) and none existed — a real, persisted
    # exclusion, distinct from no row at all (never attempted). See design
    # doc §32. When False, `score` is always None — never trust a caller's
    # `found=False` request to also carry a real score (see
    # evaluation.py:_normalize_score_write, the equivalent of
    # inventory.py's _normalize_enrichment_write).
    found: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruMarketComp(Base):
    __tablename__ = "propguru_market_comps"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    locality: Mapped[str] = mapped_column(String(150), nullable=False, index=True)
    property_type: Mapped[str | None] = mapped_column(String(30))
    avg_price_per_sqft: Mapped[float | None] = mapped_column(Float)
    min_price_per_sqft: Mapped[float | None] = mapped_column(Float)
    max_price_per_sqft: Mapped[float | None] = mapped_column(Float)
    price_trend_6m_pct: Mapped[float | None] = mapped_column(Float)
    transaction_count_6m: Mapped[int | None] = mapped_column(Integer)
    data_source: Mapped[str | None] = mapped_column(String(100))
    as_of_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # False for every seed-time row (design doc §11 Phase 4's own documented
    # placeholder methodology — often literally this same unit's own asking
    # price ÷ an assumed area, see the 2026-08-08 Amoda 2 incident) and for
    # anything else not yet backed by real research. Set True only by the
    # propguru-market-analyst research agent (diverse multi-source web
    # research, never the seller's ask price) or an analyst's own manual
    # correction — the deterministic price-finalization gate refuses to
    # price off an unverified comp.
    verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Plain-English trail of what was actually consulted (e.g. "99acres,
    # housing.com, magicbricks, general web search — 4 sources, ₹18000-24000/
    # sqft, median ₹21000") — shown in the "ⓘ" price breakdown so market-rate
    # provenance is as transparent as everything else feeding the price.
    sources_consulted: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PropguruBhkDefaultSize(Base):
    """Fallback carpet-area sizes by BHK configuration (added 2026-08-08) —
    used only when a unit's real carpet area can't be resolved from the
    MySQL mirror or a confident single-unit enrichment scrape (the exact gap
    that left OWNER2403 with carpet_area_sqft=None and a ₹0 base_price).
    Ops-editable master data, same spirit as propguru_city_scores/
    propguru_locality_scores — an analyst can always override the specific
    property's carpet_area_sqft afterward via the normal PATCH /properties
    endpoint; this table only supplies a reasonable starting point, never a
    permanent, unquestionable value.
    """

    __tablename__ = "propguru_bhk_default_sizes"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # 1.0, 1.5, 2.0, ..., 5.0 — parsed from bhk_name strings like "3.5 BHK".
    bhk_value: Mapped[float] = mapped_column(Float, nullable=False, unique=True, index=True)
    bhk_label: Mapped[str] = mapped_column(String(20), nullable=False)  # "3.5 BHK"
    default_carpet_sqft: Mapped[float] = mapped_column(Float, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Area-grain reference scores (Phase 9, design doc §5.3) ────────────────────
# Ops-managed master data, same spirit as PropguruMarketComp — these don't vary
# per deal within the same city/locality, so they're NOT scored via
# propguru_evaluation_criteria (that would mean every deal in the same city
# re-deriving an identical "city score"). Consumed as BRE condition context in
# calculate_price, not as weighted criteria.


class PropguruCityScore(Base):
    __tablename__ = "propguru_city_scores"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    city_name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    city_score: Mapped[float | None] = mapped_column(Float)
    weather_score: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruLocalityScore(Base):
    __tablename__ = "propguru_locality_scores"
    __table_args__ = (
        UniqueConstraint(
            "locality_name", "city_name", name="ux_propguru_locality_scores_locality_city"
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    locality_name: Mapped[str] = mapped_column(String(150), nullable=False, index=True)
    city_name: Mapped[str | None] = mapped_column(String(100))
    locality_score: Mapped[float | None] = mapped_column(Float)
    pet_friendly_index: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Business Rule Engine (Phase 6, design doc §6) ──────────────────────────────
# Deterministic, auditable conditional rules — data, not code — that adjust
# X/Y/Z prices, confidence, or individual criterion scores. Propguru-scoped by
# deliberate choice (not the generic company-scoped store docs/bre-design.md
# separately proposes — the two were not merged, see design doc §9.7/§11 Phase 6).


class PropguruBreRule(Base):
    """A single conditional rule: IF condition_field <op> condition_value THEN
    apply effect to scope. Evaluated by src/fde_agent/agent/propguru_bre.py,
    automatically inside calculate_price — never an LLM judgment call."""

    __tablename__ = "propguru_bre_rules"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    rule_code: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)

    # price_x | price_y | price_z | confidence | score:<CRITERION_CODE>
    scope: Mapped[str] = mapped_column(String(50), nullable=False)

    # Structured condition — never free-text/expression-eval (injection surface).
    condition_field: Mapped[str] = mapped_column(String(100), nullable=False)
    # eq|neq|lt|lte|gt|gte|is_true|is_false|is_null|is_not_null
    condition_operator: Mapped[str] = mapped_column(String(20), nullable=False)
    condition_value: Mapped[str | None] = mapped_column(String(200))

    # pct|absolute|set_confidence
    effect_type: Mapped[str] = mapped_column(String(20), nullable=False)
    effect_value: Mapped[float | None] = mapped_column(Float)
    effect_confidence: Mapped[str | None] = mapped_column(String(20))

    priority: Mapped[int] = mapped_column(Integer, default=100)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruBreRuleApplication(Base):
    """Audit row for one rule firing on one report. Recomputed fresh every time
    calculate_price runs (old rows for the report are cleared first) — this is
    a trace of the CURRENT computation, not an immutable historical log."""

    __tablename__ = "propguru_bre_rule_applications"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_evaluation_reports.id"), nullable=False, index=True
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("propguru_bre_rules.id"), nullable=True
    )
    rule_code: Mapped[str] = mapped_column(String(20), nullable=False)
    condition_snapshot: Mapped[str] = mapped_column(Text)
    effect_applied: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Propguru Inventory Mirror (propguru_inventory schema) ─────────────────────
# Phase 1 of docs/propguru-inventory-evaluation-design.md §11. Lives in its own
# Postgres schema, isolated from both the MySQL prod source and Propguru's own
# authored domain tables in `public` (§3.1 schema boundary rationale) — it can be
# wholesale re-synced without ever touching propguru_deals/properties/reports.


class PropguruInventoryReference(Base):
    """1 row per MySQL `inventories.inventory_id` — whitelisted mandatory columns
    + resolved locality/city/builder labels only. Never contains customer or
    financial data (see §9 PII risk)."""

    __tablename__ = "reference"
    __table_args__ = {"schema": "propguru_inventory"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_id: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)

    inventory_name: Mapped[str | None] = mapped_column(String(255))
    inventory_description: Mapped[str | None] = mapped_column(Text)
    flat_number: Mapped[str | None] = mapped_column(String(255))
    floor_number: Mapped[int | None] = mapped_column(Integer)
    total_floor: Mapped[int | None] = mapped_column(Integer)
    initial_customer_asking_price: Mapped[float | None] = mapped_column(Float)

    poc_type_id: Mapped[int | None] = mapped_column(Integer)
    poc_type_name: Mapped[str | None] = mapped_column(String(50))

    society_name_id: Mapped[int | None] = mapped_column(Integer)
    society_name: Mapped[str | None] = mapped_column(String(255))
    builder: Mapped[str | None] = mapped_column(String(255))
    society_age_years: Mapped[int | None] = mapped_column(Integer)
    acres_99_listing_url: Mapped[str | None] = mapped_column(String(200))
    society_tower_id: Mapped[int | None] = mapped_column(Integer)

    locality_name: Mapped[str | None] = mapped_column(String(255))
    micro_market_name: Mapped[str | None] = mapped_column(String(255))
    city_name: Mapped[str | None] = mapped_column(String(255))

    inventory_status_id: Mapped[int | None] = mapped_column(Integer)
    inventory_status_name: Mapped[str | None] = mapped_column(String(70))
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    valuation_blocked_reason: Mapped[str | None] = mapped_column(Text)

    # Design doc §35 — real, deterministic MySQL columns most of the platform
    # was treating as "needs web search" for. Resolved via each field's own
    # small lookup table (inventory_bhk_types, inventory_society_unit_sizes,
    # inventory_inventorytoilettype, inventory_facing_types x2,
    # inventory_registry_status_types), same pattern as poc_type_id/
    # inventory_status_id above. "_mysql"/no-suffix pairs disambiguate the raw
    # MySQL FK id from PropguruEvaluation's own `_id`-named enrichment fields,
    # which historically store resolved text, not literal foreign keys.
    bhk_id: Mapped[int | None] = mapped_column(Integer)
    bhk_name: Mapped[str | None] = mapped_column(String(20))  # e.g. "3.5 BHK"

    mysql_unit_size_id: Mapped[int | None] = mapped_column(Integer)
    unit_size_sqft: Mapped[float | None] = mapped_column(Float)

    toilet_type_id: Mapped[int | None] = mapped_column(Integer)
    toilet_type_name: Mapped[str | None] = mapped_column(String(20))

    exit_facing_id_mysql: Mapped[int | None] = mapped_column(Integer)
    exit_facing_name: Mapped[str | None] = mapped_column(String(20))
    balcony_facing_id_mysql: Mapped[int | None] = mapped_column(Integer)
    balcony_facing_name: Mapped[str | None] = mapped_column(String(20))

    registry_status_id_mysql: Mapped[int | None] = mapped_column(Integer)
    registry_status_name: Mapped[str | None] = mapped_column(String(30))
    registry_maxima: Mapped[float | None] = mapped_column(Float)
    last_registry_year: Mapped[int | None] = mapped_column(Integer)
    last_registry_month: Mapped[str | None] = mapped_column(String(20))

    housing_listing_range: Mapped[str | None] = mapped_column(String(20))
    acre_99_listing_range: Mapped[str | None] = mapped_column(String(20))

    open_parking: Mapped[int | None] = mapped_column(Integer)
    covered_parking: Mapped[int | None] = mapped_column(Integer)

    # Duplicate resolution (Phase 2, design doc §3.5) — computed at sync time,
    # not sourced from MySQL. Groups rows sharing (society_name_id,
    # society_tower_id, flat_number) and picks exactly one canonical submission.
    duplicate_group_key: Mapped[str | None] = mapped_column(String(120), index=True)
    is_canonical: Mapped[bool] = mapped_column(Boolean, default=True)
    canonical_inventory_id: Mapped[str | None] = mapped_column(String(50))
    canonical_selected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canonical_selection_reason: Mapped[str | None] = mapped_column(Text)

    mysql_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sync_status: Mapped[str] = mapped_column(String(20), default="synced")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruInventorySyncRun(Base):
    """Audit log for the MySQL -> Postgres inventory sync job — mirrors the
    platform's AgentRun observability pattern for a non-agent background job."""

    __tablename__ = "sync_runs"
    __table_args__ = {"schema": "propguru_inventory"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rows_seen: Mapped[int] = mapped_column(Integer, default=0)
    rows_upserted: Mapped[int] = mapped_column(Integer, default=0)
    rows_failed: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    # manual | single_inventory | schedule (schedule is Phase 10, unused until then)
    triggered_by: Mapped[str] = mapped_column(String(20), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PropguruInventoryEnrichment(Base):
    """One row per (inventory_id, field_name) — Phase 7, design doc §5.2/§11.

    Never written by the mirror sync (Phase 1) — only by the enrichment
    agent/tool — so a low-confidence scrape is always distinguishable from,
    and never silently overwrites, a real MySQL value in `reference`.
    """

    __tablename__ = "enrichment"
    __table_args__ = (
        UniqueConstraint(
            "inventory_id", "field_name", name="ux_propguru_inventory_enrichment_field"
        ),
        {"schema": "propguru_inventory"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_id: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    field_name: Mapped[str] = mapped_column(String(100), nullable=False)
    value: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    source_url: Mapped[str | None] = mapped_column(String(500))
    # Design doc §45 — the page/result TITLE, alongside source_url. Needed
    # because some legitimate sources (YouTube, forums, etc.) have opaque
    # URLs that carry no distinguishing text at all, so the §43 society-match
    # guardrail has nothing to check on URL alone even for a perfect source.
    source_title: Mapped[str | None] = mapped_column(String(300))
    # Design doc §49 — a literal, verbatim excerpt of the text that actually
    # supports the value, from the search snippet or a fetched page. Needed
    # because some legitimate sources' URL AND title carry the shared-brand
    # name only, with the distinguishing sub-project name appearing deeper in
    # the page body — confirmed live on a real listing page (an FAQ answer
    # naming the exact sub-project sat ~4700 characters into the page, well
    # past both the URL and the <title>). The §43 society-match guardrail now
    # also accepts this field as a third place to find every distinguishing
    # word — always a real excerpt, never a paraphrase, so it stays audit-
    # able (an analyst can check it genuinely appears at source_url).
    source_excerpt: Mapped[str | None] = mapped_column(Text)
    # 99acres | housing | web_search | mysql_native | analyst
    source_type: Mapped[str] = mapped_column(String(20), default="web_search")
    # False = a real, persisted "searched, nothing there" attempt — distinct
    # from no row existing at all (never attempted). See design doc §30.
    found: Mapped[bool] = mapped_column(Boolean, default=True)
    scraped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Analyst-verified fields are protected from being silently overwritten by
    # a later scrape — same HITL discipline as source="analyst" scores elsewhere.
    verified_by_analyst: Mapped[bool] = mapped_column(Boolean, default=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Design doc §51 — a proposal a code-level guardrail rejected (§42/§43/
    # §45/§49) is no longer just discarded to found=false; if it was a real,
    # non-empty candidate, it's parked here for an analyst to explicitly
    # approve or reject, rather than silently lost. Non-null pending_value
    # means "awaiting review" — mutually exclusive with a real found=true
    # value (a field is either confirmed or has an open question, not both).
    pending_value: Mapped[str | None] = mapped_column(Text)
    pending_confidence: Mapped[float | None] = mapped_column(Float)
    pending_source_url: Mapped[str | None] = mapped_column(String(500))
    pending_source_title: Mapped[str | None] = mapped_column(String(300))
    pending_source_excerpt: Mapped[str | None] = mapped_column(Text)
    # Human-readable reason a guardrail rejected this proposal, shown to the
    # analyst so they know what to check (e.g. "source doesn't explicitly
    # name your specific sub-project — verify this is really your unit").
    pending_reason: Mapped[str | None] = mapped_column(String(300))
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # List of source_urls an analyst has explicitly REJECTED for this field —
    # a future re-enrichment proposing the identical URL again is
    # auto-suppressed (found=false, no re-queue) rather than asking the same
    # question twice. This is the "system re-enriches with that feedback"
    # half of §51 — a rejection decision persists across runs.
    rejected_source_urls: Mapped[list[str] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruUnitFloorPlan(Base):
    """One row per unit — a floor plan (layout) document, design doc §54.
    inventory_id is a soft reference (no FK) to
    propguru_inventory.reference.inventory_id, same discipline as
    propguru_properties.source_inventory_id (§3.4) — this table lives in
    `public` (authored Propguru data), not `propguru_inventory` (a MySQL
    mirror), so a hard cross-schema FK would be the wrong coupling."""

    __tablename__ = "propguru_unit_floor_plans"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)
    document_key: Mapped[str] = mapped_column(String(500), nullable=False)
    document_type: Mapped[str] = mapped_column(String(20), default="image")
    orientation_hint: Mapped[str | None] = mapped_column(Text)
    extracted_balcony_facing: Mapped[str | None] = mapped_column(String(30))
    extracted_sunlight_direction: Mapped[str | None] = mapped_column(Text)
    extraction_confidence: Mapped[float | None] = mapped_column(Float)
    extraction_notes: Mapped[str | None] = mapped_column(Text)
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruSocietyLayoutPlan(Base):
    """One row per SOCIETY (not per unit) — a society/site layout plan
    document, design doc §54. Looked up by society_name (string match,
    same discipline as propguru_city_scores/propguru_locality_scores) since
    a layout plan is a property of the society, not any individual unit."""

    __tablename__ = "propguru_society_layout_plans"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    society_name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    micro_market_name: Mapped[str | None] = mapped_column(String(200))
    locality_name: Mapped[str | None] = mapped_column(String(200))
    city_name: Mapped[str | None] = mapped_column(String(100))
    document_key: Mapped[str] = mapped_column(String(500), nullable=False)
    document_type: Mapped[str] = mapped_column(String(20), default="image")
    extracted_exit_facing: Mapped[str | None] = mapped_column(String(30))
    extraction_confidence: Mapped[float | None] = mapped_column(Float)
    extraction_notes: Mapped[str | None] = mapped_column(Text)
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropguruRegistryRecord(Base):
    """One row per unit/address — registry data (status, maxima, last
    registered year/month), design doc §54. Deliberately nullable on every
    data column beyond the identifying ones — the user's own note: some
    columns genuinely don't apply to every unit (e.g. a never-registered
    new-construction unit has no registry_maxima/last_registry_year at
    all — that's a real state, not missing data)."""

    __tablename__ = "propguru_registry_records"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    inventory_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True, index=True)
    unit_number: Mapped[str | None] = mapped_column(String(50))
    society_name: Mapped[str | None] = mapped_column(String(200))
    sector: Mapped[str | None] = mapped_column(String(100))
    full_address: Mapped[str | None] = mapped_column(Text)
    # The registry's own status for this unit — Registered / Not Registered
    # / Pending / Not Applicable.
    status: Mapped[str | None] = mapped_column(String(50))
    registry_maxima: Mapped[float | None] = mapped_column(Float)
    last_registry_year: Mapped[int | None] = mapped_column(Integer)
    last_registry_month: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(20), default="synthetic")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Platform Memory / Stores (semantic RAG) ───────────────────────────────────


class MemoryStore(Base):
    """Logical knowledge base (slug-addressed). One store per domain/topic."""

    __tablename__ = "memory_stores"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    company: Mapped[str] = mapped_column(String(50), nullable=False, default="platform")
    memory_type: Mapped[str] = mapped_column(String(30), nullable=False, default="semantic")
    embedding_model: Mapped[str] = mapped_column(
        String(100), nullable=False, default="text-embedding-3-small"
    )
    chunk_size: Mapped[int] = mapped_column(Integer, nullable=False, default=512)
    chunk_overlap: Mapped[int] = mapped_column(Integer, nullable=False, default=64)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MemoryDocument(Base):
    """An uploaded knowledge document pending or approved for indexing."""

    __tablename__ = "memory_documents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    store_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memory_stores.id"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    source_type: Mapped[str] = mapped_column(String(30), nullable=False, default="text")
    raw_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # pending | approved | rejected
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", index=True)
    uploaded_by: Mapped[str] = mapped_column(String(100), nullable=False, default="system")
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejection_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ═══════════════════════════════════════════════════════════════════════════
# E902AI (SeekAlfred.ai) — Demand Forecasting domain
# See docs/e902ai-demand-forecasting-design.md.
#
# Two schemas, same boundary principle Propguru's propguru_inventory schema
# established (design doc §6.1): `e902ai_integration` mirrors external
# ERP/CRM systems (synthetic, in this POC — see design doc §11) and can be
# wholesale re-synced without touching anything this domain has authored;
# `public` (e902ai_* prefix, alongside every other domain) holds data this
# domain authors itself (client companies, users, holiday calendar, and —
# once Phase 2+ lands — forecast runs/lines).
#
# client_company_id is a SOFT reference on every table (no cross-schema/
# cross-table FK constraint) — same discipline as
# PropguruProperty.source_inventory_id — so a bad sync can never cascade
# into authored data via a DB-level constraint failure.
# ═══════════════════════════════════════════════════════════════════════════


class E902aiClientCompany(Base):
    """One row per FMCG company onboarded onto the platform (design doc §6.4).

    Distinct from the platform-level `companies_to_show` UI-visibility toggle
    (an env var controlling which DOMAIN's nav is shown) — this is genuine
    multi-tenant customer data, design doc §4.
    """

    __tablename__ = "e902ai_client_company"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    industry_vertical: Mapped[str] = mapped_column(String(100), nullable=False, default="FMCG")
    primary_contact_email: Mapped[str | None] = mapped_column(String(255))
    timezone: Mapped[str] = mapped_column(String(50), nullable=False, default="UTC")
    forecast_granularity: Mapped[str] = mapped_column(String(20), nullable=False, default="weekly")
    api_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class E902aiUser(Base):
    """A user belonging to exactly one client company (design doc §6.4)."""

    __tablename__ = "e902ai_user"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("e902ai_client_company.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(30), nullable=False, default="demand_planner")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("client_company_id", "email", name="uq_e902ai_user_company_email"),
    )


class E902aiHolidayCalendar(Base):
    """Ops-managed holiday/demand-impact reference data (design doc §6.3) —
    NOT ERP-sourced, lives in `public` alongside every other authored table."""

    __tablename__ = "e902ai_holiday_calendar"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    country: Mapped[str] = mapped_column(String(100), nullable=False)
    holiday_date: Mapped[date] = mapped_column(Date, nullable=False)
    holiday_name: Mapped[str] = mapped_column(String(200), nullable=False)
    demand_impact_hint: Mapped[str] = mapped_column(String(20), nullable=False, default="neutral")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationProduct(Base):
    """SKU master, mirrored from a simulated ERP sync (design doc §6.2/§11)."""

    __tablename__ = "product"
    __table_args__ = (
        UniqueConstraint("client_company_id", "sku_code", name="uq_e902ai_product_company_sku"),
        {"schema": "e902ai_integration"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    sku_code: Mapped[str] = mapped_column(String(50), nullable=False)
    sku_name: Mapped[str | None] = mapped_column(String(255))
    category: Mapped[str | None] = mapped_column(String(100))
    subcategory: Mapped[str | None] = mapped_column(String(100))
    brand: Mapped[str | None] = mapped_column(String(100))
    unit_of_measure: Mapped[str | None] = mapped_column(String(20))
    case_pack_size: Mapped[int | None] = mapped_column(Integer)
    launch_date: Mapped[date | None] = mapped_column(Date)
    discontinuation_date: Mapped[date | None] = mapped_column(Date)
    source_system: Mapped[str] = mapped_column(String(50), nullable=False, default="synthetic")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationLocation(Base):
    """Plant / distribution center / manufacturing partner master (design doc §6.2)."""

    __tablename__ = "location"
    __table_args__ = (
        UniqueConstraint(
            "client_company_id", "location_code", name="uq_e902ai_location_company_code"
        ),
        {"schema": "e902ai_integration"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    location_code: Mapped[str] = mapped_column(String(50), nullable=False)
    location_name: Mapped[str | None] = mapped_column(String(255))
    location_type: Mapped[str | None] = mapped_column(String(30))
    region: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str | None] = mapped_column(String(100))
    source_system: Mapped[str] = mapped_column(String(50), nullable=False, default="synthetic")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationCustomer(Base):
    """Sales hierarchy leaf — distributor/account/retail chain (design doc §6.2)."""

    __tablename__ = "customer"
    __table_args__ = (
        UniqueConstraint(
            "client_company_id", "customer_code", name="uq_e902ai_customer_company_code"
        ),
        {"schema": "e902ai_integration"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    customer_code: Mapped[str] = mapped_column(String(50), nullable=False)
    customer_name: Mapped[str | None] = mapped_column(String(255))
    channel: Mapped[str | None] = mapped_column(String(30))
    sales_org: Mapped[str | None] = mapped_column(String(100))
    region: Mapped[str | None] = mapped_column(String(100))
    source_system: Mapped[str] = mapped_column(String(50), nullable=False, default="synthetic")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationSalesHistory(Base):
    """Historical sales signal — the core input to every forecasting agent
    (design doc §6.2). `customer_code` nullable = an all-channel aggregate row."""

    __tablename__ = "sales_history"
    __table_args__ = (
        UniqueConstraint(
            "client_company_id",
            "sku_code",
            "location_code",
            "customer_code",
            "period",
            name="uq_e902ai_sales_history_natural_key",
        ),
        {"schema": "e902ai_integration"},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    sku_code: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    location_code: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    customer_code: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    period: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    units_sold: Mapped[float | None] = mapped_column(Float)
    net_revenue: Mapped[float | None] = mapped_column(Float)
    list_price: Mapped[float | None] = mapped_column(Float)
    promo_flag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source_system: Mapped[str] = mapped_column(String(50), nullable=False, default="synthetic")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationPromotion(Base):
    """Planned/historical promotional events (design doc §6.2)."""

    __tablename__ = "promotion"
    __table_args__ = {"schema": "e902ai_integration"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    sku_code: Mapped[str | None] = mapped_column(String(50))
    category: Mapped[str | None] = mapped_column(String(100))
    location_code: Mapped[str | None] = mapped_column(String(50))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    promo_type: Mapped[str | None] = mapped_column(String(30))
    discount_pct: Mapped[float | None] = mapped_column(Float)
    source_system: Mapped[str] = mapped_column(String(50), nullable=False, default="synthetic")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiIntegrationSyncRun(Base):
    """Audit log for every simulated ERP/CRM sync (design doc §6.2/§11.3) —
    same shape as PropguruInventorySyncRun."""

    __tablename__ = "sync_run"
    __table_args__ = {"schema": "e902ai_integration"}

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    source_system: Mapped[str] = mapped_column(String(50), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rows_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_upserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    triggered_by: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class E902aiForecastRun(Base):
    """One row per forecast cycle (design doc §6.5, §13 Phase 2/3).
    `status` values: pending -> running (AI pipeline executing) ->
    review (exceptions awaiting analyst decision at /approvals) |
    approved (nothing needed review, or the analyst approved the batched
    HITL proposal) | rejected | failed. `baseline_ready` (Phase 2, no AI
    pipeline run yet) is also valid and is the state "execute" starts from.
    `grader_flags`/`verification_retries` mirror
    PropguruEvaluationReport's own verification-loop columns."""

    __tablename__ = "e902ai_forecast_run"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    period_start: Mapped[str] = mapped_column(String(10), nullable=False)
    period_end: Mapped[str] = mapped_column(String(10), nullable=False)
    horizon_periods: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    triggered_by: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    baseline_method: Mapped[str | None] = mapped_column(String(50))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    total_lines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_approved_lines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    exception_lines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    grader_flags: Mapped[list | None] = mapped_column(JSONB)
    verification_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class E902aiForecastLine(Base):
    """SKU x location x period forecast, one row per combination (design
    doc §6.5). `statistical_baseline_units` is always populated by the
    deterministic Phase 2 step, before any agent exists to touch the row;
    `ai_adjusted_units` stays null until a Phase 3 agent proposes an
    adjustment. `source="system"` is a Phase-2-only addition to the
    original agent|analyst vocabulary — a plain deterministic computation
    is neither."""

    __tablename__ = "e902ai_forecast_line"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    forecast_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("e902ai_forecast_run.id"), nullable=False, index=True
    )
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    sku_code: Mapped[str] = mapped_column(String(50), nullable=False)
    location_code: Mapped[str] = mapped_column(String(50), nullable=False)
    period: Mapped[str] = mapped_column(String(10), nullable=False)
    statistical_baseline_units: Mapped[float | None] = mapped_column(Float)
    ai_adjusted_units: Mapped[float | None] = mapped_column(Float)
    final_units: Mapped[float | None] = mapped_column(Float)
    confidence: Mapped[str | None] = mapped_column(String(20))
    adjustment_reasoning: Mapped[str | None] = mapped_column(Text)
    review_status: Mapped[str] = mapped_column(String(20), nullable=False, default="auto_approved")
    exception_reason: Mapped[str | None] = mapped_column(String(50))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("e902ai_user.id")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint(
            "forecast_run_id",
            "sku_code",
            "location_code",
            "period",
            name="uq_e902ai_forecast_line_natural_key",
        ),
    )


class E902aiForecastAccuracy(Base):
    """One row per forecast line once its (simulated) actual sales arrive
    (design doc §6.5/§7.5, §13 Phase 5). Deliberately minimal — only the
    real, once-known fact (`actual_units`) is persisted; MAPE/WAPE/bias/FVA
    are all DERIVED metrics computed fresh on every read
    (e902ai_forecast_accuracy.py) rather than stored here, so there is
    never a second, potentially-drifting copy of those formulas (the same
    "single source of truth" discipline as Propguru's own normalization
    formula, CLAUDE.md hard stop #3)."""

    __tablename__ = "e902ai_forecast_accuracy"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    client_company_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, index=True
    )
    forecast_line_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("e902ai_forecast_line.id"), nullable=False, unique=True
    )
    actual_units: Mapped[float] = mapped_column(Float, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MemoryChunk(Base):
    """A text chunk with its pgvector embedding for cosine similarity search."""

    __tablename__ = "memory_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memory_documents.id"), nullable=False, index=True
    )
    store_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("memory_stores.id"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # vector(1536) — added via pgvector; declared as Column (not Mapped) for compatibility
    embedding = Column(_VECTOR_TYPE) if _VECTOR_TYPE is not None else Column(Text, nullable=True)
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chunk_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
