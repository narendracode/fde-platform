"""Add `source_title` to propguru_inventory.enrichment (design doc §45).

Real bug found live: `_validate_enrichment_society_match` (§43) can only ever
check a saved value's source_url for the society name's distinguishing
tokens. That's a real, structural gap for any source whose URL is opaque —
confirmed live for a YouTube video specifically about "Birla Navya Amoda 2"
(a real estate walkthrough, transcript literally stating "three covered car
parks with your unit") whose URL is just an opaque video ID
(youtube.com/watch?v=OD7-4a2Cg_s) with zero distinguishing text. A perfect,
on-topic, numeric source could never pass the guardrail on URL alone. This
column lets a save also carry the page/result TITLE (which `web_search`
results already include, e.g. "[3BHK • Birla Navya Amoda 2 | Sector 63A...]")
so the guardrail can accept a title-based match when the URL itself carries
no useful information — see _validate_enrichment_society_match's updated
signature.

Revision ID: 032
Revises: 031
Create Date: 2026-08-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "032"
down_revision: Union[str, None] = "031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "enrichment",
        sa.Column("source_title", sa.String(length=300), nullable=True),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_column("enrichment", "source_title", schema="propguru_inventory")
