"""E902AI Phase 2 — forecast run + forecast line tables
(docs/e902ai-demand-forecasting-design.md §6.5/§13 Phase 2).

Deterministic statistical baseline only, no AI pipeline yet — see the
ORM docstrings on E902aiForecastRun/E902aiForecastLine for the status/
source vocabulary this phase adds ("baseline_ready"/"system") ahead of
what design doc §6.5 originally specified for the eventual AI pipeline.

Revision ID: 042
Revises: 041
Create Date: 2026-08-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "042"
down_revision: Union[str, None] = "041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "e902ai_forecast_run",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("period_start", sa.String(10), nullable=False),
        sa.Column("period_end", sa.String(10), nullable=False),
        sa.Column("horizon_periods", sa.Integer, nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("triggered_by", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("baseline_method", sa.String(50), nullable=True),
        sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("total_lines", sa.Integer, nullable=False, server_default="0"),
        sa.Column("auto_approved_lines", sa.Integer, nullable=False, server_default="0"),
        sa.Column("exception_lines", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_e902ai_forecast_run_client_company_id", "e902ai_forecast_run", ["client_company_id"]
    )

    op.create_table(
        "e902ai_forecast_line",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("forecast_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("e902ai_forecast_run.id"), nullable=False),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku_code", sa.String(50), nullable=False),
        sa.Column("location_code", sa.String(50), nullable=False),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("statistical_baseline_units", sa.Float, nullable=True),
        sa.Column("ai_adjusted_units", sa.Float, nullable=True),
        sa.Column("final_units", sa.Float, nullable=True),
        sa.Column("confidence", sa.String(20), nullable=True),
        sa.Column("adjustment_reasoning", sa.Text, nullable=True),
        sa.Column("review_status", sa.String(20), nullable=False, server_default="auto_approved"),
        sa.Column("reviewed_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("e902ai_user.id"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("source", sa.String(20), nullable=False, server_default="system"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint(
            "forecast_run_id", "sku_code", "location_code", "period",
            name="uq_e902ai_forecast_line_natural_key",
        ),
    )
    op.create_index("ix_e902ai_forecast_line_forecast_run_id", "e902ai_forecast_line", ["forecast_run_id"])
    op.create_index("ix_e902ai_forecast_line_client_company_id", "e902ai_forecast_line", ["client_company_id"])


def downgrade() -> None:
    op.drop_table("e902ai_forecast_line")
    op.drop_table("e902ai_forecast_run")
