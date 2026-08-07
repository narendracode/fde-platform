"""Add propguru_bhk_default_sizes — fallback carpet-area sizes by BHK
configuration (design doc / user request, 2026-08-08).

Direct fix for the exact class of bug that produced a real, live ₹0 base
price (design doc §32-era incident, OWNER2403 / Birla Navya Amoda 2, unit
2403): a property with no carpet_area_sqft at all from either the MySQL
mirror or a confident single-unit enrichment scrape had nothing to fall back
to, and the gap had to be closed by directly asking the user for a number.
This table gives create_deal_from_inventory (and pre_evaluate's self-healing
retry) a reasonable, Ops-editable starting point keyed by BHK configuration
instead — an analyst can always correct the specific property's
carpet_area_sqft afterward via PATCH /properties, exactly as before.

Seeded with reasonable, editable defaults via simulation.py's seed step
(same pattern as propguru_city_scores/propguru_locality_scores), not baked
into this migration — schema only here.

Revision ID: 039
Revises: 038
Create Date: 2026-08-08
"""

import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "039"
down_revision: Union[str, None] = "038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "propguru_bhk_default_sizes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column("bhk_value", sa.Float, nullable=False, unique=True),
        sa.Column("bhk_label", sa.String(length=20), nullable=False),
        sa.Column("default_carpet_sqft", sa.Float, nullable=False),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_propguru_bhk_default_sizes_bhk_value",
        "propguru_bhk_default_sizes",
        ["bhk_value"],
    )


def downgrade() -> None:
    op.drop_index("ix_propguru_bhk_default_sizes_bhk_value", table_name="propguru_bhk_default_sizes")
    op.drop_table("propguru_bhk_default_sizes")
