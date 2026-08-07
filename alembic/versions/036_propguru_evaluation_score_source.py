"""Add source_url/source_title/source_excerpt to propguru_evaluation_scores.

User request: "for all the derived/searched/scraped values shown [on the
evaluation page] I want the source to be shown as evidence." Every derived
score today (web-search-driven derive agents, deterministic geocoded
LOCATION criteria) is saved with only a short `raw_value`/`notes` summary —
no structured citation an analyst can click through to verify. This mirrors
the exact pattern already proven for `propguru_inventory.enrichment`
(source_url/source_title/source_excerpt, migrations 032/033) — same three
columns, same nullable/optional shape, applied to evaluation scores instead.

Revision ID: 036
Revises: 035
Create Date: 2026-08-06
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "036"
down_revision: Union[str, None] = "035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "propguru_evaluation_scores", sa.Column("source_url", sa.String(500), nullable=True)
    )
    op.add_column(
        "propguru_evaluation_scores", sa.Column("source_title", sa.String(300), nullable=True)
    )
    op.add_column(
        "propguru_evaluation_scores", sa.Column("source_excerpt", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("propguru_evaluation_scores", "source_excerpt")
    op.drop_column("propguru_evaluation_scores", "source_title")
    op.drop_column("propguru_evaluation_scores", "source_url")
