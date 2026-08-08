"""E902AI (SeekAlfred.ai) demand-forecasting domain — Phase 0/1 schema
(docs/e902ai-demand-forecasting-design.md).

Two schemas, same boundary principle as propguru_inventory (design doc
§6.1): `e902ai_integration` mirrors simulated ERP/CRM syncs (product,
location, customer, sales_history, promotion, sync_run); `public`
(e902ai_* prefix) holds data this domain authors itself (client_company,
user, holiday_calendar).

Revision ID: 041
Revises: 040
Create Date: 2026-08-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "041"
down_revision: Union[str, None] = "040"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── public schema — authored domain data ────────────────────────────
    op.create_table(
        "e902ai_client_company",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("industry_vertical", sa.String(100), nullable=False, server_default="FMCG"),
        sa.Column("primary_contact_email", sa.String(255), nullable=True),
        sa.Column("timezone", sa.String(50), nullable=False, server_default="UTC"),
        sa.Column("forecast_granularity", sa.String(20), nullable=False, server_default="weekly"),
        sa.Column("api_key", sa.String(64), nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_unique_constraint("uq_e902ai_client_company_name", "e902ai_client_company", ["name"])
    op.create_index(
        "ix_e902ai_client_company_api_key", "e902ai_client_company", ["api_key"], unique=True
    )

    op.create_table(
        "e902ai_user",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("e902ai_client_company.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("role", sa.String(30), nullable=False, server_default="demand_planner"),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("client_company_id", "email", name="uq_e902ai_user_company_email"),
    )
    op.create_index("ix_e902ai_user_client_company_id", "e902ai_user", ["client_company_id"])

    op.create_table(
        "e902ai_holiday_calendar",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("country", sa.String(100), nullable=False),
        sa.Column("holiday_date", sa.Date, nullable=False),
        sa.Column("holiday_name", sa.String(200), nullable=False),
        sa.Column("demand_impact_hint", sa.String(20), nullable=False, server_default="neutral"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )
    op.create_index(
        "ix_e902ai_holiday_calendar_client_company_id", "e902ai_holiday_calendar", ["client_company_id"]
    )

    # ── e902ai_integration schema — simulated ERP/CRM mirror ────────────
    op.execute("CREATE SCHEMA IF NOT EXISTS e902ai_integration")

    op.create_table(
        "product",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku_code", sa.String(50), nullable=False),
        sa.Column("sku_name", sa.String(255), nullable=True),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column("subcategory", sa.String(100), nullable=True),
        sa.Column("brand", sa.String(100), nullable=True),
        sa.Column("unit_of_measure", sa.String(20), nullable=True),
        sa.Column("case_pack_size", sa.Integer, nullable=True),
        sa.Column("launch_date", sa.Date, nullable=True),
        sa.Column("discontinuation_date", sa.Date, nullable=True),
        sa.Column("source_system", sa.String(50), nullable=False, server_default="synthetic"),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("client_company_id", "sku_code", name="uq_e902ai_product_company_sku"),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_product_client_company_id", "product", ["client_company_id"],
        schema="e902ai_integration",
    )

    op.create_table(
        "location",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("location_code", sa.String(50), nullable=False),
        sa.Column("location_name", sa.String(255), nullable=True),
        sa.Column("location_type", sa.String(30), nullable=True),
        sa.Column("region", sa.String(100), nullable=True),
        sa.Column("country", sa.String(100), nullable=True),
        sa.Column("source_system", sa.String(50), nullable=False, server_default="synthetic"),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("client_company_id", "location_code", name="uq_e902ai_location_company_code"),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_location_client_company_id", "location", ["client_company_id"],
        schema="e902ai_integration",
    )

    op.create_table(
        "customer",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("customer_code", sa.String(50), nullable=False),
        sa.Column("customer_name", sa.String(255), nullable=True),
        sa.Column("channel", sa.String(30), nullable=True),
        sa.Column("sales_org", sa.String(100), nullable=True),
        sa.Column("region", sa.String(100), nullable=True),
        sa.Column("source_system", sa.String(50), nullable=False, server_default="synthetic"),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint("client_company_id", "customer_code", name="uq_e902ai_customer_company_code"),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_customer_client_company_id", "customer", ["client_company_id"],
        schema="e902ai_integration",
    )

    op.create_table(
        "sales_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku_code", sa.String(50), nullable=False),
        sa.Column("location_code", sa.String(50), nullable=False),
        sa.Column("customer_code", sa.String(50), nullable=False, server_default=""),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("units_sold", sa.Float, nullable=True),
        sa.Column("net_revenue", sa.Float, nullable=True),
        sa.Column("list_price", sa.Float, nullable=True),
        sa.Column("promo_flag", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("source_system", sa.String(50), nullable=False, server_default="synthetic"),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.UniqueConstraint(
            "client_company_id", "sku_code", "location_code", "customer_code", "period",
            name="uq_e902ai_sales_history_natural_key",
        ),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_sales_history_client_company_id", "sales_history", ["client_company_id"],
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_sales_history_sku_code", "sales_history", ["sku_code"],
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_sales_history_location_code", "sales_history", ["location_code"],
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_sales_history_period", "sales_history", ["period"],
        schema="e902ai_integration",
    )

    op.create_table(
        "promotion",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sku_code", sa.String(50), nullable=True),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column("location_code", sa.String(50), nullable=True),
        sa.Column("start_date", sa.Date, nullable=False),
        sa.Column("end_date", sa.Date, nullable=False),
        sa.Column("promo_type", sa.String(30), nullable=True),
        sa.Column("discount_pct", sa.Float, nullable=True),
        sa.Column("source_system", sa.String(50), nullable=False, server_default="synthetic"),
        sa.Column("synced_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_promotion_client_company_id", "promotion", ["client_company_id"],
        schema="e902ai_integration",
    )

    op.create_table(
        "sync_run",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("client_company_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("source_system", sa.String(50), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rows_seen", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rows_upserted", sa.Integer, nullable=False, server_default="0"),
        sa.Column("rows_failed", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("triggered_by", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        schema="e902ai_integration",
    )
    op.create_index(
        "ix_e902ai_integration_sync_run_client_company_id", "sync_run", ["client_company_id"],
        schema="e902ai_integration",
    )


def downgrade() -> None:
    op.drop_table("sync_run", schema="e902ai_integration")
    op.drop_table("promotion", schema="e902ai_integration")
    op.drop_table("sales_history", schema="e902ai_integration")
    op.drop_table("customer", schema="e902ai_integration")
    op.drop_table("location", schema="e902ai_integration")
    op.drop_table("product", schema="e902ai_integration")
    op.execute("DROP SCHEMA IF EXISTS e902ai_integration")

    op.drop_table("e902ai_holiday_calendar")
    op.drop_table("e902ai_user")
    op.drop_table("e902ai_client_company")
