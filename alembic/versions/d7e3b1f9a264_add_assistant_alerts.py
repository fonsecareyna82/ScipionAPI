"""The protocols a user asked to be told of when they end: who, which protocol and, once told, how it ended.

Revision ID: d7e3b1f9a264
Revises: c4f7a2e9b815
"""
from alembic import op


revision = "d7e3b1f9a264"
down_revision = "c4f7a2e9b815"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE assistant_alerts (
            id SERIAL PRIMARY KEY,
            "userId" INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            "protocolId" TEXT NOT NULL,
            "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            "endedAt" TIMESTAMPTZ,
            "endedStatus" TEXT NOT NULL DEFAULT ''
        )
    """)
    op.execute('CREATE UNIQUE INDEX assistant_alerts_active ON assistant_alerts ("userId", "projectId", "protocolId") '
               'WHERE "endedAt" IS NULL')
    op.execute('CREATE INDEX assistant_alerts_protocol ON assistant_alerts ("projectId", "protocolId") '
               'WHERE "endedAt" IS NULL')


def downgrade():
    op.execute("DROP TABLE assistant_alerts")
