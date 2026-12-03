"""Initial multi-tenant schema.

Creates organizations, users, memberships, invitations, api_keys, usage_events and
the org-scoped assessments / document tables.

Legacy path: databases created by the pre-SaaS app (SQLite, no alembic_version)
already have assessments / document_sets / documents. For those we add org_id and
is_public in place, create a "demo" organization, and assign every existing row to
it, so old share links keep working.

Revision ID: 0001_initial_multitenant
Revises:
Create Date: 2026-12-03
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0001_initial_multitenant"
down_revision = None
branch_labels = None
depends_on = None

DEMO_SLUG = "demo"


def _ts():
    return sa.DateTime()


def _create_saas_tables() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("plan_tier", sa.String(20), nullable=False, server_default="free"),
        sa.Column("stripe_customer_id", sa.String(255)),
        sa.Column("stripe_subscription_id", sa.String(255)),
        sa.Column("subscription_status", sa.String(32), nullable=False, server_default="active"),
        sa.Column("monthly_assessment_limit", sa.Integer, nullable=False, server_default="3"),
        sa.Column("seat_limit", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", _ts(), nullable=False),
        sa.UniqueConstraint("slug", name="uq_organizations_slug"),
    )
    op.create_index("ix_organizations_stripe_customer_id", "organizations", ["stripe_customer_id"])
    op.create_index(
        "ix_organizations_stripe_subscription_id", "organizations", ["stripe_subscription_id"]
    )

    op.create_table(
        "users",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(200)),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", _ts(), nullable=False),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    op.create_table(
        "memberships",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("role", sa.String(16), nullable=False, server_default="member"),
        sa.Column("created_at", _ts(), nullable=False),
        sa.UniqueConstraint("org_id", "user_id", name="uq_memberships_org_user"),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'member', 'viewer')", name="ck_memberships_role"
        ),
    )
    op.create_index("ix_memberships_org_id", "memberships", ["org_id"])
    op.create_index("ix_memberships_user_id", "memberships", ["user_id"])

    op.create_table(
        "invitations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="member"),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("invited_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("expires_at", _ts(), nullable=False),
        sa.Column("accepted_at", _ts()),
        sa.Column("created_at", _ts(), nullable=False),
        sa.UniqueConstraint("token_hash", name="uq_invitations_token_hash"),
        sa.CheckConstraint(
            "role IN ('owner', 'admin', 'member', 'viewer')", name="ck_invitations_role"
        ),
    )
    op.create_index("ix_invitations_org_id", "invitations", ["org_id"])

    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("key_prefix", sa.String(24), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("created_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("last_used_at", _ts()),
        sa.Column("revoked_at", _ts()),
        sa.Column("created_at", _ts(), nullable=False),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )
    op.create_index("ix_api_keys_org_id", "api_keys", ["org_id"])

    op.create_table(
        "usage_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(36),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("assessment_id", sa.String(36)),
        sa.Column("metadata_json", sa.JSON),
        sa.Column("created_at", _ts(), nullable=False),
    )
    op.create_index(
        "ix_usage_events_org_type_created", "usage_events", ["org_id", "event_type", "created_at"]
    )


def _create_tenant_tables_fresh() -> None:
    org_fk = sa.ForeignKey("organizations.id", ondelete="CASCADE")
    op.create_table(
        "assessments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), org_fk, nullable=False),
        sa.Column("created_by", sa.String(36)),
        sa.Column("is_public", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("company_name", sa.Text),
        sa.Column("industry", sa.Text),
        sa.Column("company_size", sa.Text),
        sa.Column("role_title", sa.Text),
        sa.Column("primary_systems", sa.Text),
        sa.Column("constraints", sa.Text),
        sa.Column("success_metric", sa.Text),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("report_json", sa.Text),
        sa.Column("error", sa.Text),
        sa.Column("share_token", sa.Text),
        sa.Column("checklist_json", sa.Text),
        sa.Column("document_set_id", sa.Text),
        sa.UniqueConstraint("share_token", name="uq_assessments_share_token"),
    )
    op.create_table(
        "document_sets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
    )
    op.create_table(
        "documents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "set_id",
            sa.String(36),
            sa.ForeignKey("document_sets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("filename", sa.Text, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("char_count", sa.Integer, nullable=False),
        sa.Column("chunks_json", sa.Text, nullable=False),
    )


def _upgrade_legacy_tables(bind, existing: set[str]) -> None:
    """Pre-SaaS SQLite file: add tenant columns in place and backfill the demo org."""
    demo_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    bind.execute(
        sa.text(
            "INSERT INTO organizations (id, name, slug, plan_tier, subscription_status, "
            "monthly_assessment_limit, seat_limit, created_at) "
            "VALUES (:id, 'Demo workspace', :slug, 'free', 'active', 3, 1, :now)"
        ),
        {"id": demo_id, "slug": DEMO_SLUG, "now": now},
    )
    insp = sa.inspect(bind)

    def cols(table: str) -> set[str]:
        return {c["name"] for c in insp.get_columns(table)}

    if "assessments" in existing:
        have = cols("assessments")
        for name, col in (
            ("checklist_json", sa.Column("checklist_json", sa.Text)),
            ("document_set_id", sa.Column("document_set_id", sa.Text)),
            ("org_id", sa.Column("org_id", sa.String(36))),
            ("created_by", sa.Column("created_by", sa.String(36))),
            (
                "is_public",
                sa.Column("is_public", sa.Boolean, nullable=False, server_default=sa.true()),
            ),
        ):
            if name not in have:
                op.add_column("assessments", col)
        bind.execute(sa.text("UPDATE assessments SET org_id = :d WHERE org_id IS NULL"), {"d": demo_id})
    if "document_sets" in existing:
        if "org_id" not in cols("document_sets"):
            op.add_column("document_sets", sa.Column("org_id", sa.String(36)))
        bind.execute(sa.text("UPDATE document_sets SET org_id = :d WHERE org_id IS NULL"), {"d": demo_id})
    else:
        op.create_table(
            "document_sets",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("org_id", sa.String(36)),
            sa.Column("created_at", sa.Text, nullable=False),
        )
    if "documents" in existing:
        if "org_id" not in cols("documents"):
            op.add_column("documents", sa.Column("org_id", sa.String(36)))
        bind.execute(sa.text("UPDATE documents SET org_id = :d WHERE org_id IS NULL"), {"d": demo_id})
    else:
        op.create_table(
            "documents",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("set_id", sa.String(36), sa.ForeignKey("document_sets.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("org_id", sa.String(36)),
            sa.Column("label", sa.Text, nullable=False),
            sa.Column("filename", sa.Text, nullable=False),
            sa.Column("created_at", sa.Text, nullable=False),
            sa.Column("char_count", sa.Integer, nullable=False),
            sa.Column("chunks_json", sa.Text, nullable=False),
        )


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    _create_saas_tables()
    if "assessments" in existing:
        _upgrade_legacy_tables(bind, existing)
    else:
        _create_tenant_tables_fresh()
    op.create_index("ix_assessments_org_created", "assessments", ["org_id", "created_at"])
    op.create_index("ix_document_sets_org_id", "document_sets", ["org_id"])
    op.create_index("ix_documents_set_id", "documents", ["set_id"])
    op.create_index("ix_documents_org_id", "documents", ["org_id"])


def downgrade() -> None:
    op.drop_index("ix_documents_org_id", table_name="documents")
    op.drop_index("ix_documents_set_id", table_name="documents")
    op.drop_index("ix_document_sets_org_id", table_name="document_sets")
    op.drop_index("ix_assessments_org_created", table_name="assessments")
    for table in (
        "documents",
        "document_sets",
        "assessments",
        "usage_events",
        "api_keys",
        "invitations",
        "memberships",
        "users",
        "organizations",
    ):
        op.drop_table(table)
