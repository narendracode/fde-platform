"""Mirror more real MySQL `inventories` columns into propguru_inventory.reference.

Design doc §35 — a user-reported bug ("bhk_id=6 means 3.5BHK, but enrichment
gives an inaccurate unit size") traced back to a much larger gap: nearly every
field this platform treats as "scraped, needs a web search" (toilet_id,
unit_size_id, exit_facing_id, balcony_facing_id, registry_status_id,
registry_maxima, last_registry_year, last_registry_month,
housing_listing_range, acre_99_listing_range, open_parking, covered_parking)
already exists as a real, deterministic column directly on MySQL
`inventories` (or one of its small lookup tables) — only 3 of the original 14
enrichment fields (total_floor, sunlight_score, builder) were ever actually
wired into the "mirror first, enrichment only if genuinely missing" pattern.
This migration adds the mirror columns needed to close that gap for the rest.

Also adds `bhk_id`/`bhk_name` (e.g. "3.5 BHK") — previously invisible data,
not part of the enrichment taxonomy at all, but the direct fix for
`propguru_properties.bedrooms` always being null on inventory-sourced
properties (a gap documented as unresolved since Phase 3).

No PII risk: every new column here is a structural/status/classification
attribute of the unit itself, from `inventories` or its own small lookup
tables — never `customers` or any financial table (same whitelist discipline
as every prior addition to this schema, design doc §3.2).

Revision ID: 031
Revises: 030
Create Date: 2026-08-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "031"
down_revision: Union[str, None] = "030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reference",
        sa.Column("bhk_id", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("bhk_name", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("mysql_unit_size_id", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("unit_size_sqft", sa.Float, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("toilet_type_id", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("toilet_type_name", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("exit_facing_id_mysql", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("exit_facing_name", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("balcony_facing_id_mysql", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("balcony_facing_name", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("registry_status_id_mysql", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("registry_status_name", sa.String(30), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("registry_maxima", sa.Float, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("last_registry_year", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("last_registry_month", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("housing_listing_range", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("acre_99_listing_range", sa.String(20), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("open_parking", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("covered_parking", sa.Integer, nullable=True),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    for col in (
        "covered_parking",
        "open_parking",
        "acre_99_listing_range",
        "housing_listing_range",
        "last_registry_month",
        "last_registry_year",
        "registry_maxima",
        "registry_status_name",
        "registry_status_id_mysql",
        "balcony_facing_name",
        "balcony_facing_id_mysql",
        "exit_facing_name",
        "exit_facing_id_mysql",
        "toilet_type_name",
        "toilet_type_id",
        "unit_size_sqft",
        "mysql_unit_size_id",
        "bhk_name",
        "bhk_id",
    ):
        op.drop_column("reference", col, schema="propguru_inventory")
