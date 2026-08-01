"""Add `found` flag to propguru_evaluation_scores (design doc §32).

Same pattern as migration 029 (propguru_inventory.enrichment), applied to the
sibling problem: distinguishes "this criterion was genuinely attempted and no
supporting data existed" (found=false, score=null — a real, persisted
exclusion) from "never attempted" (no row at all) and from a real, found
value (found=true, the default for every pre-existing row — score stays
whatever it already was, including old neutral-default values, which become
permanently indistinguishable from real data going forward; this is an
accepted clean break, not backfilled).

`score` itself needs no migration — already nullable since 018_propguru_evaluation.py.

Revision ID: 030
Revises: 029
Create Date: 2026-08-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "030"
down_revision: Union[str, None] = "029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "propguru_evaluation_scores",
        sa.Column("found", sa.Boolean, nullable=False, server_default="true"),
    )


def downgrade() -> None:
    op.drop_column("propguru_evaluation_scores", "found")
