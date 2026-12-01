"""Keep what each protocol folder takes with the measure of its project.

project_disk_usage.runs holds {run folder: bytes} of the project's Runs folder (e.g. "000031_ProtCryo2D"), from the
same walk the background measurer already makes: what takes the most in a project is read without walking it again.

Revision ID: b4d8e2f6a913
Revises: e2c5a8d1f736
"""
from alembic import op


revision = "b4d8e2f6a913"
down_revision = "e2c5a8d1f736"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE project_disk_usage ADD COLUMN runs JSONB")


def downgrade():
    op.execute("ALTER TABLE project_disk_usage DROP COLUMN runs")
