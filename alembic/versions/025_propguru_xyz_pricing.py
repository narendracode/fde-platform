"""X/Y/Z pricing model on propguru_evaluation_reports (Phase 5 of
docs/propguru-inventory-evaluation-design.md §7 / §11).

Renames recommended_price -> price_ceiling_y (same acquisition-ceiling meaning,
same formula, just renamed per §7.4 — a real rename, not an aliased column,
since this is still a POC with no external consumers of the old field name).
Adds price_floor_x (acquisition floor) and listing_price_z (a preliminary
RESALE listing estimate — confirmed with the user to be a SEPARATE
transaction from the acquisition X/Y range, not a negotiation buffer on it).

Revision ID: 025
Revises: 024
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "025"
down_revision: Union[str, None] = "024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "propguru_evaluation_reports",
        "recommended_price",
        new_column_name="price_ceiling_y",
    )
    op.add_column(
        "propguru_evaluation_reports",
        sa.Column("price_floor_x", sa.Float, nullable=True),
    )
    op.add_column(
        "propguru_evaluation_reports",
        sa.Column("listing_price_z", sa.Float, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("propguru_evaluation_reports", "listing_price_z")
    op.drop_column("propguru_evaluation_reports", "price_floor_x")
    op.alter_column(
        "propguru_evaluation_reports",
        "price_ceiling_y",
        new_column_name="recommended_price",
    )
