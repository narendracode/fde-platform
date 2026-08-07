"""Add propguru_society_locations — a verified per-society location cache
(production-accuracy fix, "No-GO for production" bug report).

Free automated geocoders can't be unconditionally guaranteed to resolve
every society to building-exact precision — confirmed live that Nominatim
has no entry at all for a real, currently-selling development ("Birla Navya
Amoda 2"), nor even for the bare locality "Sector 63A" itself, in Gurugram.
Since every unit within a society shares the identical coordinate, the real
production answer is to verify a society's location ONCE (human-confirmed)
and reuse it for every property in that society forever, checked before any
automated geocoding attempt.

Revision ID: 038
Revises: 037
Create Date: 2026-08-06
"""

import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "038"
down_revision: Union[str, None] = "037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "propguru_society_locations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4),
        sa.Column("society_name", sa.String(200), nullable=False, unique=True),
        sa.Column("micro_market_name", sa.String(200), nullable=True),
        sa.Column("locality_name", sa.String(200), nullable=True),
        sa.Column("city_name", sa.String(100), nullable=True),
        sa.Column("latitude", sa.Float, nullable=False),
        sa.Column("longitude", sa.Float, nullable=False),
        sa.Column("verified_by", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            onupdate=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_propguru_society_locations_society_name",
        "propguru_society_locations",
        ["society_name"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_propguru_society_locations_society_name", table_name="propguru_society_locations"
    )
    op.drop_table("propguru_society_locations")
