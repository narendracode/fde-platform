"""Add duplicate-resolution columns to propguru_inventory.reference (Phase 2 of
docs/propguru-inventory-evaluation-design.md §11 / §3.5).

Computed at sync time, not sourced from MySQL — groups rows that share
(society_name_id, society_tower_id, flat_number) and picks exactly one
canonical submission per unit. See inventory.py's canonicalization logic.

Revision ID: 023
Revises: 022
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "023"
down_revision: Union[str, None] = "022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reference",
        sa.Column("duplicate_group_key", sa.String(120), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("is_canonical", sa.Boolean, nullable=False, server_default="true"),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("canonical_inventory_id", sa.String(50), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("canonical_selected_at", sa.DateTime(timezone=True), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "reference",
        sa.Column("canonical_selection_reason", sa.Text, nullable=True),
        schema="propguru_inventory",
    )
    op.create_index(
        "ix_propguru_inventory_reference_duplicate_group_key",
        "reference",
        ["duplicate_group_key"],
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_propguru_inventory_reference_duplicate_group_key",
        table_name="reference",
        schema="propguru_inventory",
    )
    op.drop_column("reference", "canonical_selection_reason", schema="propguru_inventory")
    op.drop_column("reference", "canonical_selected_at", schema="propguru_inventory")
    op.drop_column("reference", "canonical_inventory_id", schema="propguru_inventory")
    op.drop_column("reference", "is_canonical", schema="propguru_inventory")
    op.drop_column("reference", "duplicate_group_key", schema="propguru_inventory")
