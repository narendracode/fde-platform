"""Phase 9 of docs/propguru-inventory-evaluation-design.md §5.3/§11:

- `builder` column on propguru_properties (needed by the new builder-reputation
  scorer agent — builder name lives on the inventory mirror, not the property
  record agents actually read, until now).
- `propguru_city_scores` / `propguru_locality_scores` — Ops-managed area-grain
  reference master data (city_score, weather_score, locality_score,
  pet_friendly_index), same spirit as propguru_market_comps. Deliberately NOT
  scored via propguru_evaluation_criteria — these don't vary per deal within
  the same city/locality, so recomputing them per evaluation would be wasteful
  (see design doc §5.3).

Revision ID: 028
Revises: 027
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "028"
down_revision: Union[str, None] = "027"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("propguru_properties", sa.Column("builder", sa.String(255), nullable=True))

    op.create_table(
        "propguru_city_scores",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("city_name", sa.String(100), nullable=False),
        sa.Column("city_score", sa.Float, nullable=True),
        sa.Column("weather_score", sa.Float, nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ux_propguru_city_scores_city_name", "propguru_city_scores", ["city_name"], unique=True
    )

    op.create_table(
        "propguru_locality_scores",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("locality_name", sa.String(150), nullable=False),
        sa.Column("city_name", sa.String(100), nullable=True),
        sa.Column("locality_score", sa.Float, nullable=True),
        sa.Column("pet_friendly_index", sa.Float, nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ux_propguru_locality_scores_locality_city",
        "propguru_locality_scores",
        ["locality_name", "city_name"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ux_propguru_locality_scores_locality_city", table_name="propguru_locality_scores")
    op.drop_table("propguru_locality_scores")
    op.drop_index("ux_propguru_city_scores_city_name", table_name="propguru_city_scores")
    op.drop_table("propguru_city_scores")
    op.drop_column("propguru_properties", "builder")
