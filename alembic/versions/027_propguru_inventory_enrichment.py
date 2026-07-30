"""Add propguru_inventory.enrichment table (Phase 7 of
docs/propguru-inventory-evaluation-design.md §5.2 / §11).

One row per (inventory_id, field_name) — never written by the mirror sync
(Phase 1), only by the enrichment agent/tool, so a low-confidence scrape is
always distinguishable from and never silently overwrites a real MySQL value.

Revision ID: 027
Revises: 026
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "027"
down_revision: Union[str, None] = "026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "enrichment",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("inventory_id", sa.String(50), nullable=False),
        sa.Column("field_name", sa.String(100), nullable=False),
        sa.Column("value", sa.Text, nullable=True),
        sa.Column("confidence", sa.Float, nullable=True),
        sa.Column("source_url", sa.String(500), nullable=True),
        # 99acres | housing | web_search | mysql_native
        sa.Column("source_type", sa.String(20), nullable=False, server_default="web_search"),
        sa.Column("scraped_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("verified_by_analyst", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        schema="propguru_inventory",
    )
    op.create_index(
        "ix_propguru_inventory_enrichment_inventory_id",
        "enrichment",
        ["inventory_id"],
        schema="propguru_inventory",
    )
    op.create_index(
        "ux_propguru_inventory_enrichment_field",
        "enrichment",
        ["inventory_id", "field_name"],
        unique=True,
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_index(
        "ux_propguru_inventory_enrichment_field", table_name="enrichment", schema="propguru_inventory"
    )
    op.drop_index(
        "ix_propguru_inventory_enrichment_inventory_id",
        table_name="enrichment",
        schema="propguru_inventory",
    )
    op.drop_table("enrichment", schema="propguru_inventory")
