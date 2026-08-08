"""E902AI Phase 3 — AI pipeline tracking columns
(docs/e902ai-demand-forecasting-design.md §7.2-7.4/§13 Phase 3).

`e902ai_forecast_run.grader_flags`/`verification_retries` mirror
`propguru_evaluation_reports`' own verification-loop columns — persisted
by the code grader (e902ai_verifier.py) so a run's grader history survives
past the Celery task's own lifetime.

`e902ai_forecast_line.exception_reason` records WHY a line was routed to
human review (large_deviation | low_confidence | promo_no_comp) — design
doc §7.3's review-by-exception thresholds — separate from
`adjustment_reasoning` (which explains the NUMBER, not the review routing).

Revision ID: 043
Revises: 042
Create Date: 2026-08-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "043"
down_revision: Union[str, None] = "042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "e902ai_forecast_run",
        sa.Column("grader_flags", postgresql.JSONB, nullable=True),
    )
    op.add_column(
        "e902ai_forecast_run",
        sa.Column("verification_retries", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "e902ai_forecast_line",
        sa.Column("exception_reason", sa.String(50), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("e902ai_forecast_line", "exception_reason")
    op.drop_column("e902ai_forecast_run", "verification_retries")
    op.drop_column("e902ai_forecast_run", "grader_flags")
