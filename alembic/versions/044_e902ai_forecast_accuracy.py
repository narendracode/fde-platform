"""E902AI Phase 5 — forecast accuracy tracking
(docs/e902ai-demand-forecasting-design.md §6.5/§7.5/§13 Phase 5).

Deliberately minimal — only actual_units is persisted per line; MAPE/
WAPE/bias/FVA are computed fresh on every read (e902ai_forecast_accuracy.py)
rather than stored, avoiding a second, potentially-drifting copy of those
formulas.

Revision ID: 044
Revises: 043
Create Date: 2026-08-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "044"
down_revision: Union[str, None] = "043"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "e902ai_forecast_accuracy",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("forecast_line_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("e902ai_forecast_line.id"), nullable=False),
        sa.Column("actual_units", sa.Float, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_e902ai_forecast_accuracy_client_company_id", "e902ai_forecast_accuracy", ["client_company_id"]
    )
    op.create_unique_constraint(
        "uq_e902ai_forecast_accuracy_forecast_line_id", "e902ai_forecast_accuracy", ["forecast_line_id"]
    )


def downgrade() -> None:
    op.drop_table("e902ai_forecast_accuracy")
