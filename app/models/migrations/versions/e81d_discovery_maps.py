"""Persist revision-scoped application discovery maps and screenshots.

Revision ID: e81ddiscovery
Revises: 170ccf749171
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "e81ddiscovery"
down_revision = "170ccf749171"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "environment_discoveries",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("project_id", pg.UUID(as_uuid=True), sa.ForeignKey("public.projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("environment_id", pg.UUID(as_uuid=True), sa.ForeignKey("public.environments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="queued"),
        sa.Column("progress", pg.JSONB(), nullable=False, server_default="{}"),
        sa.Column("usage", pg.JSONB(), nullable=False, server_default="{}"),
        sa.Column("application_map", pg.JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('queued','running','finished','failed','cancelled','interrupted','stale')",
            name="ck_environment_discoveries_status",
        ),
        sa.UniqueConstraint("request_id", name="uq_environment_discoveries_request_id"),
        schema="blindspot",
    )
    op.create_index("ix_blindspot_environment_discoveries_project_id", "environment_discoveries", ["project_id"], schema="blindspot")
    op.create_index("ix_blindspot_environment_discoveries_environment_id", "environment_discoveries", ["environment_id"], schema="blindspot")
    op.create_table(
        "discovery_evidence",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("environment_discovery_id", pg.UUID(as_uuid=True), sa.ForeignKey("blindspot.environment_discoveries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", pg.UUID(as_uuid=True), sa.ForeignKey("public.projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("environment_id", pg.UUID(as_uuid=True), sa.ForeignKey("public.environments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False, unique=True),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("step_index", sa.Integer()),
        sa.UniqueConstraint("environment_discovery_id", "sha256", name="uq_discovery_evidence_sha"),
        schema="blindspot",
    )
    op.create_index("ix_blindspot_discovery_evidence_environment_discovery_id", "discovery_evidence", ["environment_discovery_id"], schema="blindspot")
    op.create_index("ix_blindspot_discovery_evidence_project_id", "discovery_evidence", ["project_id"], schema="blindspot")
    op.create_index("ix_blindspot_discovery_evidence_environment_id", "discovery_evidence", ["environment_id"], schema="blindspot")


def downgrade():
    op.drop_table("discovery_evidence", schema="blindspot")
    op.drop_table("environment_discoveries", schema="blindspot")
