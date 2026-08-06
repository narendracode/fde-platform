"""New tables for document-derived + registry-derived enrichment (design
doc §54).

Customer intelligence: web scraping is fundamentally unreliable (often
simply unavailable) for 6 fields — balcony_facing_id, exit_facing_id,
last_registry_year, registry_maxima, registry_status_id, sunlight_score.
The real, authoritative sources for these are:
  1. Unit floor plan (layout) document/image -> balcony facing, sunlight
     direction (propguru_unit_floor_plans, one per unit/inventory).
  2. Society layout plan document/image -> exit facing
     (propguru_society_layout_plans, one per society).
  3. A registry database -> registry status, registry maxima, last
     registry year (propguru_registry_records, one per unit/address).

All three live in `public` (not `propguru_inventory`) — per the existing
schema-boundary principle (design doc §3.1), `propguru_inventory` is
strictly a read-only MIRROR of MySQL; these are independently-sourced
Propguru data (uploaded documents, a registry feed), so they belong with
the rest of Propguru's own authored domain tables. inventory_id columns
are soft references (String, no FK constraint) to
propguru_inventory.reference.inventory_id — same discipline already used
for propguru_properties.source_inventory_id (§3.4), since a cross-schema
hard FK with cascade would let a mirror re-sync affect authored data.

propguru_registry_records deliberately makes every data column (beyond the
identifying ones) nullable — the user's own note: "it is possible that
certain columns will not be applicable for different type of
addresses/units" (e.g. a never-registered new-construction unit has no
registry_maxima/last_registry_year at all, which is a real, valid state,
not missing data).

Revision ID: 035
Revises: 034
Create Date: 2026-08-06
"""

import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "035"
down_revision: Union[str, None] = "034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "propguru_unit_floor_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column("inventory_id", sa.String(length=50), nullable=False),
        sa.Column("document_key", sa.String(length=500), nullable=False),
        sa.Column("document_type", sa.String(length=20), nullable=False, server_default="image"),
        # Design doc §54.2 — the generic floor-plan drawing shows RELATIVE
        # balcony/room arrangement, not absolute compass facing (no north
        # arrow on a typical unit plan) — orientation_hint is the piece of
        # business context (unit numbering convention, sales handover doc,
        # tower orientation) a real analyst would combine with the image to
        # derive an absolute facing. Synthetic-data-generated for now.
        sa.Column("orientation_hint", sa.Text(), nullable=True),
        sa.Column("extracted_balcony_facing", sa.String(length=30), nullable=True),
        sa.Column("extracted_sunlight_direction", sa.Text(), nullable=True),
        sa.Column("extraction_confidence", sa.Float(), nullable=True),
        sa.Column("extraction_notes", sa.Text(), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_propguru_unit_floor_plans_inventory_id",
        "propguru_unit_floor_plans",
        ["inventory_id"],
        unique=True,  # one floor plan document per unit
    )

    op.create_table(
        "propguru_society_layout_plans",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column("society_name", sa.String(length=200), nullable=False),
        sa.Column("micro_market_name", sa.String(length=200), nullable=True),
        sa.Column("locality_name", sa.String(length=200), nullable=True),
        sa.Column("city_name", sa.String(length=100), nullable=True),
        sa.Column("document_key", sa.String(length=500), nullable=False),
        sa.Column("document_type", sa.String(length=20), nullable=False, server_default="image"),
        sa.Column("extracted_exit_facing", sa.String(length=30), nullable=True),
        sa.Column("extraction_confidence", sa.Float(), nullable=True),
        sa.Column("extraction_notes", sa.Text(), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_propguru_society_layout_plans_society_name",
        "propguru_society_layout_plans",
        ["society_name"],
        unique=True,  # one layout plan document per society
    )

    op.create_table(
        "propguru_registry_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column("inventory_id", sa.String(length=50), nullable=False),
        sa.Column("unit_number", sa.String(length=50), nullable=True),
        sa.Column("society_name", sa.String(length=200), nullable=True),
        sa.Column("sector", sa.String(length=100), nullable=True),
        sa.Column("full_address", sa.Text(), nullable=True),
        # The registry's own status for this unit — Registered / Not
        # Registered / Pending / Not Applicable. Nullable: a record can
        # exist (we know we looked) with no determinable status yet.
        sa.Column("status", sa.String(length=50), nullable=True),
        # Float, not Numeric/Decimal — matches every other money field in
        # this codebase (e.g. PropguruInventoryReference.initial_customer_asking_price).
        sa.Column("registry_maxima", sa.Float(), nullable=True),
        sa.Column("last_registry_year", sa.Integer(), nullable=True),
        sa.Column("last_registry_month", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False, server_default="synthetic"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_propguru_registry_records_inventory_id",
        "propguru_registry_records",
        ["inventory_id"],
        unique=True,  # one registry record per unit
    )


def downgrade() -> None:
    op.drop_index("ix_propguru_registry_records_inventory_id", table_name="propguru_registry_records")
    op.drop_table("propguru_registry_records")
    op.drop_index(
        "ix_propguru_society_layout_plans_society_name", table_name="propguru_society_layout_plans"
    )
    op.drop_table("propguru_society_layout_plans")
    op.drop_index("ix_propguru_unit_floor_plans_inventory_id", table_name="propguru_unit_floor_plans")
    op.drop_table("propguru_unit_floor_plans")
