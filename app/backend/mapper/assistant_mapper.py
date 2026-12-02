"""The queries of the AI assistant: what each user asked each day, a protocol as the assistant reads it, where a
protocol's inputs come from, and the chains of protocols it added from templates."""
import json
from typing import Any, Dict, List, Optional, Tuple

USAGE_SQL = """
    SELECT questions, "inputTokens", "outputTokens"
      FROM assistant_usage
     WHERE "userId" = %s AND day = CURRENT_DATE
"""

ADD_USAGE_SQL = """
    INSERT INTO assistant_usage ("userId", day, questions, "inputTokens", "outputTokens")
    VALUES (%s, CURRENT_DATE, %s, %s, %s)
    ON CONFLICT ("userId", day) DO UPDATE
       SET questions = assistant_usage.questions + EXCLUDED.questions,
           "inputTokens" = assistant_usage."inputTokens" + EXCLUDED."inputTokens",
           "outputTokens" = assistant_usage."outputTokens" + EXCLUDED."outputTokens"
"""

TOTALS_SQL = """
    SELECT COUNT(DISTINCT "userId") AS users, COALESCE(SUM(questions), 0) AS questions,
           COALESCE(SUM("inputTokens"), 0) AS "inputTokens", COALESCE(SUM("outputTokens"), 0) AS "outputTokens"
      FROM assistant_usage
     WHERE day >= CURRENT_DATE - (%s * INTERVAL '1 day')
"""

PROTOCOL_SQL = """
    SELECT "protocolId", "protocolClassName" AS "className", LOWER(COALESCE(status, '')) AS status,
           COALESCE(NULLIF(params->>'runName', ''), "protocolClassName") AS label, params
      FROM protocols
     WHERE "projectId" = %s AND "protocolId" = %s
"""


# Every protocol a protocol's inputs come from, near or far, with how far (1: its own inputs)
ANCESTORS_SQL = """
    WITH RECURSIVE up("protocolId", depth) AS (
        SELECT "parentProtocolId", 1
          FROM protocol_input_refs
         WHERE "projectId" = %s AND "protocolId" = %s AND "parentProtocolId" IS NOT NULL
        UNION
        SELECT r."parentProtocolId", up.depth + 1
          FROM protocol_input_refs r
          JOIN up ON r."protocolId" = up."protocolId"
         WHERE r."projectId" = %s AND r."parentProtocolId" IS NOT NULL AND up.depth < 50
    )
    SELECT "protocolId", MIN(depth) AS depth FROM up GROUP BY "protocolId" ORDER BY MIN(depth)
"""

# Which protocol takes from which, in a whole project
INPUT_EDGES_SQL = """
    SELECT DISTINCT "protocolId", "parentProtocolId"
      FROM protocol_input_refs
     WHERE "projectId" = %s AND "parentProtocolId" IS NOT NULL
"""

# A protocol's inputs as the protocol form sends them: "<parent protocol id>.<output>" each, in their order
# A number or text output (e.g. a box size) that a parameter of another protocol can take
SCALAR_CLASSES = ("Integer", "Float", "String", "Boolean")

INPUT_REFS_SQL = """
    SELECT "inputName", "itemIndex", "parentProtocolId", "parentOutputName", "objectClassName"
      FROM protocol_input_refs
     WHERE "projectId" = %s AND "protocolId" = %s
       AND "parentProtocolId" IS NOT NULL AND COALESCE("parentOutputName", '') <> ''
     ORDER BY "inputName", "itemIndex"
"""

MAX_PROTOCOL_ID_SQL = """
    SELECT COALESCE(MAX(CASE WHEN "protocolId" ~ '^[0-9]+$' THEN "protocolId"::BIGINT END), 0) AS top
      FROM protocols
     WHERE "projectId" = %s
"""

# The failure notices the assistant has not looked at yet, the newest hour's
FAILURES_TO_EXPLAIN_SQL = """
    SELECT id, "userId", title, body, link, "createdAt"
      FROM notifications
     WHERE kind = 'protocol.failed' AND "assistantState" IS NULL AND "createdAt" > NOW() - INTERVAL '1 hour'
     ORDER BY id
     LIMIT %s
"""

EXPLAINED_SQL = """
    UPDATE notifications SET body = CASE WHEN %s <> '' THEN LEFT(body || %s, %s) ELSE body END,
           "assistantState" = %s
     WHERE id = ANY(%s)
"""

# Older notices are not explained or summarized any more (they were mailed or seen already)
FORGET_OLD_FAILURES_SQL = """
    UPDATE notifications SET "assistantState" = 'off'
     WHERE kind IN ('protocol.failed', 'facility.session') AND "assistantState" IS NULL
       AND "createdAt" <= NOW() - INTERVAL '1 hour'
"""

# The session notices the assistant has not looked at yet, the newest hour's
SESSIONS_TO_SUMMARIZE_SQL = """
    SELECT id, "userId", title, body, link, "createdAt"
      FROM notifications
     WHERE kind = 'facility.session' AND "assistantState" IS NULL AND "createdAt" > NOW() - INTERVAL '1 hour'
     ORDER BY id
     LIMIT %s
"""

# Only one API process explains at a time
EXPLAINER_LOCK = 735190412
WATCHER_LOCK = 735190413

WATCH_COLUMNS = ('id, "userId", "projectId", "createdAt", until, "endedAt", "endedReason", reference, state')
ADD_WATCH_SQL = """
    INSERT INTO assistant_watches ("userId", "projectId", until, reference)
    VALUES (%s, %s, NOW() + make_interval(hours => %s), %s::JSONB)
    RETURNING id, until
"""

# The protocols of the projects given whose project or protocol says every word, with when they last ran
SEARCH_PROTOCOLS_SQL = """
    SELECT p."projectId", pr.name AS "projectPath", p."protocolId", p."protocolClassName" AS "className",
           COALESCE(NULLIF(p.params->>'runName', ''), p."protocolClassName") AS label,
           LOWER(COALESCE(p.status, '')) AS status, p."createdAt", runs."startedAt", runs."endedAt"
      FROM protocols p
      JOIN projects pr ON pr.id = p."projectId"
      LEFT JOIN LATERAL (
            SELECT MAX(r."startedAt") AS "startedAt", MAX(r."endedAt") AS "endedAt"
              FROM protocol_runs r
             WHERE r."projectId" = p."projectId" AND r."protocolId" = p."protocolId"
      ) runs ON TRUE
     WHERE p."projectId" = ANY(%s)
       AND {words}
       -- Made or run (any time) between the dates
       AND ((p."createdAt" >= COALESCE(%s::TIMESTAMPTZ, '-infinity') AND p."createdAt" < COALESCE(%s::TIMESTAMPTZ, 'infinity'))
            OR EXISTS (SELECT 1 FROM protocol_runs r
                        WHERE r."projectId" = p."projectId" AND r."protocolId" = p."protocolId"
                          AND r."startedAt" >= COALESCE(%s::TIMESTAMPTZ, '-infinity')
                          AND r."startedAt" < COALESCE(%s::TIMESTAMPTZ, 'infinity')))
       AND (%s = '' OR LOWER(COALESCE(p.status, '')) = %s)
     ORDER BY COALESCE(runs."startedAt", p."createdAt") DESC
     LIMIT %s
"""

SEARCH_PROTOCOL_TEXT = ("CONCAT_WS(' ', pr.name, pr.description, p.\"protocolClassName\", p.params->>'runName', "
                        "p.params->>'object.label', p.params->>'object.comment')")

# Also in the protocols' parameter values: a folder of movies, a file pattern
SEARCH_PROTOCOL_PARAMS_TEXT = "CONCAT_WS(' ', %s, p.params::TEXT)" % SEARCH_PROTOCOL_TEXT

# The FSC curves of the projects (with the protocol that made each), the newest first
FSC_OUTPUTS_SQL = """
    SELECT s."projectId", pr.name AS "projectPath", s."protocolDbId", s."outputName", p."protocolId",
           p."protocolClassName" AS "className",
           COALESCE(NULLIF(p.params->>'runName', ''), p."protocolClassName") AS label,
           LOWER(COALESCE(p.status, '')) AS status, COALESCE(p."updatedAt", p."createdAt") AS "when"
      FROM scipion_sets s
      JOIN protocols p ON p.id = s."protocolDbId"
      JOIN projects pr ON pr.id = s."projectId"
     WHERE s."projectId" = ANY(%s) AND s."setClassName" = 'SetOfFSCs' AND {words}
     ORDER BY COALESCE(p."updatedAt", p."createdAt") DESC
     LIMIT %s
"""

SEARCH_PROJECTS_SQL = """
    SELECT pr.id AS "projectId", pr.name AS "projectPath", pr.description, pr."createdAt", pr."updatedAt",
           (SELECT COUNT(*) FROM protocols p WHERE p."projectId" = pr.id) AS protocols
      FROM projects pr
     WHERE pr.id = ANY(%s) AND {words}
     ORDER BY pr."updatedAt" DESC
     LIMIT %s
"""

# A protocol's last run: when, where, with what
LAST_RUN_SQL = """
    SELECT "startedAt", "endedAt", host, "queueName", gpus, threads, mpi, status
      FROM protocol_runs
     WHERE "projectId" = %s AND "protocolId" = %s
     ORDER BY "startedAt" DESC NULLS LAST, id DESC
     LIMIT 1
"""

CHAIN_COLUMNS = ('id, "projectId", "userId", "templateId", title, "protocolIds", parents, stops, passed, launched, '
                 '"createdAt"')

ADD_CHAIN_SQL = """
    INSERT INTO assistant_chains ("projectId", "userId", "templateId", title, "protocolIds", parents, stops, launched)
    VALUES (%s, %s, %s, %s, %s::JSONB, %s::JSONB, %s::JSONB, %s::JSONB)
    RETURNING id
"""

UPDATE_CHAIN_SQL = """
    UPDATE assistant_chains SET passed = %s::JSONB, launched = %s::JSONB, "updatedAt" = NOW()
     WHERE id = %s AND "projectId" = %s
"""


# Every protocol of a project with what it made (one row per output; none when it made nothing yet), for the tutor
# How many protocols of these classes there are in all the projects, and how many are running or waiting to
CLASS_USAGE_SQL = """
    SELECT COUNT(*) AS protocols, COUNT(DISTINCT "projectId") AS projects,
           COUNT(*) FILTER (WHERE LOWER(COALESCE(status, '')) IN ('launched', 'running', 'scheduled')) AS live
      FROM protocols
     WHERE "protocolClassName" = ANY(%s)
"""

PROJECT_OUTPUTS_SQL = """
    SELECT p.id AS "dbId", p."protocolId", p."protocolClassName" AS "className",
           LOWER(COALESCE(p.status, '')) AS status,
           COALESCE(NULLIF(p.params->>'runName', ''), p."protocolClassName") AS label,
           s."setClassName" AS "outputClass",
           COALESCE(s.properties->>'itemsCount', s.properties->>'_size') AS size
      FROM protocols p
      LEFT JOIN scipion_sets s ON s."protocolDbId" = p.id AND s."projectId" = p."projectId"
           AND COALESCE(s.properties ->> 'runtimeReserved', 'false') <> 'true'
     WHERE p."projectId" = %s
    UNION ALL
    SELECT p.id, p."protocolId", p."protocolClassName", LOWER(COALESCE(p.status, '')),
           COALESCE(NULLIF(p.params->>'runName', ''), p."protocolClassName"), o."className", NULL
      FROM protocols p
      JOIN scipion_objects o ON o."protocolDbId" = p.id AND o."projectId" = p."projectId"
           AND o."parentObjectId" IS NULL
           AND NOT EXISTS (SELECT 1 FROM scipion_sets s WHERE s."objectId" = o.id)
     WHERE p."projectId" = %s
     ORDER BY 1
"""

class AssistantPostgresqlMapper:
    def __init__(self, db):
        self.db = db

    def usageToday(self, userId: int) -> Dict[str, int]:
        row = self.db.fetchOne(USAGE_SQL, (int(userId),))
        if not row:
            return {"questions": 0, "inputTokens": 0, "outputTokens": 0}
        return {key: int(row[key] or 0) for key in ("questions", "inputTokens", "outputTokens")}

    def addUsage(self, userId: int, questions: int, inputTokens: int, outputTokens: int) -> None:
        self.db.execute(ADD_USAGE_SQL, (int(userId), int(questions), int(inputTokens), int(outputTokens)))

    def totals(self, days: int) -> Dict[str, int]:
        row = self.db.fetchOne(TOTALS_SQL, (int(days),)) or {}
        return {key: int(row.get(key) or 0) for key in ("users", "questions", "inputTokens", "outputTokens")}

    def protocol(self, projectId: int, protocolId) -> Optional[Dict[str, Any]]:
        row = self.db.fetchOne(PROTOCOL_SQL, (int(projectId), str(protocolId)))
        return dict(row) if row else None

    def ancestors(self, projectId: int, protocolId) -> List[Dict[str, Any]]:
        """[{protocolId, depth}] of the protocols a protocol's inputs come from, the nearest first."""
        values = (int(projectId), str(protocolId), int(projectId))
        return [{"protocolId": str(row["protocolId"]), "depth": int(row["depth"])}
                for row in self.db.fetchAll(ANCESTORS_SQL, values) or []]

    def inputEdges(self, projectId: int) -> List[Tuple[str, str]]:
        """(protocol, the protocol it takes an input from) of a whole project."""
        return [(str(row["protocolId"]), str(row["parentProtocolId"]))
                for row in self.db.fetchAll(INPUT_EDGES_SQL, (int(projectId),)) or []]

    def classUsage(self, classNames: List[str]) -> Dict[str, int]:
        """{protocols, projects, live} of the protocols of these classes in every project (live: running, launched
        or scheduled)."""
        if not classNames:
            return {"protocols": 0, "projects": 0, "live": 0}
        row = self.db.fetchOne(CLASS_USAGE_SQL, (list(classNames),)) or {}
        return {key: int(row.get(key) or 0) for key in ("protocols", "projects", "live")}

    def topProtocolId(self, projectId: int) -> int:
        row = self.db.fetchOne(MAX_PROTOCOL_ID_SQL, (int(projectId),)) or {}
        return int(row.get("top") or 0)

    # Chains ----------------------------------------------------------------------------------------------------
    def addChain(self, projectId: int, userId: Optional[int], templateId: str, title: str, protocolIds: List[str],
                 parents: Dict[str, List[str]], stops: List[str], launched: List[str]) -> int:
        row = self.db.executeReturningOne(ADD_CHAIN_SQL, (
            int(projectId), userId, str(templateId), str(title), json.dumps(protocolIds), json.dumps(parents),
            json.dumps(stops), json.dumps(launched)))
        return int(row["id"])

    def chains(self, projectId: int) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.db.fetchAll(
            "SELECT %s FROM assistant_chains WHERE \"projectId\" = %%s ORDER BY id DESC" % CHAIN_COLUMNS,
            (int(projectId),)) or []]

    def chain(self, projectId: int, chainId: int) -> Optional[Dict[str, Any]]:
        row = self.db.fetchOne("SELECT %s FROM assistant_chains WHERE id = %%s AND \"projectId\" = %%s"
                               % CHAIN_COLUMNS, (int(chainId), int(projectId)))
        return dict(row) if row else None

    def saveChainProgress(self, projectId: int, chainId: int, passed: List[str], launched: List[str]) -> None:
        self.db.execute(UPDATE_CHAIN_SQL, (json.dumps(passed), json.dumps(launched), int(chainId), int(projectId)))

    def pointerParams(self, projectId: int, protocolId, forForm: bool = False) -> Dict[str, Any]:
        """{input: "parent.output"} (a list for several). forForm: as the protocol form sends them with a save or a
        launch (a save without them leaves the protocol's inputs empty): a number or text taken from an output
        (e.g. a box size) goes as {"pointerMode": True, "value": "parent.output"}."""
        values: Dict[str, List[str]] = {}
        scalars = set()
        for row in self.db.fetchAll(INPUT_REFS_SQL, (int(projectId), str(protocolId))) or []:
            values.setdefault(str(row["inputName"]), []).append(
                "%s.%s" % (row["parentProtocolId"], row["parentOutputName"]))
            if row.get("objectClassName") in SCALAR_CLASSES:
                scalars.add(str(row["inputName"]))
        params: Dict[str, Any] = {name: refs[0] if len(refs) == 1 else refs for name, refs in values.items()}
        if forForm:
            for name in scalars:
                if isinstance(params[name], str):
                    params[name] = {"pointerMode": True, "value": params[name]}
        return params

    # Failure notices -------------------------------------------------------------------------------------------
    def failuresToExplain(self, limit: int = 20) -> List[Dict[str, Any]]:
        self.db.execute(FORGET_OLD_FAILURES_SQL)
        return [dict(row) for row in self.db.fetchAll(FAILURES_TO_EXPLAIN_SQL, (int(limit),)) or []]

    def sessionsToSummarize(self, limit: int = 20) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.db.fetchAll(SESSIONS_TO_SUMMARIZE_SQL, (int(limit),)) or []]

    def markExplained(self, noticeIds: List[int], addition: str, state: str, bodyLimit: int) -> None:
        self.db.execute(EXPLAINED_SQL, (addition, addition, int(bodyLimit), state, [int(i) for i in noticeIds]))

    def tryExplainerLock(self) -> bool:
        row = self.db.fetchOne("SELECT pg_try_advisory_lock(%s) AS locked", (EXPLAINER_LOCK,)) or {}
        return bool(row.get("locked"))

    def explainerUnlock(self) -> None:
        self.db.execute("SELECT pg_advisory_unlock(%s)", (EXPLAINER_LOCK,))

    def tryWatcherLock(self) -> bool:
        row = self.db.fetchOne("SELECT pg_try_advisory_lock(%s) AS locked", (WATCHER_LOCK,)) or {}
        return bool(row.get("locked"))

    def watcherUnlock(self) -> None:
        self.db.execute("SELECT pg_advisory_unlock(%s)", (WATCHER_LOCK,))

    # The streams watched for a user ---------------------------------------------------------------------------
    def addWatch(self, userId: int, projectId: int, hours: int, reference: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        row = self.db.executeReturningOne(ADD_WATCH_SQL, (int(userId), int(projectId), int(hours),
                                                          json.dumps(reference) if reference else None))
        return dict(row)

    def activeWatch(self, userId: int, projectId: int) -> Optional[Dict[str, Any]]:
        row = self.db.fetchOne('SELECT %s FROM assistant_watches WHERE "userId" = %%s AND "projectId" = %%s '
                               'AND "endedAt" IS NULL' % WATCH_COLUMNS, (int(userId), int(projectId)))
        return dict(row) if row else None

    def activeWatches(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.db.fetchAll(
            'SELECT %s, NOW() > until AS expired FROM assistant_watches WHERE "endedAt" IS NULL ORDER BY id'
            % WATCH_COLUMNS) or []]

    def saveWatch(self, watchId: int, reference: Optional[Dict[str, Any]], state: Dict[str, Any]) -> None:
        self.db.execute('UPDATE assistant_watches SET reference = %s::JSONB, state = %s::JSONB WHERE id = %s',
                        (json.dumps(reference) if reference else None, json.dumps(state), int(watchId)))

    def endWatch(self, watchId: int, reason: str) -> None:
        self.db.execute('UPDATE assistant_watches SET "endedAt" = NOW(), "endedReason" = %s '
                        'WHERE id = %s AND "endedAt" IS NULL', (str(reason), int(watchId)))

    # Protocols the user asked to be told of when they end ---------------------------------------------------------
    def addAlerts(self, userId: int, projectId: int, protocolIds: List[str]) -> None:
        for protocolId in protocolIds:
            self.db.execute('INSERT INTO assistant_alerts ("userId", "projectId", "protocolId") VALUES (%s, %s, %s) '
                            'ON CONFLICT ("userId", "projectId", "protocolId") WHERE "endedAt" IS NULL DO NOTHING',
                            (int(userId), int(projectId), str(protocolId)))

    def activeAlerts(self, userId: int, projectId: int) -> List[str]:
        """The protocols of the project the user waits to be told of."""
        return [str(row["protocolId"]) for row in self.db.fetchAll(
            'SELECT "protocolId" FROM assistant_alerts WHERE "userId" = %s AND "projectId" = %s AND "endedAt" IS NULL '
            'ORDER BY id', (int(userId), int(projectId))) or []]

    def cancelAlerts(self, userId: int, projectId: int, protocolIds: List[str]) -> None:
        self.db.execute('UPDATE assistant_alerts SET "endedAt" = NOW(), "endedStatus" = %s WHERE "userId" = %s '
                        'AND "projectId" = %s AND "protocolId" = ANY(%s) AND "endedAt" IS NULL',
                        ("cancelled", int(userId), int(projectId), [str(item) for item in protocolIds]))

    def endAlerts(self, projectId: int, protocolId: str, endedStatus: str) -> List[int]:
        """The users waiting for this protocol to end, their alerts closed with how it ended."""
        cursor = self.db.execute('UPDATE assistant_alerts SET "endedAt" = NOW(), "endedStatus" = %s '
                                 'WHERE "projectId" = %s AND "protocolId" = %s AND "endedAt" IS NULL '
                                 'RETURNING "userId"', (str(endedStatus), int(projectId), str(protocolId)))
        return [int(row["userId"]) for row in cursor.fetchall() or []]

    # Searching every project the user can see ------------------------------------------------------------------
    @staticmethod
    def _wordsCondition(text: str, words: List[str]):
        """(SQL saying every word is in text, its values); words are matched as written, case aside."""
        if not words:
            return "TRUE", []
        escaped = ["%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                   for word in words]
        return " AND ".join(["%s ILIKE %%s" % text] * len(words)), escaped

    def searchProtocols(self, projectIds: List[int], words: List[str], since: Optional[str], until: Optional[str],
                        status: str, limit: int, inParameters: bool = False) -> List[Dict[str, Any]]:
        if not projectIds:
            return []
        condition, values = self._wordsCondition(
            SEARCH_PROTOCOL_PARAMS_TEXT if inParameters else SEARCH_PROTOCOL_TEXT, words)
        sql = SEARCH_PROTOCOLS_SQL.replace("{words}", condition)
        params = [list(projectIds)] + values + [since, until, since, until, status or "", (status or "").lower(),
                                                int(limit)]
        return [dict(row) for row in self.db.fetchAll(sql, tuple(params)) or []]

    def fscOutputs(self, projectIds: List[int], words: List[str], limit: int) -> List[Dict[str, Any]]:
        """The FSC curves of these projects whose project or protocol has all the words, the newest first."""
        if not projectIds:
            return []
        condition, values = self._wordsCondition(SEARCH_PROTOCOL_TEXT, words)
        sql = FSC_OUTPUTS_SQL.replace("{words}", condition)
        return [dict(row) for row in self.db.fetchAll(sql, tuple([list(projectIds)] + values + [int(limit)])) or []]

    def searchProjects(self, projectIds: List[int], words: List[str], limit: int) -> List[Dict[str, Any]]:
        if not projectIds or not words:
            return []
        condition, values = self._wordsCondition("CONCAT_WS(' ', pr.name, pr.description)", words)
        sql = SEARCH_PROJECTS_SQL.replace("{words}", condition)
        return [dict(row) for row in self.db.fetchAll(sql, tuple([list(projectIds)] + values + [int(limit)])) or []]

    def lastRun(self, projectId: int, protocolId) -> Optional[Dict[str, Any]]:
        row = self.db.fetchOne(LAST_RUN_SQL, (int(projectId), str(protocolId)))
        return dict(row) if row else None

    def projectOutputs(self, projectId: int) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.db.fetchAll(PROJECT_OUTPUTS_SQL, (int(projectId), int(projectId))) or []]

    # Conversations of the help chat ------------------------------------------------------------------------
    def conversation(self, userId: int, conversationId: int) -> Optional[Dict[str, Any]]:
        row = self.db.fetchOne('SELECT id, "projectId", title, mode, "createdAt", "updatedAt" '
                               'FROM assistant_conversations WHERE id = %s AND "userId" = %s',
                               (int(conversationId), int(userId)))
        return dict(row) if row else None

    def addConversation(self, userId: int, projectId: Optional[int], title: str, mode: str = "") -> int:
        row = self.db.executeReturningOne('INSERT INTO assistant_conversations ("userId", "projectId", title, mode) '
                                          'VALUES (%s, %s, %s, %s) RETURNING id',
                                          (int(userId), projectId, title, mode or ""))
        return int(row["id"])

    def addMessage(self, conversationId: int, role: str, text: str, answer: Optional[Dict[str, Any]] = None) -> None:
        with self.db.transaction():
            self.db.execute('INSERT INTO assistant_messages ("conversationId", role, text, answer) '
                            'VALUES (%s, %s, %s, %s::JSONB)',
                            (int(conversationId), role, text, json.dumps(answer, default=str) if answer else None),
                            commit=False)
            self.db.execute('UPDATE assistant_conversations SET "updatedAt" = NOW() WHERE id = %s',
                            (int(conversationId),), commit=False)

    def conversations(self, userId: int, limit: int) -> List[Dict[str, Any]]:
        rows = self.db.fetchAll("""
            SELECT c.id, c."projectId", c.title, c.mode, c."createdAt", c."updatedAt", p.name AS "projectPath",
                   (SELECT COUNT(*) FROM assistant_messages m WHERE m."conversationId" = c.id) AS messages
              FROM assistant_conversations c
              LEFT JOIN projects p ON p.id = c."projectId"
             WHERE c."userId" = %s
             ORDER BY c."updatedAt" DESC
             LIMIT %s""", (int(userId), int(limit)))
        return [dict(row) for row in rows or []]

    def messages(self, conversationId: int, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """The messages of a conversation in order; with limit, only its last ones."""
        rows = self.db.fetchAll('SELECT id, role, text, answer, "createdAt" FROM assistant_messages '
                                'WHERE "conversationId" = %s ORDER BY id DESC LIMIT %s',
                                (int(conversationId), int(limit or 1000)))
        return [dict(row) for row in reversed(rows or [])]

    def deleteConversation(self, userId: int, conversationId: int) -> bool:
        cursor = self.db.execute('DELETE FROM assistant_conversations WHERE id = %s AND "userId" = %s',
                                 (int(conversationId), int(userId)))
        return bool(getattr(cursor, "rowcount", 1))
