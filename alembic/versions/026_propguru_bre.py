"""Business Rule Engine tables — propguru_bre_rules, propguru_bre_rule_applications
(Phase 6 of docs/propguru-inventory-evaluation-design.md §6 / §11).

Propguru-scoped by deliberate choice — not the generic company-scoped store
docs/bre-design.md separately proposes (the two designs were not merged; see
design doc §9.7 / §11 Phase 6 for the reconciliation decision).

Revision ID: 026
Revises: 025
Create Date: 2026-07-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "026"
down_revision: Union[str, None] = "025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "propguru_bre_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("rule_code", sa.String(20), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("scope", sa.String(50), nullable=False),
        sa.Column("condition_field", sa.String(100), nullable=False),
        sa.Column("condition_operator", sa.String(20), nullable=False),
        sa.Column("condition_value", sa.String(200), nullable=True),
        sa.Column("effect_type", sa.String(20), nullable=False),
        sa.Column("effect_value", sa.Float, nullable=True),
        sa.Column("effect_confidence", sa.String(20), nullable=True),
        sa.Column("priority", sa.Integer, nullable=False, server_default="100"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_propguru_bre_rules_rule_code", "propguru_bre_rules", ["rule_code"], unique=True
    )

    op.create_table(
        "propguru_bre_rule_applications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("propguru_evaluation_reports.id"),
            nullable=False,
        ),
        sa.Column(
            "rule_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("propguru_bre_rules.id"),
            nullable=True,
        ),
        sa.Column("rule_code", sa.String(20), nullable=False),
        sa.Column("condition_snapshot", sa.Text, nullable=True),
        sa.Column("effect_applied", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_propguru_bre_rule_applications_report_id",
        "propguru_bre_rule_applications",
        ["report_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_propguru_bre_rule_applications_report_id",
        table_name="propguru_bre_rule_applications",
    )
    op.drop_table("propguru_bre_rule_applications")
    op.drop_index("ix_propguru_bre_rules_rule_code", table_name="propguru_bre_rules")
    op.drop_table("propguru_bre_rules")
