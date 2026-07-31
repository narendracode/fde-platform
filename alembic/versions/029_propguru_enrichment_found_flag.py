"""Add `found` flag to propguru_inventory.enrichment (design doc §30).

Distinguishes "searched, nothing there" (found=false, value=null — a real,
persisted attempt) from "never searched yet" (no row at all) and from a
genuinely found value (found=true, the default for every pre-existing row).
Lets the Inventory detail modal show all enrichable fields with an accurate
3-state status instead of only ever showing fields that happened to succeed,
and lets the enrichment agent know which fields it already tried and failed
on a prior run versus never having attempted at all.

Revision ID: 029
Revises: 028
Create Date: 2026-07-31
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "029"
down_revision: Union[str, None] = "028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "enrichment",
        sa.Column("found", sa.Boolean, nullable=False, server_default="true"),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_column("enrichment", "found", schema="propguru_inventory")
