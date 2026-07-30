"""Add propguru_inventory schema with reference + sync_runs tables (Phase 1 of
docs/propguru-inventory-evaluation-design.md).

A dedicated Postgres schema, isolated from `public` (Propguru's own authored
domain tables) — see design doc §3.1 for the bounded-context rationale. No
duplicate-resolution columns yet (those land in Phase 2, migration 023+).

Revision ID: 022
Revises: 021
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "022"
down_revision: Union[str, None] = "021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS propguru_inventory")

    op.create_table(
        "reference",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("inventory_id", sa.String(50), nullable=False),
        sa.Column("inventory_name", sa.String(255), nullable=True),
        sa.Column("inventory_description", sa.Text, nullable=True),
        sa.Column("flat_number", sa.String(255), nullable=True),
        sa.Column("floor_number", sa.Integer, nullable=True),
        sa.Column("total_floor", sa.Integer, nullable=True),
        sa.Column("initial_customer_asking_price", sa.Float, nullable=True),
        sa.Column("poc_type_id", sa.Integer, nullable=True),
        sa.Column("poc_type_name", sa.String(50), nullable=True),
        sa.Column("society_name_id", sa.Integer, nullable=True),
        sa.Column("society_name", sa.String(255), nullable=True),
        sa.Column("builder", sa.String(255), nullable=True),
        sa.Column("society_age_years", sa.Integer, nullable=True),
        sa.Column("acres_99_listing_url", sa.String(200), nullable=True),
        sa.Column("society_tower_id", sa.Integer, nullable=True),
        sa.Column("locality_name", sa.String(255), nullable=True),
        sa.Column("micro_market_name", sa.String(255), nullable=True),
        sa.Column("city_name", sa.String(255), nullable=True),
        sa.Column("inventory_status_id", sa.Integer, nullable=True),
        sa.Column("inventory_status_name", sa.String(70), nullable=True),
        sa.Column("is_duplicate", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("valuation_blocked_reason", sa.Text, nullable=True),
        sa.Column("mysql_updated_at", sa.DateTime(timezone=False), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("sync_status", sa.String(20), nullable=False, server_default="synced"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        schema="propguru_inventory",
    )
    op.create_index(
        "ix_propguru_inventory_reference_inventory_id",
        "reference",
        ["inventory_id"],
        unique=True,
        schema="propguru_inventory",
    )

    op.create_table(
        "sync_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rows_seen", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rows_upserted", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rows_failed", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("triggered_by", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_table("sync_runs", schema="propguru_inventory")
    op.drop_index(
        "ix_propguru_inventory_reference_inventory_id",
        table_name="reference",
        schema="propguru_inventory",
    )
    op.drop_table("reference", schema="propguru_inventory")
    op.execute("DROP SCHEMA IF EXISTS propguru_inventory")
