"""Add persistent triage, assignment, and resolution note columns to alerts.

Revision ID: 0005_alert_triage_fields
Revises: 0004_machine_health_monitoring
Create Date: 2026-12-04
"""

from alembic import op
import sqlalchemy as sa

revision = "0005_alert_triage_fields"
down_revision = "0004_machine_health_monitoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("alerts", sa.Column("assigned_to", sa.String(length=128), nullable=True))
    op.add_column("alerts", sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("acknowledged_by", sa.String(length=128), nullable=True))
    op.add_column("alerts", sa.Column("triage_notes", sa.Text(), nullable=True))
    op.add_column("alerts", sa.Column("resolution_notes", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("alerts", "resolution_notes")
    op.drop_column("alerts", "triage_notes")
    op.drop_column("alerts", "acknowledged_by")
    op.drop_column("alerts", "acknowledged_at")
    op.drop_column("alerts", "assigned_to")
