"""Keep the AI worker's Cloud Run affinity cookie for live browser relay.

Revision ID: 9f2aliveview
Revises: e81ddiscovery
"""
from alembic import op
import sqlalchemy as sa

revision = "9f2aliveview"
down_revision = "e81ddiscovery"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dispatches", sa.Column("live_affinity_cookie", sa.Text(), nullable=True), schema="blindspot")


def downgrade():
    op.drop_column("dispatches", "live_affinity_cookie", schema="blindspot")
