"""Add source_inventory_id to propguru_properties (Phase 3 of
docs/propguru-inventory-evaluation-design.md §11).

Soft reference only — deliberately no FK constraint to
propguru_inventory.reference.inventory_id, so re-syncs or schema changes in
the inventory mirror can never fail or cascade against propguru_properties
(see design doc §3.1 / §3.4 schema-boundary rationale).

Revision ID: 024
Revises: 023
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "024"
down_revision: Union[str, None] = "023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "propguru_properties",
        sa.Column("source_inventory_id", sa.String(50), nullable=True),
    )
    op.create_index(
        "ix_propguru_properties_source_inventory_id",
        "propguru_properties",
        ["source_inventory_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_propguru_properties_source_inventory_id", table_name="propguru_properties")
    op.drop_column("propguru_properties", "source_inventory_id")
