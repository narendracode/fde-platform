"""Add `source_excerpt` to propguru_inventory.enrichment (design doc §49).

Real bug found live: `_validate_enrichment_society_match` (§43, extended by
§45's source_title) can only check a saved value's source_url and
source_title for the society name's distinguishing tokens. That's still a
real gap for a source whose URL AND title carry only the shared-brand name,
with the distinguishing sub-project fact sitting deeper in the page body —
confirmed live on a real developer listing page (birlaestates.com) whose
URL/title are generic "Birla Navya", but whose FAQ section (~4700 characters
into the page) explicitly answers "How many floors in each plot at Birla
Navya Gurugram?" naming Amoda specifically in the surrounding construction-
status section. This column lets a save carry a literal, verbatim excerpt of
supporting text (from a web_search snippet or a propguru_fetch_page_content
result) as a third place the guardrail can find every distinguishing word —
always a real excerpt, never a paraphrase, so it stays independently
auditable against source_url.

Revision ID: 033
Revises: 032
Create Date: 2026-08-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "033"
down_revision: Union[str, None] = "032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "enrichment",
        sa.Column("source_excerpt", sa.Text(), nullable=True),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_column("enrichment", "source_excerpt", schema="propguru_inventory")
