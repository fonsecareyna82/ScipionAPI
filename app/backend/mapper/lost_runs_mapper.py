"""Queries of the watch for protocols left running after their process ended (api/services/lost_runs_watch.py)."""
from typing import Any, Dict, List

# Running protocols whose process stopped writing its heartbeat at least silentSeconds ago
SILENT_RUNS_SQL = """
    SELECT p.id AS "protocolDbId", p."projectId", p."protocolId",
           p.params::jsonb -> '_scipionWebRuntime' AS runtime,
           EXTRACT(EPOCH FROM NOW())
             - (p.params::jsonb -> '_scipionWebRuntime' ->> 'coordinatorHeartbeatAt')::double precision
             AS "silentSeconds"
      FROM protocols p
      JOIN projects pj ON pj.id = p."projectId"
     WHERE LOWER(COALESCE(p.status, '')) IN ('running', 'launched')
       AND pj.status IS DISTINCT FROM 'deleting'
       AND p.params::jsonb -> '_scipionWebRuntime' ->> 'coordinatorHeartbeatAt' ~ '^[0-9]+(\\.[0-9]+)?$'
       AND (p.params::jsonb -> '_scipionWebRuntime' ->> 'coordinatorHeartbeatAt')::double precision
           < EXTRACT(EPOCH FROM NOW()) - %(silentSeconds)s
     ORDER BY p."projectId", p.id
"""

# The records of a protocol's runs that were never closed
OPEN_RUNS_OF_PROTOCOL_SQL = """
    SELECT id FROM protocol_runs
     WHERE "projectId" = %(projectId)s AND "protocolId" = %(protocolId)s AND "endedAt" IS NULL
"""


class LostRunsPostgresqlMapper:
    def __init__(self, db):
        self.db = db

    def silentRuns(self, silentSeconds: float) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.db.fetchAll(SILENT_RUNS_SQL, {"silentSeconds": float(silentSeconds)}) or []]

    def openRunsOf(self, projectId: int, protocolId: str) -> List[int]:
        rows = self.db.fetchAll(OPEN_RUNS_OF_PROTOCOL_SQL, {"projectId": int(projectId), "protocolId": str(protocolId)})
        return [int(row["id"]) for row in rows or []]
