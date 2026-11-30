"""The results a user marked as a project's final ones: which output of which protocol, a note, who and when.

Revision ID: e2c5a8d1f736
Revises: d7e3b1f9a264
"""
from alembic import op


revision = "e2c5a8d1f736"
down_revision = "d7e3b1f9a264"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE project_results (
            id SERIAL PRIMARY KEY,
            "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            "protocolId" TEXT NOT NULL,
            "outputName" TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            "userId" INTEGER REFERENCES users(id) ON DELETE SET NULL,
            "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    op.execute('CREATE UNIQUE INDEX project_results_output ON project_results ("projectId", "protocolId", "outputName")')


def downgrade():
    op.execute("DROP TABLE project_results")
