"""Carpet-area and market-rate provenance columns (design doc / user
request, 2026-08-08).

propguru_properties.carpet_area_source — "mirror" | "bhk_default" |
"analyst", same small-marker pattern as geocode_precision (migration 037) —
tracks whether carpet_area_sqft came from real mirror/enrichment data, the
new BHK-default fallback table, or a manual correction.

propguru_market_comps.verified / .sources_consulted — most existing comps
are seed-time placeholder estimates (design doc §11 Phase 4), not real
market data; `verified=false` by default for every existing and future
seeded row. Only the new propguru-market-analyst research agent (diverse
multi-source web research) or a manual analyst correction sets it true.
The deterministic price-finalization endpoint refuses to price off an
unverified comp — the exact bug class (a seed-placeholder comp derived from
one unit's own asking price, reapplied against a separate area estimate,
~2.3x the real price) that prompted this whole change.

Revision ID: 040
Revises: 039
Create Date: 2026-08-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "040"
down_revision: Union[str, None] = "039"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "propguru_properties", sa.Column("carpet_area_source", sa.String(20), nullable=True)
    )
    op.add_column(
        "propguru_market_comps",
        sa.Column("verified", sa.Boolean, nullable=False, server_default="false"),
    )
    op.add_column("propguru_market_comps", sa.Column("sources_consulted", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("propguru_market_comps", "sources_consulted")
    op.drop_column("propguru_market_comps", "verified")
    op.drop_column("propguru_properties", "carpet_area_source")
