"""Add geocode_precision to propguru_properties (proximity-accuracy fix).

Real gap found live: a property's coordinates were re-derived at city-level
precision by the new regeocode endpoint (correctly honest, after the
plausibility-validation fix rejected a wrong-sector match) — but
pre_evaluate's "approximate — geocoded at X level" note on LOCATION scores
only fires when pre_evaluate's OWN self-healing retry did the geocoding in
that same call. A property that already has coordinates (set by a prior
regeocode, or a manual PATCH) skips that block entirely, so the coarse
precision was silently untracked and the resulting scores looked as
confidently precise as a real building-exact geocode. Persisting the
precision on the property itself, set by every code path that geocodes
(intake, self-healing retry, /regeocode, a manual correction), fixes this
for good.

Revision ID: 037
Revises: 036
Create Date: 2026-08-06
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "037"
down_revision: Union[str, None] = "036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "propguru_properties", sa.Column("geocode_precision", sa.String(20), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("propguru_properties", "geocode_precision")
