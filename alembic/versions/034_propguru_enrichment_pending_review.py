"""Add pending-review + rejected-source-memory columns to
propguru_inventory.enrichment (design doc §51).

User request: when a code-level guardrail (§42 domain check, §43/§45/§49
society-match check) rejects an agent's honestly-proposed value, the
proposal was previously discarded entirely — only "not found" survived.
Real example that prompted this: a genuine 99acres listing for the user's
own unit, submitted by a third party with the CRM/site listing just saying
"Birla Navya 63A" instead of "Birla Navya Amoda 2, 63A" — the guardrail
correctly can't tell this apart from a listing for a genuinely different
Birla Navya property, but the user, as the actual owner, can. Rather than
silently discarding a plausible-but-unconfirmed proposal, it's now
persisted as a "pending review" item an analyst can explicitly approve or
reject — turning a silent guardrail rejection into a HITL decision point,
the same discipline the platform already applies to AgentAction proposals
elsewhere. `rejected_source_urls` remembers an explicit reject decision so
a future re-enrichment run doesn't re-surface the identical source for
another round of review.

Revision ID: 034
Revises: 033
Create Date: 2026-08-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "034"
down_revision: Union[str, None] = "033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "enrichment",
        sa.Column("pending_value", sa.Text(), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_confidence", sa.Float(), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_source_url", sa.String(length=500), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_source_title", sa.String(length=300), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_source_excerpt", sa.Text(), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_reason", sa.String(length=300), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("pending_since", sa.DateTime(timezone=True), nullable=True),
        schema="propguru_inventory",
    )
    op.add_column(
        "enrichment",
        sa.Column("rejected_source_urls", sa.JSON(), nullable=True),
        schema="propguru_inventory",
    )


def downgrade() -> None:
    op.drop_column("enrichment", "rejected_source_urls", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_since", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_reason", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_source_excerpt", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_source_title", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_source_url", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_confidence", schema="propguru_inventory")
    op.drop_column("enrichment", "pending_value", schema="propguru_inventory")
