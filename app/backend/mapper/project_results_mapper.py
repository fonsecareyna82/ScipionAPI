"""The queries of a project's final results (the outputs a user marked as the good ones)."""
from typing import Any, Dict, List

LIST_SQL = """
    SELECT r."protocolId", r."outputName", r.note, r."createdAt", p."protocolClassName" AS "className",
           COALESCE(NULLIF(p.params->>'runName', ''), p."protocolClassName") AS label,
           LOWER(COALESCE(p.status, '')) AS status, TRIM(CONCAT(u."firstName", ' ', u."lastName")) AS "markedBy"
      FROM project_results r
      LEFT JOIN protocols p ON p."projectId" = r."projectId" AND p."protocolId" = r."protocolId"
      LEFT JOIN users u ON u.id = r."userId"
     WHERE r."projectId" = %s
     ORDER BY r."createdAt", r.id
"""

ADD_SQL = """
    INSERT INTO project_results ("projectId", "protocolId", "outputName", note, "userId")
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT ("projectId", "protocolId", "outputName")
    DO UPDATE SET note = EXCLUDED.note, "userId" = EXCLUDED."userId", "createdAt" = NOW()
"""


class ProjectResultsPostgresqlMapper:
    def __init__(self, db):
        self.db = db

    def results(self, projectId: int) -> List[Dict[str, Any]]:
        """The marked outputs of the project, oldest first (a protocol deleted since comes without its label)."""
        rows = []
        for row in self.db.fetchAll(LIST_SQL, (int(projectId),)) or []:
            item = dict(row)
            item["createdAt"] = item["createdAt"].isoformat() if item.get("createdAt") else None
            rows.append(item)
        return rows

    def mark(self, projectId: int, protocolId: str, outputName: str, note: str, userId: int) -> None:
        self.db.execute(ADD_SQL, (int(projectId), str(protocolId), str(outputName), str(note or ""), int(userId)))

    def unmark(self, projectId: int, protocolId: str, outputName: str) -> None:
        self.db.execute('DELETE FROM project_results WHERE "projectId" = %s AND "protocolId" = %s '
                        'AND "outputName" = %s', (int(projectId), str(protocolId), str(outputName)))
