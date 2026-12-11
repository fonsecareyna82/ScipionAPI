"""The help chat routes with the AI assistant: who gets it, its daily limit, and the settings only for admins."""
import importlib
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _Settings:
    store = {}

    def __init__(self, db):
        pass

    def getSettings(self):
        return dict(_Settings.store)

    def saveSettings(self, values, userId):
        _Settings.store.update(json.loads(json.dumps(values)))


class _Usage:
    rows = {}

    def __init__(self, db):
        pass

    def usageToday(self, userId):
        return dict(_Usage.rows.get(userId, {"questions": 0, "inputTokens": 0, "outputTokens": 0}))

    def addUsage(self, userId, questions, inputTokens, outputTokens):
        row = self.usageToday(userId)
        row["questions"] += questions
        row["inputTokens"] += inputTokens
        row["outputTokens"] += outputTokens
        _Usage.rows[userId] = row

    protocolRow = None
    conversationsKept = {}
    messagesKept = []

    def conversation(self, userId, conversationId):
        kept = _Usage.conversationsKept.get(conversationId)
        return kept if kept and kept["userId"] == userId else None

    def addConversation(self, userId, projectId, title, mode=""):
        conversationId = len(_Usage.conversationsKept) + 1
        _Usage.conversationsKept[conversationId] = {"id": conversationId, "userId": userId, "projectId": projectId,
                                                    "title": title, "mode": mode}
        return conversationId

    def addMessage(self, conversationId, role, text, answer=None):
        _Usage.messagesKept.append({"conversationId": conversationId, "role": role, "text": text, "answer": answer})

    def messages(self, conversationId, limit=None):
        rows = [dict(row) for row in _Usage.messagesKept if row["conversationId"] == conversationId]
        return rows[-limit:] if limit else rows

    def conversations(self, userId, limit):
        import datetime
        now = datetime.datetime(2026, 11, 27, tzinfo=datetime.timezone.utc)
        return [dict(item, createdAt=now, updatedAt=now, projectPath=None, messages=2)
                for item in _Usage.conversationsKept.values() if item["userId"] == userId]

    def projectOutputs(self, projectId):
        return [{"protocolId": "2", "className": "ProtImportMovies", "status": "finished", "label": "import",
                 "outputClass": "SetOfMovies", "size": "30"},
                {"protocolId": "3", "className": "ProtMotionCorr", "status": "running", "label": "align",
                 "outputClass": None, "size": None}]

    def deleteConversation(self, userId, conversationId):
        if not self.conversation(userId, conversationId):
            return False
        return _Usage.conversationsKept.pop(conversationId, None) is not None

    def protocol(self, projectId, protocolId):
        return _Usage.protocolRow

    def pointerParams(self, projectId, protocolId, forForm=False):
        return {"inputParticles": "22.outputParticles"}

    def totals(self, days):
        return {"users": len(_Usage.rows), "questions": sum(r["questions"] for r in _Usage.rows.values()),
                "inputTokens": 0, "outputTokens": 0}


class _Model:
    def __init__(self, *args, **kwargs):
        self.model = "gpt-x"

    def chat(self, messages, tools=None):
        return {"message": {"content": "From the model"}, "usage": {"inputTokens": 50, "outputTokens": 5}}

    def models(self):
        return ["gpt-x", "gpt-y"]


@pytest.fixture
def router(authTestEnv, monkeypatch):
    module = importlib.import_module("app.backend.api.routers.help_chat_router")
    settingsModule = importlib.import_module("app.backend.api.services.assistant_settings")
    _Settings.store, _Usage.rows = {}, {}
    _Usage.conversationsKept, _Usage.messagesKept = {}, []
    monkeypatch.setattr(settingsModule, "FacilitySettingsPostgresqlMapper", _Settings)
    monkeypatch.setattr(module, "AssistantPostgresqlMapper", _Usage)
    monkeypatch.setattr(module, "AssistantProvider", _Model)
    monkeypatch.setattr(module, "recordAudit", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "_projectTools", lambda mapper, user, *flags: module.AssistantTools(
        lambda: [], lambda p: [], lambda p, q: None, lambda p, q, c: "", lambda p, q: {}, lambda q: []))
    return module


def _client(module, permissions):
    dependencies = importlib.import_module("app.backend.api.dependencies")
    database = importlib.import_module("app.backend.database")
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[dependencies.getCurrentUser] = lambda: {"id": 3, "permissions": list(permissions)}
    app.dependency_overrides[database.getMapperDependency] = lambda: type("Mapper", (), {"db": None})()
    return TestClient(app)


def _turnOn(module, limit=50):
    module.AssistantSettings(None).save({"provider": "openai", "key": "sk-test", "model": "gpt-x",
                                         "enabled": True, "dailyLimit": limit}, 1)


def test_RuleBasedChatWhileTheAssistantIsOff(router, monkeypatch):
    monkeypatch.setattr(router.HelpChat, "answer", lambda self, question, protocolId=None: {"text": "rules",
                                                                                         "cards": []})
    client = _client(router, ["assistant.use"])
    assert client.get("/help-chat/status").json() == {"assistant": False}
    assert client.post("/help-chat/ask", json={"question": "hi"}).json()["text"] == "rules"


def test_WithoutThePermissionTheUserKeepsTheRuleBasedChat(router, monkeypatch):
    _turnOn(router)
    monkeypatch.setattr(router.HelpChat, "answer", lambda self, question, protocolId=None: {"text": "rules",
                                                                                         "cards": []})
    client = _client(router, [])
    assert client.get("/help-chat/status").json() == {"assistant": False}
    assert client.post("/help-chat/ask", json={"question": "hi"}).json()["text"] == "rules"


def test_AssistantAnswersAndCountsTheQuestion(router):
    _turnOn(router, limit=5)
    client = _client(router, ["assistant.use"])
    assert client.get("/help-chat/status").json() == {"assistant": True, "dailyLimit": 5, "left": 5}
    answer = client.post("/help-chat/ask", json={"question": "hi", "history": [{"role": "user", "text": "a"}]}).json()
    assert answer["text"] == "From the model"
    assert answer["assistant"] is True
    assert answer["left"] == 4
    assert _Usage.rows[3] == {"questions": 1, "inputTokens": 50, "outputTokens": 5}


def test_DailyLimitStopsTheAssistant(router):
    _turnOn(router, limit=1)
    client = _client(router, ["assistant.use"])
    assert client.post("/help-chat/ask", json={"question": "one"}).status_code == 200
    response = client.post("/help-chat/ask", json={"question": "two"})
    assert response.status_code == 429
    assert "tomorrow" in response.json()["detail"]


def test_SettingsOnlyForAdministratorsAndWithoutTheKey(router):
    assert _client(router, ["assistant.use"]).get("/help-chat/settings").status_code == 403
    admin = _client(router, ["settings.manage"])
    saved = admin.put("/help-chat/settings", json={"provider": "openai", "key": "sk-very-secret"}).json()
    assert saved["keySet"] is True
    shown = admin.get("/help-chat/settings")
    assert shown.status_code == 200
    assert "sk-very-secret" not in shown.text


def test_ModelsAndTestUseTheFormBeforeSaving(router):
    admin = _client(router, ["settings.manage"])
    assert admin.post("/help-chat/settings/models", json={"provider": "openai"}).status_code == 400
    models = admin.post("/help-chat/settings/models", json={"provider": "openai", "key": "sk-1"})
    assert models.json() == {"models": ["gpt-x", "gpt-y"]}
    test = admin.post("/help-chat/settings/test", json={"provider": "openai", "key": "sk-1", "model": "gpt-x"})
    assert test.json()["ok"] is True
    # Nothing was saved by asking
    assert _Settings.store == {}


# Applying a proposal ---------------------------------------------------------------------------------------------

class _Service:
    calls = []
    access = "work"
    affected = []

    def getProjectDbRow(self, mapper, projectId, currentUser):
        return {"id": projectId, "name": "p", "access": _Service.access}

    def loadPostgresqlRuntimeProjectForMutation(self, mapper, projectId, currentUser):
        return {"id": projectId}

    def getProtocolWorkflowExecutionPreflight(self, mapper, projectId, protocolId, mode):
        return {"affectedProtocols": _Service.affected}

    def executeProtocolWorkflow(self, **kwargs):
        _Service.calls.append(("workflow", kwargs))
        return {"status": 0, "errors": []}

    def stopProtocol(self, mapper, projectId, protocolIds, protocolIdIsScipionId=False):
        _Service.calls.append(("stop", protocolIds))
        return {"status": 0, "errors": []}

    def deleteProtocol(self, mapper, projectId, protocolIds, protocolIdIsScipionId=False, requestedBy=None):
        _Service.calls.append(("delete", protocolIds))
        return {"status": 0, "errors": []}

    def duplicateProtocol(self, mapper, projectId, items, protocolIdIsScipionId=False):
        _Service.calls.append(("duplicate", [item.id for item in items]))
        return {"status": 0, "errors": [], "duplicated": [{"sourceId": item.id, "newId": str(200 + index)}
                                                          for index, item in enumerate(items)]}

    comment = "old note"

    def _getScipionProtocolByScipionId(self, protocolId):
        return type("Protocol", (), {"getObjComment": lambda self: _Service.comment})()

    def renameProtocol(self, mapper, projectId, protocolId, newName, newComment, protocolIdIsScipionId=False):
        _Service.calls.append(("rename", protocolId, newName, newComment))
        return {"status": 0, "errors": []}

    def launchProtocol(self, **kwargs):
        _Service.calls.append(("launch", kwargs))
        return {"status": 0, "errors": []}

    def resetProtocolFrom(self, mapper, projectId, protocolId, includeRoot=True):
        _Service.calls.append(("reset", protocolId))
        return {"status": 0, "errors": []}

    tags = {}
    projectTags = []

    def listProtocolTags(self, mapper, projectId, protocolId, currentUser, protocolIdIsScipionId=False):
        return {"protocolId": str(protocolId), "tagIds": list(_Service.tags.get(str(protocolId), []))}

    def setProtocolTags(self, mapper, projectId, protocolId, tagIds, currentUser, protocolIdIsScipionId=False):
        _Service.calls.append(("tags", str(protocolId), list(tagIds)))
        _Service.tags[str(protocolId)] = list(tagIds)

    def createProjectTag(self, mapper, projectId, currentUser, payload):
        tag = {"id": "t-new", "title": payload.title, "color": None}
        _Service.calls.append(("newTag", payload.title))
        _Service.projectTags.append(tag)
        return tag

    def getMetadataTableSchemaService(self, **kwargs):
        return {"columns": [{"name": "id"}, {"name": "_resolution"}], "actions": ["CTFModel", "Micrographs"]}

    def getMetadataTablePageService(self, page, pageSize, **kwargs):
        rows = [{"id": 1, "values": [1, 3.1]}, {"id": 2, "values": [2, 6.0]}, {"id": 3, "values": [3, 2.8]}]
        return {"totalRows": 3, "rows": rows if page == 1 else []}

    def runMetadataTableActionService(self, **kwargs):
        _Service.calls.append(("subset", kwargs["ids"], kwargs["action"], kwargs["subsetName"]))
        return {"success": True}

    def saveProtocol(self, mapper, projectId, protocolId, className, params, setToSave=True,
                     protocolIdIsScipionId=False):
        _Service.calls.append(("save", protocolId, params))
        return None, []


HELP = {"className": "Prot2D", "label": "2D", "params": [{"name": "numberOfClasses", "label": "Classes",
                                                          "pointer": False}]}


@pytest.fixture
def applying(router, monkeypatch):
    services = importlib.import_module("app.backend.api.services.project_service")
    _Service.calls, _Service.access, _Service.affected = [], "work", []
    _Service.tags, _Service.projectTags = {}, [{"id": "t1", "title": "Good", "color": "#0a0"}]
    monkeypatch.setattr(services, "ProjectService", _Service)
    # Internal ids differ from the numbers the user sees (the launch takes internal ones)
    identity = importlib.import_module("app.backend.runtime.protocol_identity")
    monkeypatch.setattr(identity.ProtocolIdentityResolver, "resolvePostgresqlProtocolDbIdFromScipionProtocolId",
                        lambda self, protocolId: int(protocolId) + 9000)
    monkeypatch.setattr(router, "_projectTag", lambda mapper, projectId, title: next(
        (tag for tag in _Service.projectTags if tag["title"].lower() == title.lower()), None))
    monkeypatch.setattr(router.help_index, "protocolHelp", lambda className: HELP)
    _Usage.protocolRow = {"protocolId": "37", "label": "2D", "className": "Prot2D", "status": "finished",
                          "params": {"numberOfClasses": 50}}
    module = router
    module.AssistantSettings(None).save({"provider": "openai", "key": "sk", "model": "m", "enabled": True,
                                         "mode": "propose"}, 1)
    return module


def test_ApplyRelaunchSendsOnlyTheChangedParams(applying):
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "relaunch", "projectId": 7, "protocolId": "37",
                                                             "mode": "restart", "changes": {"numberOfClasses": "100"}})
    assert response.status_code == 200, response.text
    kind, kwargs = _Service.calls[0]
    assert kind == "workflow"
    assert kwargs["params"] == {"inputParticles": "22.outputParticles", "numberOfClasses": 100}
    assert kwargs["mode"] == "restart" and kwargs["scope"] == "single"
    # The internal id of #37, never 37 itself (another protocol may have that internal id)
    assert kwargs["protocolId"] == 9037


def test_ApplyWithChildrenNeedsTheUserToChoose(applying):
    _Service.affected = [{"protocolId": "37"}, {"protocolId": "105", "runName": "subset"}]
    client = _client(applying, ["assistant.use"])
    body = {"action": "relaunch", "projectId": 7, "protocolId": "37", "mode": "restart"}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, scope="all")).status_code == 200
    assert _Service.calls[0][1]["scope"] == "all"


def test_ApplyStopOnlyWhenRunning(applying):
    client = _client(applying, ["assistant.use"])
    body = {"action": "stop", "projectId": 7, "protocolId": "37"}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    _Usage.protocolRow = dict(_Usage.protocolRow, status="running")
    assert client.post("/help-chat/actions/apply", json=body).status_code == 200
    assert _Service.calls == [("stop", ["37"])]


def test_ApplyNeedsWorkAccessAndTheProposeMode(applying):
    _Service.access = "view"
    client = _client(applying, ["assistant.use"])
    body = {"action": "relaunch", "projectId": 7, "protocolId": "37", "mode": "restart"}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403
    _Service.access = "work"
    applying.AssistantSettings(None).save({"mode": "answer"}, 1)
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403
    assert _Service.calls == []


def test_ApplyDuplicateMakesTheCopyWithTheChanges(applying):
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "duplicate", "projectId": 7, "protocolId": "37",
                                                             "changes": {"numberOfClasses": "30"}})
    assert response.json() == {"ok": True, "newProtocolId": "200"}
    assert _Service.calls == [("duplicate", ["37"]),
                              ("save", "200", {"inputParticles": "22.outputParticles", "numberOfClasses": 30})]


def test_ApplyDeleteOnlyTurnedOnAndConfirmedWithTheNumber(applying, monkeypatch):
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "protocolOutputs", lambda self, p, q: [])
    client = _client(applying, ["assistant.use"])
    body = {"action": "delete", "projectId": 7, "protocolId": "37", "confirm": "37"}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403
    applying.AssistantSettings(None).save({"allowDelete": True}, 1)
    assert client.post("/help-chat/actions/apply", json=dict(body, confirm="3")).status_code == 409
    assert client.post("/help-chat/actions/apply", json=body).status_code == 200
    assert _Service.calls == [("delete", ["37"])]


def test_ApplyDeleteRefusedWhenAChildHasResults(applying, monkeypatch):
    applying.AssistantSettings(None).save({"allowDelete": True}, 1)
    _Service.affected = [{"protocolId": "37"}, {"protocolId": "105", "runName": "subset", "status": "finished"}]
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "protocolOutputs",
                        lambda self, p, q: [{"outputName": "x"}] if q == "105" else [])
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "delete", "projectId": 7, "protocolId": "37",
                                                             "confirm": "37"})
    assert response.status_code == 409 and "#105" in response.json()["detail"]
    assert _Service.calls == []


def test_NoLimitWhenItIsZero(router):
    _turnOn(router, limit=1)
    router.AssistantSettings(None).save({"dailyLimit": 0}, 1)
    client = _client(router, ["assistant.use"])
    assert client.get("/help-chat/status").json() == {"assistant": True, "dailyLimit": 0}
    for _ in range(3):
        answer = client.post("/help-chat/ask", json={"question": "again"})
        assert answer.status_code == 200
        assert "left" not in answer.json()


def test_TheNoticeSwitchesAreSaved(router):
    admin = _client(router, ["settings.manage"])
    response = admin.put("/help-chat/settings", json={"explainFailures": True, "summarizeSessions": True})
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["explainFailures"] is True and saved["summarizeSessions"] is True


def test_ReportGivesTheWorkflowFileAndThePdf(router, monkeypatch):
    from app.backend.api.services import workflow_report, workflow_report_pdf

    report = {"project": "SPA demo", "projectId": 7, "workflowFile": '["workflow"]', "protocols": []}
    monkeypatch.setattr(workflow_report, "reportData", lambda *args, **kwargs: report)
    monkeypatch.setattr(workflow_report_pdf, "render", lambda report, methods, version: b"%PDF-fake " +
                        str(methods).encode())
    client = _client(router, [])
    workflow = client.post("/help-chat/report", json={"projectId": 7, "protocolId": "37", "format": "workflow"})
    assert workflow.text == '["workflow"]'
    assert 'filename="SPA_demo_up_to_37_workflow.json"' in workflow.headers["content-disposition"]
    pdf = client.post("/help-chat/report", json={"projectId": 7})
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content == b"%PDF-fake None"


def test_AReportOfWhatLedToTheFinalResults(router, monkeypatch):
    from app.backend.api.services import workflow_report, workflow_report_pdf

    asked = []
    monkeypatch.setattr(workflow_report, "reportData", lambda *args, **kwargs: asked.append((args[4], kwargs)) or {
        "project": "SPA demo", "projectId": 7, "workflowFile": "[]", "protocols": []})
    monkeypatch.setattr(workflow_report_pdf, "render", lambda report, methods, version: b"%PDF")
    final = []
    monkeypatch.setattr(router, "_finalProtocols", lambda mapper, projectId: list(final))
    client = _client(router, [])
    assert client.post("/help-chat/report", json={"projectId": 7, "final": True}).status_code == 400
    final[:] = ["145", "150"]
    pdf = client.post("/help-chat/report", json={"projectId": 7, "final": True, "methods": False})
    assert 'filename="SPA_demo_final_report.pdf"' in pdf.headers["content-disposition"]
    assert asked == [(["145", "150"], {"final": True})]


def test_AReportIsKeptInAFolderOfTheFileBrowser(router, monkeypatch):
    from app.backend.api.services import project_service, workflow_report, workflow_report_pdf

    monkeypatch.setattr(workflow_report, "reportData", lambda *args, **kwargs: {
        "project": "SPA demo", "projectId": 7, "workflowFile": '["workflow"]', "protocols": []})
    monkeypatch.setattr(workflow_report_pdf, "render", lambda report, methods, version: b"%PDF")
    saved = []
    monkeypatch.setattr(project_service.ProjectService, "saveToBrowserFolder",
                        lambda self, mapper, projectId, folder, name, content, extension: saved.append(
                            (folder, name, content, extension)) or {"success": True, "path": folder + "/" + name},
                        raising=False)
    client = _client(router, [])
    answer = client.post("/help-chat/report", json={"projectId": 7, "methods": False, "directoryPath": "/data/out",
                                                    "filename": "final.pdf"}).json()
    assert answer == {"success": True, "path": "/data/out/final.pdf"}
    client.post("/help-chat/report", json={"projectId": 7, "format": "workflow", "directoryPath": "/data/out"})
    assert saved == [("/data/out", "final.pdf", b"%PDF", ".pdf"),
                     ("/data/out", "SPA_demo_workflow.json", b'["workflow"]', ".json")]


def test_ReportWithMethodsFromTheAssistant(router, monkeypatch):
    from app.backend.api.services import workflow_report, workflow_report_pdf

    _turnOn(router)
    monkeypatch.setattr(workflow_report, "reportData", lambda *args, **kwargs: {"project": "SPA", "projectId": 7,
                                                                      "workflowFile": "", "protocols": []})
    monkeypatch.setattr(workflow_report, "writeMethods", lambda provider, report: {
        "text": "Methods text.", "usage": {"inputTokens": 5, "outputTokens": 2}})
    monkeypatch.setattr(workflow_report_pdf, "render", lambda report, methods, version: methods.encode())
    pdf = _client(router, ["assistant.use"]).post("/help-chat/report", json={"projectId": 7})
    assert pdf.content == b"Methods text."
    assert _Usage.rows[3]["questions"] == 1


def test_ReportWithoutThePdfLibraryIsSaid(router, monkeypatch):
    from app.backend.api.services import workflow_report, workflow_report_pdf

    monkeypatch.setattr(workflow_report, "reportData", lambda *args, **kwargs: {"project": "SPA", "projectId": 7,
                                                                      "workflowFile": "", "protocols": []})

    def missing(report, methods, version):
        raise workflow_report_pdf.ReportUnavailable("install reportlab")
    monkeypatch.setattr(workflow_report_pdf, "render", missing)
    response = _client(router, []).post("/help-chat/report", json={"projectId": 7})
    assert response.status_code == 501 and "reportlab" in response.json()["detail"]


def test_ApplySubsetChoosesTheRowsAgainAndUsesTheViewersAction(applying):
    client = _client(applying, ["assistant.use"])
    body = {"action": "subset", "projectId": 7, "protocolId": "5", "outputName": "outputCTF",
            "conditions": [{"column": "_resolution", "op": "<", "value": "5"}], "name": "good CTFs"}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "kept": 2, "total": 3, "made": ["CTFModel"], "classItems": None}
    assert _Service.calls == [("subset", [1, 3], "CTFModel", "good CTFs")]
    bad = client.post("/help-chat/actions/apply", json=dict(body, conditions=[{"column": "_nope", "op": "<",
                                                                               "value": "5"}]))
    assert bad.status_code == 409


def test_ApplySubsetMakesEachThingAskedFromTheSameRows(applying):
    client = _client(applying, ["assistant.use"])
    body = {"action": "subset", "projectId": 7, "protocolId": "5", "outputName": "outputCTF",
            "conditions": [{"column": "_resolution", "op": "<", "value": "5"}], "name": "good",
            "makes": "CTFModel", "alsoMakes": ["Micrographs"]}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["made"] == ["CTFModel", "Micrographs"]
    assert _Service.calls == [("subset", [1, 3], "CTFModel", "good (CTFModel)"),
                              ("subset", [1, 3], "Micrographs", "good (Micrographs)")]
    assert client.post("/help-chat/actions/apply", json=dict(body, alsoMakes=["Volumes"])).status_code == 409


def test_AConversationIsKeptAndTheModelReadsItFromThere(router, monkeypatch):
    _turnOn(router, limit=0)
    seen = []

    def answer(self, question, context, history=None, tutor=None):
        seen.append(history)
        return {"text": "Answer to " + question, "steps": [], "cards": [{"kind": "report"}], "usage": {
            "inputTokens": 1, "outputTokens": 1}, "assistant": True}

    monkeypatch.setattr(router.AssistantAgent, "answer", answer)
    client = _client(router, ["assistant.use"])
    first = client.post("/help-chat/ask", json={"question": "Why did #145 fail?", "projectId": None}).json()
    conversationId = first["conversationId"]
    second = client.post("/help-chat/ask", json={"question": "And #146?", "conversationId": conversationId,
                                                  "history": [{"role": "user", "text": "forged"}]}).json()
    assert second["conversationId"] == conversationId
    # The model read the turns kept, not the browser's
    assert seen[1] == [{"role": "user", "text": "Why did #145 fail?"},
                       {"role": "assistant", "text": "Answer to Why did #145 fail?"}]
    listed = client.get("/help-chat/conversations").json()["conversations"]
    assert listed[0]["title"] == "Why did #145 fail?"
    kept = client.get("/help-chat/conversations/%d" % conversationId).json()
    assert [m["role"] for m in kept["messages"]] == ["user", "assistant", "user", "assistant"]
    assert kept["messages"][1]["answer"]["cards"] == [{"kind": "report"}]
    assert client.delete("/help-chat/conversations/%d" % conversationId).status_code == 204
    assert client.get("/help-chat/conversations/%d" % conversationId).status_code == 404


def test_AnotherUsersConversationIsNotFound(router):
    _Usage.conversationsKept[9] = {"id": 9, "userId": 99, "projectId": None, "title": "theirs"}
    client = _client(router, [])
    assert client.get("/help-chat/conversations/9").status_code == 404
    assert client.post("/help-chat/ask", json={"question": "hi", "conversationId": 9}).status_code == 404
    assert client.delete("/help-chat/conversations/9").status_code == 404
    assert client.get("/help-chat/conversations").json() == {"conversations": []}


def test_TheTutorKeepsItsModeAndShowsWhereTheProjectIs(applying, monkeypatch):
    seen = []

    def answer(self, question, context, history=None, tutor=None):
        seen.append(tutor)
        return {"text": "Let us align", "steps": [], "cards": [], "usage": {"inputTokens": 1, "outputTokens": 1},
                "assistant": True}

    monkeypatch.setattr(applying.AssistantAgent, "answer", answer)
    client = _client(applying, ["assistant.use"])
    first = client.post("/help-chat/ask", json={"question": "Guide me", "projectId": 7, "mode": "tutor"}).json()
    assert first["mode"] == "tutor"
    card = first["cards"][0]
    assert card["kind"] == "tutorial" and card["road"] == "spa" and card["current"] == "micrographs"
    assert [stage["state"] for stage in card["stages"][:3]] == ["done", "running", "pending"]
    assert "micrographs [movie alignment]: running" in seen[0]
    # The next question goes on in tutor mode without saying it again
    second = client.post("/help-chat/ask", json={"question": "And now?", "projectId": 7,
                                                  "conversationId": first["conversationId"]}).json()
    assert second["mode"] == "tutor" and seen[1]
    assert client.get("/help-chat/conversations").json()["conversations"][0]["mode"] == "tutor"
    # An ordinary conversation is not the tutor
    plain = client.post("/help-chat/ask", json={"question": "hi", "projectId": 7}).json()
    assert "mode" not in plain and seen[2] is None


def test_TheTutorWithoutAProjectAsksToOpenOne(applying, monkeypatch):
    seen = []

    def answer(self, question, context, history=None, tutor=None):
        seen.append(tutor)
        return {"text": "Open your project", "steps": [], "cards": [], "usage": {"inputTokens": 1,
                                                                                 "outputTokens": 1}}

    monkeypatch.setattr(applying.AssistantAgent, "answer", answer)
    answer_ = _client(applying, ["assistant.use"]).post("/help-chat/ask", json={"question": "Guide me",
                                                                                "mode": "tutor"}).json()
    assert seen == [""] and answer_["cards"] == []


def test_TheTutorNeedsTheAssistant(router):
    client = _client(router, ["assistant.use"])
    assert client.post("/help-chat/ask", json={"question": "Guide me", "mode": "tutor"}).status_code == 400


def _withChildren(monkeypatch, module, outputs=None):
    _Service.affected = [{"protocolId": "37", "level": 0}, {"protocolId": "105", "runName": "subset",
                                                            "status": "finished"},
                         {"protocolId": "106", "runName": "initial", "status": "finished"}]
    monkeypatch.setattr(module.HelpChatPostgresqlMapper, "protocolOutputs",
                        lambda self, p, q: (outputs or {}).get(q, []))


def test_DuplicateAndLaunchTheCopy(applying):
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "duplicate", "projectId": 7, "protocolId": "37",
                                                             "launch": True})
    assert response.json() == {"ok": True, "newProtocolId": "200", "started": True}
    launched = _Service.calls[-1]
    assert launched[0] == "workflow" and launched[1]["protocolId"] == 9200 and launched[1]["scope"] == "single"
    assert launched[1]["params"] == {"inputParticles": "22.outputParticles"}


def test_CopyTheSubworkflowAsListedAndLaunchItsFirstCopy(applying, monkeypatch):
    _withChildren(monkeypatch, applying)
    client = _client(applying, ["assistant.use"])
    body = {"action": "copyworkflow", "projectId": 7, "protocolId": "37", "protocolIds": ["37", "105"]}
    # A protocol was added after it since the card: nothing is copied
    changed = client.post("/help-chat/actions/apply", json=body)
    assert changed.status_code == 409 and "changed" in changed.json()["detail"]
    assert _Service.calls == []
    response = client.post("/help-chat/actions/apply", json=dict(body, protocolIds=["37", "105", "106"], launch=True))
    assert response.json() == {"ok": True, "protocols": 3, "newProtocolId": "200", "started": True}
    assert _Service.calls[0] == ("duplicate", ["37", "105", "106"])
    assert _Service.calls[1][1]["protocolId"] == 9200 and _Service.calls[1][1]["scope"] == "all"


def test_ResetOnlyWhenNothingRuns(applying, monkeypatch):
    _withChildren(monkeypatch, applying, {"105": [{"outputName": "outputParticles"}]})
    _Service.affected[2]["status"] = "running"
    _Service.affected[2]["active"] = True
    client = _client(applying, ["assistant.use"])
    body = {"action": "reset", "projectId": 7, "protocolId": "37", "protocolIds": ["37", "105", "106"]}
    refused = client.post("/help-chat/actions/apply", json=body)
    assert refused.status_code == 409 and "#106" in refused.json()["detail"]
    _Service.affected[2].update(status="finished", active=False)
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "protocols": 3}
    assert _Service.calls == [("reset", 37)]


def test_DeleteFromNeedsTheSwitchTheSameListAndHowMany(applying, monkeypatch):
    _withChildren(monkeypatch, applying, {"105": [{"outputName": "outputParticles"}]})
    client = _client(applying, ["assistant.use"])
    body = {"action": "deletefrom", "projectId": 7, "protocolId": "37", "protocolIds": ["37", "105", "106"],
            "confirm": "3"}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403
    applying.AssistantSettings(None).save({"allowDelete": True}, 1)
    assert client.post("/help-chat/actions/apply", json=dict(body, confirm="37")).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, protocolIds=["37", "105"],
                                                             confirm="2")).status_code == 409
    assert _Service.calls == []
    # Children with results do not stop it (the card listed them), unlike deleting one protocol
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "protocols": 3}
    assert _Service.calls == [("delete", ["37", "105", "106"])]


def test_TagMadeWhenNewAndAddedToTheOthersTags(applying):
    _Service.tags = {"37": ["t1"]}
    _Usage.protocolRow = dict(_Usage.protocolRow)
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "tag", "projectId": 7, "protocolId": "37",
                                                             "protocolIds": ["37"], "tag": "  to  check "})
    assert response.json() == {"ok": True, "tag": "to check", "newTag": True, "tagged": ["37"]}
    assert _Service.calls == [("newTag", "to check"), ("tags", "37", ["t1", "t-new"])]
    again = client.post("/help-chat/actions/apply", json={"action": "tag", "projectId": 7, "protocolId": "37",
                                                          "protocolIds": ["37"], "tag": "GOOD"}).json()
    assert again["newTag"] is False and _Service.tags["37"] == ["t1", "t-new"] and again["tagged"] == []


def test_ARefusedLaunchIsToldInWords(applying, monkeypatch):
    def refuse(self, **kwargs):
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail=["Input particles: no particles", "Choose a volume"])

    monkeypatch.setattr(_Service, "executeProtocolWorkflow", refuse)
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "duplicate", "projectId": 7, "protocolId": "37",
                                                             "launch": True})
    assert response.status_code == 422
    assert response.json()["detail"] == "Input particles: no particles; Choose a volume"


def test_AFailedCopyIsToldInWords(applying, monkeypatch):
    def fail(self, mapper, projectId, items, protocolIdIsScipionId=False):
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Failed to restore duplicated protocol pointers")

    monkeypatch.setattr(_Service, "duplicateProtocol", fail)
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "duplicate", "projectId": 7, "protocolId": "37"})
    assert response.status_code == 422
    assert response.json()["detail"] == "The copy could not be made: Failed to restore duplicated protocol pointers"


def test_TagTakenOffOnlyWhereItIsAndTheTagStays(applying):
    _Service.tags = {"37": ["t1", "t9"], "38": ["t9"]}
    client = _client(applying, ["assistant.use"])
    body = {"action": "untag", "projectId": 7, "protocolId": "37", "protocolIds": ["37"], "tag": "good"}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "tag": "Good",
                                                                          "untagged": ["37"]}
    assert _Service.tags["37"] == ["t9"] and _Service.projectTags[0]["id"] == "t1"
    # Nothing to take off, and an unknown tag
    assert client.post("/help-chat/actions/apply", json=body).json()["untagged"] == []
    unknown = client.post("/help-chat/actions/apply", json=dict(body, tag="nope"))
    assert unknown.status_code == 409 and "no tag called nope" in unknown.json()["detail"]



def test_RenameKeepsWhatTheCardDidNotChange(applying):
    client = _client(applying, ["assistant.use"])
    body = {"action": "rename", "projectId": 7, "protocolId": "37",
            "renames": [{"field": "comment", "to": "old note\nthick ice"}]}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "name": "2D"}
    assert _Service.calls == [("rename", "37", "2D", "old note\nthick ice")]


def test_ScheduleAddsToTheWaitListAndLaunchesBySchedule(applying):
    _Usage.protocolRow = dict(_Usage.protocolRow, status="saved", params={"_prerequisites": "12"})
    client = _client(applying, ["assistant.use"])
    body = {"action": "schedule", "projectId": 7, "protocolId": "37", "protocolIds": ["37"]}
    # It cannot wait for itself
    refused = client.post("/help-chat/actions/apply", json=body)
    assert refused.status_code == 409 and "itself" in refused.json()["detail"]


def test_ScheduleLaunchesBySchedule(applying, monkeypatch):
    rows = {"37": dict(_Usage.protocolRow, status="saved", params={"_prerequisites": "12"}),
            "30": {"protocolId": "30", "label": "ctf", "className": "Ctf", "status": "running"}}
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: rows.get(str(protocolId)))
    client = _client(applying, ["assistant.use"])
    response = client.post("/help-chat/actions/apply", json={"action": "schedule", "projectId": 7,
                                                             "protocolId": "37", "protocolIds": ["30"]})
    assert response.json() == {"ok": True, "waitFor": ["30"]}
    kind, kwargs = _Service.calls[-1]
    assert kind == "launch" and kwargs["executeMode"] == "schedule" and kwargs["protocolIdIsScipionId"] is True
    assert kwargs["params"]["_prerequisites"] == "12,30"
    assert kwargs["params"]["inputParticles"] == "22.outputParticles"


def _manyRows(monkeypatch, statuses):
    rows = {protocolId: {"protocolId": protocolId, "label": "p" + protocolId, "className": "Prot2D",
                         "status": status, "params": {}} for protocolId, status in statuses.items()}
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: rows.get(str(protocolId)))
    return rows


def test_StopManyStopsTheOnesTheCardListed(applying, monkeypatch):
    _manyRows(monkeypatch, {"30": "running", "31": "scheduled"})
    client = _client(applying, ["assistant.use"])
    body = {"action": "stopmany", "projectId": 7, "protocolId": "30", "protocolIds": ["30", "31"]}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "done": ["30", "31"],
                                                                         "failed": []}
    assert _Service.calls == [("stop", ["30", "31"])]


def test_StopManyRefusesWhenThingsChanged(applying, monkeypatch):
    _manyRows(monkeypatch, {"30": "running", "31": "finished"})
    client = _client(applying, ["assistant.use"])
    body = {"action": "stopmany", "projectId": 7, "protocolId": "30", "protocolIds": ["30", "31"]}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.status_code == 409 and "changed" in response.json()["detail"]
    assert _Service.calls == []


def test_RelaunchManyEachWithItsOwnMode(applying, monkeypatch):
    _manyRows(monkeypatch, {"30": "failed", "31": "finished"})
    client = _client(applying, ["assistant.use"])
    body = {"action": "relaunchmany", "projectId": 7, "protocolId": "30", "protocolIds": ["30", "31"]}
    assert client.post("/help-chat/actions/apply", json=body).json()["done"] == ["30", "31"]
    sent = [(kwargs["protocolId"], kwargs["mode"], kwargs["scope"]) for _, kwargs in _Service.calls]
    assert sent == [(9030, "continue", "single"), (9031, "restart", "single")]
    # Restarting them all from scratch
    _Service.calls = []
    client.post("/help-chat/actions/apply", json=dict(body, mode="restart"))
    assert [kwargs["mode"] for _, kwargs in _Service.calls] == ["restart", "restart"]


def test_RelaunchManyWithDependingProtocolsNeedsAChoice(applying, monkeypatch):
    _manyRows(monkeypatch, {"30": "failed", "31": "finished"})
    _Service.affected = [{"protocolId": "40", "runName": "after"}]
    client = _client(applying, ["assistant.use"])
    body = {"action": "relaunchmany", "projectId": 7, "protocolId": "30", "protocolIds": ["30", "31"]}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, scope="all")).status_code == 200
    assert {kwargs["scope"] for _, kwargs in _Service.calls} == {"all"}


MOVIES = [{"className": "ProtImportMovies", "label": "import movies",
           "params": [{"name": name} for name in ("filesPath", "filesPattern", "samplingRate", "dataStreaming")]}]


def test_OnlyANameMakesAnEmptyProject(applying, monkeypatch):
    monkeypatch.setattr(_Service, "createProject", lambda self, mapper, data, user: {"id": 57}, raising=False)
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", lambda self, **kwargs: 1 / 0, raising=False)
    client = _client(applying, ["assistant.use", "projects.create"])
    body = {"action": "newproject", "projectId": 0, "protocolId": "", "name": "Test-Krios 27", "fields": {}}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "projectId": 57,
                                                                         "newProtocolId": None}


def test_NewProjectIsMadeWithItsImportSaved(applying, monkeypatch, tmp_path):
    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    monkeypatch.setattr(applying.help_index, "protocolsHelp", lambda: MOVIES)
    (tmp_path / "a.tiff").write_text("x")
    made = {}
    monkeypatch.setattr(_Service, "createProject", lambda self, mapper, data, user: made.setdefault(
        "project", {"id": 55, "name": data.name}), raising=False)
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", lambda self, **kwargs: made.setdefault(
        "workflow", kwargs["payload"].workflow) and {"created": [{"sourceId": "1", "newId": "2"}], "errors": []},
        raising=False)
    client = _client(applying, ["assistant.use", "projects.create"])
    body = {"action": "newproject", "projectId": 0, "protocolId": "", "name": "Krios 27",
            "fields": {"folder": str(tmp_path), "data": "movies", "pattern": "*.tiff", "samplingRate": 0.8}}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "projectId": 55,
                                                                         "newProtocolId": "2"}
    assert made["project"]["name"] == "Krios 27"
    assert made["workflow"][0]["filesPattern"] == "*.tiff" and made["workflow"][0]["samplingRate"] == 0.8
    # Without the permission to create projects
    refused = _client(applying, ["assistant.use"]).post("/help-chat/actions/apply", json=body)
    assert refused.status_code == 409


def test_AFailedImportTakesTheNewProjectAway(applying, monkeypatch, tmp_path):
    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    monkeypatch.setattr(applying.help_index, "protocolsHelp", lambda: MOVIES)
    (tmp_path / "a.tiff").write_text("x")
    deleted = []
    monkeypatch.setattr(_Service, "createProject", lambda self, mapper, data, user: {"id": 56}, raising=False)
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService",
                        lambda self, **kwargs: {"created": [], "errors": ["no such class"]}, raising=False)
    monkeypatch.setattr(_Service, "deleteProject", lambda self, mapper, user, projectId: deleted.append(projectId),
                        raising=False)
    client = _client(applying, ["assistant.use", "projects.create"])
    body = {"action": "newproject", "projectId": 0, "protocolId": "", "name": "p",
            "fields": {"folder": str(tmp_path), "data": "movies"}}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.status_code == 422 and "no such class" in response.json()["detail"]
    assert deleted == [56]


def test_NewProjectWithAWorkflowLaunchesItWithTheImportSaid(applying, monkeypatch, tmp_path):
    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    monkeypatch.setattr(applying.help_index, "protocolsHelp", lambda: MOVIES)
    (tmp_path / "a.tiff").write_text("x")
    content = [{"object.id": "1", "object.className": "ProtImportMovies", "filesPath": "/x", "samplingRate": 0.9},
               {"object.id": "2", "object.className": "ProtCryo2D", "inputParticles": "1.outputMovies"}]
    applied = []

    class Chains:
        def __init__(self, service, mapper, user):
            pass

        def template(self, templateId):
            return {"id": templateId, "name": "SPA"}

        def apply(self, *args):
            applied.append(args)
            return {"chainId": 4, "created": ["1", "2"], "launched": ["1"], "errors": []}

    monkeypatch.setattr(applying, "TemplateChains", Chains)
    monkeypatch.setattr(_Service, "materializeWorkflowTemplate", lambda self, templateId, values: content,
                        raising=False)
    monkeypatch.setattr(_Service, "createProject", lambda self, mapper, data, user: {"id": 58}, raising=False)
    client = _client(applying, ["assistant.use", "projects.create"])
    body = {"action": "newproject", "projectId": 0, "protocolId": "", "name": "Krios", "stops": ["2"],
            "fields": {"templateId": "WH:SPA", "folder": str(tmp_path), "samplingRate": 0.8}}
    answer = client.post("/help-chat/actions/apply", json=body).json()
    assert answer["projectId"] == 58 and answer["launched"] == ["1"] and answer["errors"] == []
    projectId, templateId, _, _, _, _, stops, _, launch, values = applied[0]
    assert (projectId, templateId, stops, launch) == (58, "WH:SPA", ["2"], True)
    assert values == {"1": {"filesPath": str(tmp_path), "filesPattern": "*.tiff", "samplingRate": 0.8}}


def test_WatchBeginsAndEnds(applying, monkeypatch):
    watches = []
    monkeypatch.setattr(_Usage, "activeWatch", lambda self, userId, projectId: next(
        (item for item in watches if not item.get("ended")), None), raising=False)
    monkeypatch.setattr(_Usage, "addWatch", lambda self, userId, projectId, hours, reference: watches.append(
        {"id": 1, "hours": hours, "until": "later"}) or watches[-1], raising=False)
    monkeypatch.setattr(_Usage, "saveWatch", lambda self, watchId, reference, state: None, raising=False)
    monkeypatch.setattr(_Usage, "endWatch", lambda self, watchId, reason: watches[0].update(ended=reason),
                        raising=False)
    monkeypatch.setattr(applying.streaming_watch, "projectName", lambda db, projectId: "Krios 27")
    monitor = importlib.import_module("app.backend.api.services.streaming_monitor")
    monkeypatch.setattr(monitor, "watchSnapshot", lambda mapper, projectId: {
        "streaming": True, "quality": {"items": 3}, "flow": {"acquisition": "active"}, "stalled": []})
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "projectProtocols", lambda self, projectId: [])
    client = _client(applying, ["assistant.use"])
    body = {"action": "watch", "projectId": 7, "protocolId": "", "hours": 6}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "until": "later"}
    assert watches[0]["hours"] == 6
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, action="unwatch")).json() == {"ok": True}
    assert watches[0]["ended"] == "user"


SCRIPT = "import json\nprint(json.load(open('inputs.json')))\n"


def _customRows(monkeypatch, module, added):
    rows = {"45": {"protocolId": "45", "label": "refine", "className": "ProtRefine", "status": "finished"}}
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: rows.get(str(protocolId)))
    monkeypatch.setattr(_Usage, "topProtocolId", lambda self, projectId: 60, raising=False)
    monkeypatch.setattr(_Usage, "pointerParams", lambda self, projectId, protocolId, forForm=False: {"inputs": "45.outputVolume"})
    monkeypatch.setattr(module.HelpChatPostgresqlMapper, "protocolOutputs", lambda self, p, q: [
        {"outputName": "outputVolume", "setClassName": "Volume"},
        {"outputName": "outputParticles", "setClassName": "SetOfParticles"}] if str(q) == "45" else [])

    def importWorkflow(self, mapper, projectId, currentUser, payload):
        added.append((payload.mode, payload.workflow))
        return {"created": [{"sourceId": payload.workflow[0]["object.id"], "newId": "61"}], "errors": []}

    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", importWorkflow, raising=False)


def test_CustomOperationIsAddedWithItsInputsAndLaunched(applying, monkeypatch):
    added = []
    _customRows(monkeypatch, applying, added)
    client = _client(applying, ["assistant.use", "protocols.customCode"])
    body = {"action": "custom", "projectId": 7, "protocolId": "", "name": "Negated map",
            "fields": {"inputs": [{"protocolId": "45", "output": "outputVolume"}], "script": SCRIPT,
                       "operation": "Negates the map"}}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.json() == {"ok": True, "newProtocolId": "61", "started": True}, response.text
    mode, workflow = added[0]
    assert mode == "append" and workflow[0]["object.id"] == "100060"
    assert workflow[0]["inputs"] == ["45.outputVolume"] and workflow[0]["script"] == SCRIPT
    launched = _Service.calls[-1]
    assert launched[0] == "workflow" and launched[1]["protocolId"] == 9061
    assert launched[1]["protocolClassName"] == "ProtCustomOperation" and launched[1]["mode"] == "restart"
    # One input is still a list
    assert launched[1]["params"] == {"inputs": ["45.outputVolume"]}


def test_CustomOperationNeedsItsPermissionAndAScriptThatCompiles(applying, monkeypatch):
    added = []
    _customRows(monkeypatch, applying, added)
    body = {"action": "custom", "projectId": 7, "protocolId": "", "name": "x",
            "fields": {"inputs": [{"protocolId": "45", "output": "outputVolume"}], "script": SCRIPT, "operation": "x"}}
    refused = _client(applying, ["assistant.use"]).post("/help-chat/actions/apply", json=body)
    assert refused.status_code == 409 and "protocols.customCode" in refused.json()["detail"]
    client = _client(applying, ["assistant.use", "protocols.customCode"])
    broken = dict(body, fields=dict(body["fields"], script="if True print(1)"))
    response = client.post("/help-chat/actions/apply", json=broken)
    assert response.status_code == 409 and "syntax error in line 1" in response.json()["detail"]
    assert added == [] and _Service.calls == []


def test_PlainOutputsAreReadWithTheirValue(router):
    outputs = [{"outputName": "boxSizeEven", "setClassName": "Integer", "size": None, "value": "184"},
               {"outputName": "outputMovies", "setClassName": "SetOfMovies", "size": 30, "value": None}]
    assert router._outputsRead(outputs) == [
        {"outputName": "boxSizeEven", "setClassName": "Integer", "size": None, "value": "184"},
        {"outputName": "outputMovies", "setClassName": "SetOfMovies", "size": 30}]


def test_ToldWhenProtocolsEndAndNoLonger(applying, monkeypatch):
    rows = {"137": {"protocolId": "137", "label": "3D H", "className": "Prot3D", "status": "running"},
            "111": {"protocolId": "111", "label": "3D H", "className": "Prot3D", "status": "finished"}}
    alerts = []
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: rows.get(str(protocolId)))
    monkeypatch.setattr(_Usage, "activeAlerts", lambda self, userId, projectId: list(alerts), raising=False)
    monkeypatch.setattr(_Usage, "addAlerts", lambda self, userId, projectId, ids: alerts.extend(ids), raising=False)
    monkeypatch.setattr(_Usage, "cancelAlerts", lambda self, userId, projectId, ids: [alerts.remove(item)
                                                                                     for item in ids], raising=False)
    client = _client(applying, ["assistant.use"])
    body = {"action": "alert", "projectId": 7, "protocolId": "137", "protocolIds": ["#137"]}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "protocols": ["137"]}
    assert alerts == ["137"]
    # Asked again, or for one that already ended: refused
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, protocolIds=["111"])).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, action="unalert")).json()["ok"] is True
    assert alerts == []


def test_TemporaryFilesOfTheCardAreFreed(applying, monkeypatch, tmp_path):
    project = tmp_path / "Workflow_2D"
    tmp = project / "Runs" / "000005_ProtRelion2D" / "tmp"
    tmp.mkdir(parents=True)
    (tmp / "partial.mrcs").write_bytes(b"x" * 10)
    monkeypatch.setattr(_Service, "getProjectDbRow", lambda self, mapper, projectId, user: {
        "id": projectId, "name": str(project), "access": _Service.access})
    rows = [{"protocolId": "5", "className": "ProtRelion2D", "status": "failed", "label": "2D"},
            {"protocolId": "6", "className": "ProtRefine", "status": "running", "label": "refine"}]
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "projectProtocols", lambda self, projectId: rows)
    background = importlib.import_module("app.backend.utils.background_delete")
    monkeypatch.setattr(background, "removeInBackground", lambda path: __import__("shutil").rmtree(path))
    client = _client(applying, ["assistant.use"])
    body = {"action": "cleantmp", "projectId": 7, "protocolId": "5", "protocolIds": ["5"]}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "protocols": ["5"], "bytes": 10}
    assert not tmp.exists()
    # Nothing left, or a running protocol: refused
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409
    assert client.post("/help-chat/actions/apply", json=dict(body, protocolIds=["6"])).status_code == 409
    _Service.access = "view"
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403


def test_MoreDataIsImportedIntoTheProjectAndLaunchedWhenComplete(applying, monkeypatch, tmp_path):
    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    movies = [dict(MOVIES[0], params=MOVIES[0]["params"] + [{"name": "voltage"}])]
    monkeypatch.setattr(applying.help_index, "protocolsHelp", lambda: movies)
    monkeypatch.setattr(_Usage, "topProtocolId", lambda self, projectId: 60, raising=False)
    (tmp_path / "a.tiff").write_text("x")
    sent = []
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", lambda self, **kwargs: sent.append(
        kwargs["payload"]) or {"created": [{"sourceId": "1060", "newId": "61"}], "errors": []}, raising=False)
    client = _client(applying, ["assistant.use"])
    fields = {"folder": str(tmp_path), "data": "movies", "pattern": "*.tiff", "samplingRate": 0.8, "voltage": 300}
    body = {"action": "addimport", "projectId": 7, "protocolId": "", "fields": fields}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "newProtocolId": "61",
                                                                         "started": True}
    assert sent[0].mode == "append" and sent[0].workflow[0]["filesPath"] == str(tmp_path)
    assert int(sent[0].workflow[0]["object.id"]) > 60
    assert _Service.calls[-1][0] == "workflow" and _Service.calls[-1][1]["mode"] == "restart"
    # Without the voltage: added, not launched (its form asks for it)
    _Service.calls = []
    response = client.post("/help-chat/actions/apply", json=dict(body, fields=dict(fields, voltage=None)))
    assert response.json() == {"ok": True, "newProtocolId": "61", "started": False} and _Service.calls == []
    # Only who works in the project
    _Service.access = "view"
    assert client.post("/help-chat/actions/apply", json=body).status_code == 403


def test_OutputsAreJoinedAndLaunched(applying, monkeypatch):
    rows = {pid: {"protocolId": pid, "label": "extract", "className": "ProtExtract", "status": "finished"}
            for pid in ("45", "52")}
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: rows.get(str(protocolId)))
    monkeypatch.setattr(_Usage, "topProtocolId", lambda self, projectId: 60, raising=False)
    monkeypatch.setattr(_Usage, "pointerParams", lambda self, projectId, protocolId, forForm=False: {
        "inputSets": ["45.outputParticles", "52.outputParticles"]})
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "protocolOutputs", lambda self, projectId, protocolId: [
        {"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 10}])
    added = []
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", lambda self, mapper, projectId, user, payload:
                        added.append(payload.workflow[0]) or {"created": [{"newId": "61"}], "errors": []},
                        raising=False)
    client = _client(applying, ["assistant.use"])
    body = {"action": "union", "projectId": 7, "protocolId": "", "name": "all particles",
            "fields": {"inputs": [{"protocolId": "45"}, {"protocolId": "52"}], "removeDuplicates": False}}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True, "newProtocolId": "61",
                                                                         "started": True}
    assert added[0]["inputSets"] == ["45.outputParticles", "52.outputParticles"]
    assert added[0]["object.label"] == "all particles" and added[0]["ignoreDuplicates"] is False
    launched = _Service.calls[-1][1]
    assert launched["protocolClassName"] == "ProtUnionSet" and launched["params"]["inputSets"][1] == "52.outputParticles"


def test_TheNextProtocolIsAddedFilledInAndNotLaunched(applying, monkeypatch):
    refine = {"className": "ProtRefine", "label": "3D refine", "params": [
        {"name": "inputParticles", "label": "Input particles", "pointer": True, "pointerClass": "SetOfParticles"},
        {"name": "maskDiameter", "label": "Mask diameter", "pointer": False, "default": 200}]}
    monkeypatch.setattr(applying.help_index, "protocolHelp", lambda className: refine)
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: {
        "protocolId": str(protocolId), "label": "subset", "className": "ProtSubset", "status": "finished"})
    monkeypatch.setattr(_Usage, "topProtocolId", lambda self, projectId: 60, raising=False)
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "protocolOutputs", lambda self, projectId, protocolId: [
        {"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 10}])
    added = []
    monkeypatch.setattr(_Service, "importWorkflowProtocolsService", lambda self, mapper, projectId, user, payload:
                        added.append(payload.workflow[0]) or {"created": [{"newId": "61"}], "errors": []},
                        raising=False)
    client = _client(applying, ["assistant.use"])
    body = {"action": "prepare", "projectId": 7, "protocolId": "31", "changes": {"maskDiameter": "180"},
            "fields": {"className": "ProtRefine", "inputs": [{"param": "inputParticles", "protocolId": "31",
                                                              "output": "outputParticles"}]}}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.json() == {"ok": True, "newProtocolId": "61"}, response.text
    assert added[0] == {"object.className": "ProtRefine", "object.id": "100060", "object.label": "3D refine",
                        "maskDiameter": 180, "inputParticles": "31.outputParticles"}
    # Saved, never launched
    assert not [call for call in _Service.calls if call[0] in ("launch", "workflow")]
    bad = client.post("/help-chat/actions/apply", json=dict(body, changes={"maskDiameter": "big"}))
    assert bad.status_code == 409


def test_TheProjectIsSharedWithWhoTheUserPicked(applying, monkeypatch):
    access = importlib.import_module("app.backend.api.services.access_service")
    events = importlib.import_module("app.backend.api.services.notify_events")
    database = importlib.import_module("app.backend.database")
    monkeypatch.setattr(access.AccessService, "listGroupNames", lambda self: [{"id": 10, "name": "facility"}])
    told = []
    monkeypatch.setattr(events, "projectShared", lambda *args: told.append(args[4:]))
    shared = []
    monkeypatch.setattr(_Service, "shareProjectWithUser", lambda self, **kwargs: shared.append(kwargs) or {
        "permission": kwargs["permission"]}, raising=False)
    client = _client(applying, ["assistant.use", "projects.share"])
    users = [{"id": 5, "email": "ana@lab.org", "firstName": "Ana", "lastName": "G"}]
    client.app.dependency_overrides[database.getMapperDependency] = lambda: type(
        "Mapper", (), {"db": None, "listUsers": lambda self, excludeUserId=None: users})()
    _Service.access = "manage"
    body = {"action": "share", "projectId": 7, "protocolId": "",
            "fields": {"level": "view", "userIds": [5], "groupIds": [10]}}
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.json() == {"ok": True, "level": "view", "users": 1, "groups": 1}, response.text
    assert shared[0]["targetUserIds"] == [5] and shared[0]["targetGroupIds"] == [10]
    assert shared[0]["permission"] == "view" and told == [([5], [10], "view")]
    # Someone no longer there is refused before anything is shared
    assert client.post("/help-chat/actions/apply", json=dict(body, fields=dict(body["fields"], userIds=[99]))
                       ).status_code == 409 and len(shared) == 1


def test_AFinalResultIsMarkedAndUnmarked(applying, monkeypatch):
    results = importlib.import_module("app.backend.mapper.project_results_mapper")
    marked = []
    monkeypatch.setattr(results.ProjectResultsPostgresqlMapper, "results", lambda self, projectId: list(marked))
    monkeypatch.setattr(results.ProjectResultsPostgresqlMapper, "mark", lambda self, projectId, protocolId, output,
                        note, userId: marked.append({"protocolId": protocolId, "outputName": output, "note": note,
                                                     "label": "refine"}))
    monkeypatch.setattr(results.ProjectResultsPostgresqlMapper, "unmark", lambda self, projectId, protocolId, output:
                        marked.clear())
    monkeypatch.setattr(_Usage, "protocol", lambda self, projectId, protocolId: {
        "protocolId": "145", "label": "refine", "className": "ProtRefine", "status": "finished"})
    monkeypatch.setattr(applying.HelpChatPostgresqlMapper, "protocolOutputs", lambda self, projectId, protocolId: [
        {"outputName": "outputVolume", "setClassName": "Volume", "size": None}])
    client = _client(applying, ["assistant.use"])
    body = {"action": "markresult", "projectId": 7, "protocolId": "145", "outputName": "outputVolume",
            "fields": {"note": "final map"}}
    assert client.post("/help-chat/actions/apply", json=body).json() == {"ok": True}
    assert marked == [{"protocolId": "145", "outputName": "outputVolume", "note": "final map", "label": "refine"}]
    assert client.post("/help-chat/actions/apply", json=dict(body, action="unmarkresult")).json() == {"ok": True}
    assert marked == []
    assert client.post("/help-chat/actions/apply", json=dict(body, action="unmarkresult")).status_code == 409


def test_ARelaunchGoesToTheQueueTheCardSaid(applying, monkeypatch):
    settings = importlib.import_module("app.backend.api.services.settings_service")
    monkeypatch.setattr(settings.SettingsService, "getRuntimeHostSettings", lambda self, mapper, user: {
        "queues": [{"name": "gpu", "params": [{"variableName": "JOB_TIME", "value": "24", "label": "Time"}]}]},
        raising=False)
    _Usage.protocolRow = {"protocolId": "37", "label": "2D", "className": "Prot2D", "status": "failed",
                          "params": {"numberOfClasses": 50}}
    client = _client(applying, ["assistant.use"])
    body = {"action": "relaunch", "projectId": 7, "protocolId": "37", "mode": "restart", "scope": "single",
            "queue": {"name": "gpu", "values": [{"name": "JOB_TIME", "value": "12"}]}}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 200
    params = _Service.calls[-1][1]["params"]
    assert params["_useQueue"] is True and params["_queueName"] == "gpu"
    assert params["_queueParams"] == {"JOB_TIME": "12"} and params["inputParticles"] == "22.outputParticles"
    # A queue the server does not have: refused, nothing launched
    _Service.calls = []
    refused = client.post("/help-chat/actions/apply", json=dict(body, queue={"name": "fast"}))
    assert refused.status_code == 409 and _Service.calls == []


def test_AProjectNamedInAnEarlierMessageIsNotReachableAfterMovingToAnother(applying, monkeypatch):
    seen = []
    monkeypatch.setattr(_Service, "listProjects", lambda self, mapper, user: [
        {"id": 7, "name": "/data/Workflow_2D_Xmipp"}, {"id": 30, "name": "/data/TestCryosparcClassify2D"}],
        raising=False)
    monkeypatch.setattr(applying.AssistantAgent, "answer", lambda self, *args, **kwargs: seen.append(
        (self.tools.currentProjectId, set(self.tools.namedProjectIds))) or {
        "text": "ok", "steps": [], "cards": [], "usage": {"inputTokens": 0, "outputTokens": 0}, "assistant": True})
    client = _client(applying, ["assistant.use"])
    history = [{"role": "user", "text": "Workflow_2D_Xmipp"}, {"role": "assistant", "text": "Done there"}]
    client.post("/help-chat/ask", json={"question": "a subset of the classes of 221", "projectId": 30,
                                        "history": history})
    assert seen[-1] == (30, set())
    # Named in this question: reachable
    client.post("/help-chat/ask", json={"question": "and in Workflow_2D_Xmipp?", "projectId": 30,
                                        "history": history})
    assert seen[-1] == (30, {7})


def test_ThePluginsPickedAreInstalledAsThePluginsPageDoes(applying, monkeypatch):
    import sys
    import types

    started = []

    async def installPlugin(pluginName, skipBinaries, currentUser):
        started.append((pluginName, skipBinaries, currentUser["id"]))
        return types.SimpleNamespace(taskId="task-%s" % pluginName)

    catalog = [{"pipName": "scipion-em-topaz", "name": "topaz", "installed": False},
               {"pipName": "scipion-em-relion", "name": "relion", "installed": True}]
    fake = types.SimpleNamespace(service=types.SimpleNamespace(getPlugins=lambda: catalog),
                                 installPlugin=installPlugin)
    monkeypatch.setitem(sys.modules, "app.backend.api.routers.plugin_router", fake)
    body = {"action": "installplugin", "projectId": 0, "protocolId": "",
            "fields": {"pipNames": ["scipion-em-topaz"]}}
    # Only who may manage plugins
    refused = _client(applying, ["assistant.use"]).post("/help-chat/actions/apply", json=body)
    assert refused.status_code == 403 and refused.json()["detail"] == "You may not install plugins"
    client = _client(applying, ["assistant.use", "plugins.manage"])
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.json() == {"ok": True, "installing": [{"pipName": "scipion-em-topaz",
                                                           "taskId": "task-scipion-em-topaz"}]}, response.text
    assert started == [("scipion-em-topaz", False, 3)]
    # One installed already is refused before anything starts
    again = client.post("/help-chat/actions/apply", json=dict(body, fields={"pipNames": ["scipion-em-relion"]}))
    assert again.status_code == 409 and len(started) == 1


def test_APluginIsUninstalledOnlyWhenConfirmedAndUnused(applying, monkeypatch):
    import sys
    import types

    removed = []

    async def uninstallPlugin(pluginName, currentUser):
        removed.append(pluginName)
        return types.SimpleNamespace(taskId="task-1")

    catalog = [{"pipName": "scipion-em-gctf", "name": "gctf", "installed": True, "dirName": "gctf"}]
    fake = types.SimpleNamespace(service=types.SimpleNamespace(getPlugins=lambda: catalog),
                                 uninstallPlugin=uninstallPlugin)
    monkeypatch.setitem(sys.modules, "app.backend.api.routers.plugin_router", fake)
    use = {"usage": {"protocols": 2, "projects": 1, "live": 0}, "dependents": []}
    monkeypatch.setattr(applying, "_pluginUse", lambda mapper, plugin: (use["usage"], use["dependents"]))
    client = _client(applying, ["assistant.use", "plugins.manage"])
    body = {"action": "uninstallplugin", "projectId": 0, "protocolId": "",
            "fields": {"pipName": "scipion-em-gctf", "confirm": "gctf"}}
    use["usage"] = {"protocols": 2, "projects": 1, "live": 1}
    assert client.post("/help-chat/actions/apply", json=body).status_code == 409 and not removed
    use["usage"]["live"] = 0
    wrong = client.post("/help-chat/actions/apply", json=dict(body, fields=dict(body["fields"], confirm="x")))
    assert wrong.status_code == 409 and not removed
    response = client.post("/help-chat/actions/apply", json=body)
    assert response.json() == {"ok": True, "pipName": "scipion-em-gctf", "taskId": "task-1"}, response.text
    assert removed == ["scipion-em-gctf"]
    assert _client(applying, ["assistant.use"]).post("/help-chat/actions/apply", json=body).status_code == 403


def test_TheFoldersTheUserGaveAreFound(router):
    assert router.foldersSaid(["process the data in /home/u/EMPIAR-11056/org.", "with 2D (see /data/x/)"]) \
        == ["/home/u/EMPIAR-11056/org", "/data/x/"]
    assert router.foldersSaid(["the import #216 and the workflow 2D Xmipp", "1/2 of them, or ./here"]) == []


def test_AFolderGivenKeepsTemplatesOffTheImportsThatExist(router):
    with pytest.raises(router.ProposalError, match="propose_new_project"):
        router._newDataGuard({"className": "ProtImportMovies", "protocolId": "216"}, ["/data/x"])
    # Without a folder, or from a protocol that is not an import, a template may hang from it
    router._newDataGuard({"className": "ProtImportMovies", "protocolId": "216"}, [])
    router._newDataGuard({"className": "XmippProtCTFConsensus", "protocolId": "286"}, ["/data/x"])


def test_TheModelKnowsTheFolderSaidATurnBefore(router, monkeypatch):
    _turnOn(router, limit=0)
    seen = []

    def answer(self, question, context, history=None, tutor=None):
        seen.append(list(self.tools.foldersSaid))
        return {"text": "ok", "steps": [], "cards": [], "usage": {"inputTokens": 1, "outputTokens": 1},
                "assistant": True}

    monkeypatch.setattr(router.AssistantAgent, "answer", answer)
    client = _client(router, ["assistant.use"])
    first = client.post("/help-chat/ask", json={"question": "Process the movies in /data/session_12"}).json()
    client.post("/help-chat/ask", json={"question": "With the 2D workflow", "conversationId": first["conversationId"]})
    assert seen == [["/data/session_12"], ["/data/session_12"]]


NOT_INSTALLED = [{"className": "ProtCryoloPicking", "label": "cryolo picking", "plugin": "scipion-em-sphire",
                  "doc": "Picks particles with crYOLO, a deep learning picker.", "params": [], "package": "sphire"},
                 {"className": "ProtGctf", "label": "ctf estimation", "plugin": "scipion-em-gctf",
                  "doc": "Estimates the CTF with Gctf on the GPU.", "params": [], "package": "gctf"}]


def test_TheSearchAlsoFindsProtocolsOfPluginsNotInstalled(router, monkeypatch):
    monkeypatch.setattr(router.protocol_catalog, "refreshInBackground", lambda: False)
    asked = []

    def notInstalled(classes, packages):
        asked.append((list(classes), list(packages)))
        return NOT_INSTALLED

    monkeypatch.setattr(router.protocol_catalog, "notInstalled", notInstalled)
    installed = [{"className": "XmippProtCTF", "package": "xmipp3", "label": "ctf", "doc": "", "params": []}]
    cards = router._notInstalledCards("pick particles with crYOLO", installed)
    assert [(card["className"], card["installed"], card["plugin"]) for card in cards] == [
        ("ProtCryoloPicking", False, "scipion-em-sphire")]
    assert asked == [(["XmippProtCTF"], ["xmipp3"])]
    assert router._notInstalledProtocol("ProtGctf", installed)["plugin"] == "scipion-em-gctf"
    assert router._notInstalledProtocol("XmippProtCTF", installed) is None


def test_AProtocolOfAPluginNotInstalledInstallsItFirst(router, monkeypatch):
    monkeypatch.setattr(router, "_pluginCatalog", lambda: [
        {"pipName": "scipion-em-sphire", "name": "sphire", "summary": "crYOLO picking", "installed": False},
        {"pipName": "scipion-em-sphire-extra", "name": "sphire extra", "summary": "", "installed": False}])
    card = router._installFirst(NOT_INSTALLED[0], 7, {"protocolId": "25"}, "to pick with crYOLO")
    assert card["action"] == "installplugin"
    assert [[match["pipName"] for match in item["matches"]] for item in card["found"]] == [["scipion-em-sphire"]]
    assert card["then"] == {"projectId": 7, "protocolId": "25", "className": "ProtCryoloPicking",
                            "label": "cryolo picking"}
    heard = router.assistant_plugins.summary(card)
    assert heard["then"].startswith("cryolo picking comes with this plugin")
