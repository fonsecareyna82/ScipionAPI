"""The help chat: a question, answered with ScipionWeb's own help (see services/help_chat.py), or by the AI assistant
when an administrator turned it on and the user may use it (see services/assistant_agent.py)."""
import re
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.backend.api.audit import recordAudit
from app.backend.api.dependencies import getCurrentUser
from app.backend.api.permissions import checkProjectAccess, hasPermission, requirePermission
from app.backend.api.services import help_index, protocol_catalog
from app.backend.api.services import assistant_outputs, assistant_plugins, assistant_prepare, assistant_share
from app.backend.api.services import (assistant_actions, assistant_custom, assistant_new_project, assistant_queues,
                                      assistant_union, custom_code, search_projects, streaming_watch,
                                      tutorial_progress)
from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.assistant_agent import (
    AssistantAgent, AssistantTools, LOG_BYTES, contextLine, namedProjects,
)
from app.backend.api.services.assistant_browse import WebReader
from app.backend.api.services.assistant_chains import TemplateChains
from app.backend.api.services.assistant_provider import AssistantProvider, AssistantProviderError
from app.backend.api.services.assistant_settings import (
    PROVIDERS, AssistantSettings, baseUrlOf, decryptKey, providerFor,
)
from app.backend.api.services.help_chat import MAX_QUESTION, HelpChat
from app.backend.database import getMapperDependency
from app.backend.mapper.assistant_mapper import AssistantPostgresqlMapper
from app.backend.mapper.help_chat_mapper import HelpChatPostgresqlMapper
from app.backend.mapper.postgresql import PostgresqlFlatMapper

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/help-chat", tags=["Help chat"])

MAX_PROJECTS = 200
MAX_PARAM_CHARS = 500


# How many turns of a conversation the assistant reads; how long a conversation's title is
MAX_HISTORY_TURNS = 12
TITLE_CHARS = 80
MAX_CONVERSATIONS = 100
TUTOR = "tutor"


class HistoryTurn(BaseModel):
    role: str = Field(..., max_length=16)
    text: str = Field("", max_length=20000)


class HelpQuestion(BaseModel):
    question: str = Field(..., max_length=MAX_QUESTION * 4)
    # Where the user is: the project open and the protocol selected in it (its Scipion id), if any
    projectId: Optional[int] = None
    protocolId: Optional[str] = Field(None, max_length=32)
    # The conversation so far, for the assistant (the rule-based answers do not use it); with conversationId the
    # server reads it from the conversation kept instead
    history: Optional[List[HistoryTurn]] = Field(None, max_items=40)
    # The conversation this question goes on (one of the user's own); a new one when left out
    conversationId: Optional[int] = None
    # "tutor": a new conversation where the assistant guides a new user step by step (kept with the conversation)
    mode: Optional[str] = Field(None, max_length=16)


class ActionPayload(BaseModel):
    action: str = Field(..., max_length=16)
    projectId: int
    # The protocol the action is about ("" for a whole template)
    protocolId: str = Field("", max_length=32)
    mode: Optional[str] = Field(None, max_length=16)
    # single: only this protocol (the ones depending on it are reset); all: its whole workflow
    scope: Optional[str] = Field(None, max_length=16)
    changes: Optional[Dict[str, Any]] = None
    # A delete is confirmed by writing the protocol's number
    confirm: Optional[str] = Field(None, max_length=32)
    # A template: which, from which output of protocolId (cut) or whole with its fields, its links to the project
    # (template ref -> project ref) and the template ids it stops after
    templateId: Optional[str] = Field(None, max_length=300)
    fromOutput: Optional[str] = Field(None, max_length=200)
    anchor: Optional[str] = Field(None, max_length=200)
    links: Optional[Dict[str, str]] = None
    stops: Optional[List[str]] = Field(None, max_items=200)
    fields: Optional[Dict[str, Any]] = None
    # A template only added (False), to start later
    launch: Optional[bool] = None
    # Going on with a chain after its stop protocolId ("" starts one that was only added)
    chainId: Optional[int] = None
    # A subset of protocolId's output kept by its values
    outputName: Optional[str] = Field(None, max_length=200)
    table: Optional[str] = Field(None, max_length=200)
    conditions: Optional[List[Dict[str, Any]]] = Field(None, max_items=6)
    makes: Optional[str] = Field(None, max_length=100)
    # Other things made from the same rows, one subset each (the classes and their particles)
    alsoMakes: Optional[List[str]] = Field(None, max_items=4)
    name: Optional[str] = Field(None, max_length=200)
    # A relaunch's queue: {name, values: [{name, value}]}; name "" to run it without one
    queue: Optional[Dict[str, Any]] = None
    # The protocols the card listed (a subworkflow, the protocols to tag): the apply refuses if they changed
    protocolIds: Optional[List[str]] = Field(None, max_items=200)
    # The tag's name to add
    tag: Optional[str] = Field(None, max_length=200)
    # A rename: the changes the card listed ({field: name|comment, to})
    renames: Optional[List[Dict[str, Any]]] = Field(None, max_items=2)
    # How long to watch a stream, in hours
    hours: Optional[int] = Field(None, ge=1, le=72)


class ReportPayload(BaseModel):
    projectId: int
    # Only what led to this protocol; all the project's protocols when left out
    protocolId: Optional[str] = Field(None, max_length=32)
    # pdf: the report; workflow: the workflow file to import and run again
    format: str = Field("pdf", max_length=16)
    # A methods text written by the assistant (when the user may use it)
    methods: bool = True
    # Only what led to the project's final results (the outputs marked as the good ones)
    final: bool = False
    # Kept in this folder of the file browser (with this name) instead of downloaded
    directoryPath: Optional[str] = Field(None, max_length=4096)
    filename: Optional[str] = Field(None, max_length=255)


class AssistantSettingsPayload(BaseModel):
    enabled: Optional[bool] = None
    provider: Optional[str] = None
    baseUrl: Optional[str] = Field(None, max_length=500)
    model: Optional[str] = Field(None, max_length=200)
    # None keeps the key there is; "" removes it
    key: Optional[str] = Field(None, max_length=2000)
    mode: Optional[str] = None
    allowDelete: Optional[bool] = None
    explainFailures: Optional[bool] = None
    summarizeSessions: Optional[bool] = None
    # 0: no limit
    dailyLimit: Optional[int] = None


def _assistantFor(mapper, currentUser) -> Optional[AssistantSettings]:
    settings = AssistantSettings(mapper.db)
    if hasPermission(currentUser, "assistant.use") and settings.ready():
        return settings
    return None


def _providerOf(stored: Dict[str, Any]):
    if stored.get("provider") == "anthropic":
        return providerFor(stored)
    return AssistantProvider(baseUrlOf(stored), decryptKey(stored.get("keyEncrypted")), stored.get("model") or "")


@router.get("/status")
def chatStatus(currentUser: dict = Depends(getCurrentUser),
               mapper: PostgresqlFlatMapper = Depends(getMapperDependency)) -> Dict[str, Any]:
    """Whether this user's questions go to the AI assistant, and how many are left today."""
    settings = _assistantFor(mapper, currentUser)
    if settings is None:
        return {"assistant": False}
    limit = int(settings.stored()["dailyLimit"] or 0)
    if limit <= 0:
        return {"assistant": True, "dailyLimit": 0}
    used = AssistantPostgresqlMapper(mapper.db).usageToday(int(currentUser["id"]))["questions"]
    return {"assistant": True, "dailyLimit": limit, "left": max(0, limit - used)}


def _canWork(project: Dict[str, Any]) -> bool:
    try:
        checkProjectAccess(project, "work")
        return True
    except HTTPException:
        return False


def _preflight(service, mapper, currentUser, projectId: int, protocolId: str, mode: str) -> Dict[str, Any]:
    """The protocols a relaunch would touch, as the protocol form asks before one."""
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId,
                                                           currentUser=currentUser):
        raise PermissionError("The user cannot see that project")
    return service.getProtocolWorkflowExecutionPreflight(mapper=mapper, projectId=projectId,
                                                         protocolId=int(protocolId), mode=mode) or {}


def _children(service, mapper, currentUser, projectId: int, protocol: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The protocols depending on one, each with whether it runs or has results (what blocks a delete)."""
    preflight = _preflight(service, mapper, currentUser, projectId, str(protocol["protocolId"]), "restart")
    children = []
    for item in preflight.get("affectedProtocols") or []:
        childId = str(item.get("protocolId"))
        if childId == str(protocol["protocolId"]):
            continue
        outputs = HelpChatPostgresqlMapper(mapper.db).protocolOutputs(projectId, childId)
        children.append({"protocolId": childId, "label": item.get("runName") or "", "status": item.get("status") or "",
                         "active": bool(item.get("active")), "hasOutputs": bool(outputs)})
    return children


def _subworkflow(service, mapper, currentUser, projectId: int, protocol: Dict[str, Any],
                 withOutputs: bool = False) -> List[Dict[str, Any]]:
    """The protocol and every protocol depending on it, the protocol first; with their outputs if asked."""
    preflight = _preflight(service, mapper, currentUser, projectId, str(protocol["protocolId"]), "restart")
    rootId = str(protocol["protocolId"])
    items = [{"protocolId": rootId, "label": protocol.get("label") or "", "className": protocol.get("className") or "",
              "status": protocol.get("status") or "",
              "active": (protocol.get("status") or "").lower() in assistant_actions.ACTIVE_STATUSES}]
    for item in preflight.get("affectedProtocols") or []:
        if str(item.get("protocolId")) != rootId:
            items.append({"protocolId": str(item.get("protocolId")), "label": item.get("runName") or "",
                          "status": item.get("status") or "", "active": bool(item.get("active"))})
    if withOutputs and len(items) <= assistant_actions.MAX_SUBWORKFLOW:
        outputs = HelpChatPostgresqlMapper(mapper.db)
        for item in items:
            item["outputs"] = outputs.protocolOutputs(projectId, item["protocolId"])
    return items


def _depending(service, mapper, currentUser, projectId: int, protocols: List[Dict[str, Any]],
               action: str) -> Dict[str, List[str]]:
    """Each protocol's depending protocols (only needed to relaunch, and only for the ones not running)."""
    if action != "relaunchmany":
        return {}
    return {str(protocol["protocolId"]): [item["protocolId"] for item in
                                          _subworkflow(service, mapper, currentUser, projectId, protocol)[1:]]
            for protocol in protocols
            if (protocol.get("status") or "").lower() not in assistant_actions.ACTIVE_STATUSES}


def _tagsOf(service, mapper, currentUser, projectId: int, protocolIds: List[str]) -> Dict[str, List[str]]:
    return {protocolId: list((service.listProtocolTags(mapper=mapper, projectId=projectId, protocolId=int(protocolId),
                                                      currentUser=currentUser, protocolIdIsScipionId=True)
                              or {}).get("tagIds") or []) for protocolId in protocolIds}


def _tagNames(service, mapper, currentUser, projectId: int, protocolId: str) -> List[str]:
    """The names of the protocol's tags, as the graph shows them."""
    try:
        ids = _tagsOf(service, mapper, currentUser, projectId, [str(protocolId)])[str(protocolId)]
        names = {str(tag.get("id")): tag.get("title") for tag in mapper.listProtocolTags(projectId=projectId) or []}
    except Exception:
        return []
    return [names[tagId] for tagId in ids if names.get(tagId)]


def _currentComment(service, mapper, currentUser, projectId: int, protocolId: str) -> str:
    """The protocol's comment as the graph shows it."""
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId,
                                                           currentUser=currentUser):
        raise PermissionError("The user cannot see that project")
    protocol = service._getScipionProtocolByScipionId(protocolId)
    getter = getattr(protocol, "getObjComment", None)
    return str((getter() if callable(getter) else getattr(protocol, "_objComment", "")) or "")


def _waitFor(mapper, projectId: int, protocolIds: List[str]) -> List[Dict[str, Any]]:
    helper = AssistantPostgresqlMapper(mapper.db)
    found = []
    for protocolId in dict.fromkeys(str(item) for item in protocolIds or []):
        row = helper.protocol(projectId, protocolId)
        if not row:
            raise ProposalError("There is no protocol %s in that project" % protocolId)
        found.append(row)
    return found


def _projectTag(mapper, projectId: int, title: str) -> Optional[Dict[str, Any]]:
    """The project's tag with that name, in any case."""
    wanted = title.strip().lower()
    return next((dict(tag) for tag in mapper.listProtocolTags(projectId=projectId) or []
                 if str(tag.get("title") or "").strip().lower() == wanted), None)


def _outputsRead(outputs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A protocol's outputs as the assistant reads them: a plain number or text with its value (e.g. a box size),
    the others without one."""
    return [{key: value for key, value in output.items() if key != "value" or value is not None}
            for output in outputs]


_FOLDER_SAID = re.compile(r"(?<![\w.~])(/[^\s`'\"<>|,;]+)")


def foldersSaid(texts: List[str]) -> List[str]:
    """The absolute paths the user wrote in these messages (e.g. 'process the data in /data/x')."""
    found: List[str] = []
    for text in texts:
        for match in _FOLDER_SAID.findall(str(text or "")):
            path = match.rstrip(".:)")
            if len(path) > 1 and path not in found:
                found.append(path)
    return found


def _newDataGuard(protocol: Dict[str, Any], folders: List[str]) -> None:
    """Data the user gives by its folder is new data: a template never hangs from an import that exists for it."""
    if folders and str(protocol.get("className") or "").startswith("ProtImport"):
        raise ProposalError(
            "The user gave the folder %s: that is new data to process with the template's own import, in a new "
            "project. Call propose_new_project with templateId and that folder instead (the name the user said, "
            "else the folder's last name); never a template hanging from the import #%s that exists."
            % (folders[-1], protocol.get("protocolId") or ""))


def _projectTools(mapper, currentUser, canPropose: bool = False, canDelete: bool = False,
                  authorization: str = "") -> AssistantTools:
    from app.backend.api.services.project_service import ProjectService
    from app.backend.api.services.protocol_failure import explainProtocolFailure

    service = ProjectService()
    seen: Dict[int, Optional[Dict[str, Any]]] = {}
    # The folders the user wrote in the latest messages (set by the caller on the tools)
    folders: List[str] = []

    def allowed(projectId: int) -> Dict[str, Any]:
        if projectId not in seen:
            seen[projectId] = service.getProjectDbRow(mapper, projectId, currentUser)
        if not seen[projectId]:
            raise PermissionError(projectId)
        return seen[projectId]

    def workable(projectId: int, protocolId: str) -> Dict[str, Any]:
        if not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not run things in it")
        protocol = AssistantPostgresqlMapper(mapper.db).protocol(projectId, protocolId)
        if not protocol:
            raise ProposalError("There is no protocol %s in that project" % protocolId)
        return protocol

    def listProjects():
        return [{"id": row.get("id"), "name": row.get("name")}
                for row in (service.listProjects(mapper, currentUser) or [])[:MAX_PROJECTS]]

    def listProtocols(projectId: int):
        allowed(projectId)
        return HelpChatPostgresqlMapper(mapper.db).projectProtocols(projectId)

    def protocolDetails(projectId: int, protocolId: str):
        allowed(projectId)
        row = AssistantPostgresqlMapper(mapper.db).protocol(projectId, protocolId)
        if not row:
            return None
        params = row.pop("params", None) or {}
        row["params"] = {key: (value if len(str(value)) <= MAX_PARAM_CHARS else str(value)[:MAX_PARAM_CHARS] + "…")
                         for key, value in params.items() if value not in (None, "", [], {})} \
            if isinstance(params, dict) else {}
        row["outputs"] = _outputsRead(HelpChatPostgresqlMapper(mapper.db).protocolOutputs(projectId, protocolId))
        row["tags"] = _tagNames(service, mapper, currentUser, projectId, protocolId)
        return row

    def protocolLog(projectId: int, protocolId: str, channel: str) -> str:
        allowed(projectId)
        window = service.readProtocolLogWindowService(projectId=projectId, protocolId=int(protocolId),
                                                      channel=channel, maxBytes=LOG_BYTES, mapper=mapper,
                                                      currentUser=currentUser, protocolIdIsScipionId=True)
        return (window or {}).get("content") or "(the log is empty)"

    def explainFailure(projectId: int, protocolId: str):
        allowed(projectId)
        return explainProtocolFailure(mapper, service, projectId, int(protocolId))

    def searchHelp(query: str):
        cards = HelpChat(help_index.protocolsHelp)._search(query, None, False).get("cards") or []
        return cards + _notInstalledCards(query, help_index.protocolsHelp())

    def proposeRelaunch(projectId: int, protocolId: str, changes: Dict[str, Any], reason: str, queue: Any = None):
        protocol = workable(projectId, protocolId)
        help_ = help_index.protocolHelp(protocol.get("className"))
        checked = assistant_actions.parameterChanges(protocol.get("params") or {}, help_, changes or {})
        mode, _ = assistant_actions.relaunchModes(protocol.get("status"), bool(checked))
        preflight = _preflight(service, mapper, currentUser, projectId, protocolId, mode)
        choice = assistant_queues.queueChoice(queue, _serverQueues(mapper, currentUser), protocol.get("params") or {})
        return assistant_actions.relaunchCard(projectId, protocol, help_, changes, preflight, reason, choice)

    def listQueues():
        return _serverQueues(mapper, currentUser)

    def proposeStop(projectId: int, protocolId: str, reason: str):
        return assistant_actions.stopCard(projectId, workable(projectId, protocolId), reason)

    def proposeNextStep(projectId: int, protocolId: str, className: str, reason: str, changes=None, inputs=None):
        source = None
        if not str(protocolId or "").strip():
            # One on its own, after none
            if not _canWork(allowed(projectId)):
                raise PermissionError("The user can only look at that project, not run things in it")
        else:
            source = workable(projectId, protocolId)
        help_ = help_index.protocolHelp(className)
        if help_ is None:
            missing = _notInstalledProtocol(className, help_index.protocolsHelp())
            if missing is not None:
                # Its plugin is installed first; then the chat asks the assistant again
                if not hasPermission(currentUser, "plugins.manage"):
                    raise ProposalError("%s comes with the plugin %s, which is not installed, and this user may not "
                                        "install plugins: tell them to ask an administrator to install it"
                                        % (missing.get("label") or className, missing["plugin"]))
                return _installFirst(missing, projectId, source, reason)
            # Not installed: said as the plain card says it
            return assistant_actions.nextStepCard(projectId, source, help_, reason)
        plan = _preparePlan(mapper, projectId, help_, source, changes, inputs)
        return assistant_prepare.card(projectId, source, help_, plan["links"], plan["values"], reason)

    def proposeDuplicate(projectId: int, protocolId: str, changes: Dict[str, Any], reason: str, launch: bool = False):
        protocol = workable(projectId, protocolId)
        return assistant_actions.duplicateCard(projectId, protocol, help_index.protocolHelp(protocol.get("className")),
                                               changes, reason, launch)

    def proposeSubworkflow(action: str, projectId: int, protocolId: str, reason: str, launch: bool = False):
        protocol = workable(projectId, protocolId)
        items = _subworkflow(service, mapper, currentUser, projectId, protocol, action != "copyworkflow")
        return assistant_actions.subworkflowCard(action, projectId, items, reason, launch)

    def proposeRename(projectId: int, protocolId: str, name: Optional[str], comment: Optional[str], reason: str,
                      addToComment: bool = False):
        protocol = workable(projectId, protocolId)
        return assistant_actions.renameCard(projectId, protocol,
                                            _currentComment(service, mapper, currentUser, projectId, protocolId),
                                            name, comment, reason, addToComment)

    def proposeSchedule(projectId: int, protocolId: str, waitFor: List[str], reason: str):
        protocol = workable(projectId, protocolId)
        depending = [item["protocolId"] for item in _subworkflow(service, mapper, currentUser, projectId, protocol)[1:]]
        return assistant_actions.scheduleCard(projectId, protocol, _waitFor(mapper, projectId, waitFor), depending,
                                              reason)

    def proposeTag(projectId: int, protocolIds: List[str], tag: str, reason: str, remove: bool = False):
        protocols = [workable(projectId, protocolId) for protocolId in dict.fromkeys(protocolIds)]
        tagged = _tagsOf(service, mapper, currentUser, projectId, [str(item["protocolId"]) for item in protocols])
        if remove and not tag.strip():
            tag = assistant_actions.tagToRemove(tagged, mapper.listProtocolTags(projectId=projectId) or [])
        title = assistant_actions.tagTitle(tag)
        return assistant_actions.tagCard(projectId, protocols, title, _projectTag(mapper, projectId, title),
                                         tagged, reason, remove)

    def proposeMany(projectId: int, action: str, protocolIds: List[str], reason: str):
        protocols = [workable(projectId, protocolId) for protocolId in dict.fromkeys(protocolIds)]
        return assistant_actions.manyCard(projectId, action, protocols,
                                          _depending(service, mapper, currentUser, projectId, protocols, action),
                                          reason)

    def proposeNewProject(args: Dict[str, Any]):
        if not hasPermission(currentUser, "projects.create"):
            raise PermissionError("The user may not create projects")
        if str(args.get("templateId") or "").strip():
            return assistant_new_project.workflowCard(
                _newProjectWorkflowPlan(chains, service, currentUser, args.get("name"), args, mapper),
                str(args.get("reason") or ""))
        data = assistant_new_project.plan(args.get("name"), args.get("folder"), args.get("data"),
                                          args.get("pattern"), args, args.get("streaming") is True,
                                          args.get("gainFile"), hasPermission(currentUser, "files.browseServer"),
                                          help_index.protocolsHelp(), _acquisitionReader(mapper))
        return assistant_new_project.card(data, str(args.get("reason") or ""))

    def proposeWatch(projectId: int, hours: Any, reason: str, stop: bool = False):
        project = allowed(projectId)
        name = streaming_watch.projectName(mapper.db, projectId) if project else ""
        active = AssistantPostgresqlMapper(mapper.db).activeWatch(currentUser["id"], projectId)
        if stop:
            return streaming_watch.unwatchCard(projectId, name, active, reason)
        from app.backend.api.services.streaming_monitor import watchSnapshot

        return streaming_watch.watchCard(projectId, name, watchSnapshot(mapper, projectId), hours, active, reason)

    def finalResults(projectId: int):
        allowed(projectId)
        from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

        return ProjectResultsPostgresqlMapper(mapper.db).results(projectId)

    def proposeResult(args: Dict[str, Any], remove: bool):
        projectId = int(args["projectId"])
        if not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not change it")
        return _resultCard(mapper, projectId, args.get("protocolId"), args.get("output"), args.get("note"), remove,
                           str(args.get("reason") or ""))

    def proposeUnion(args: Dict[str, Any]):
        projectId = int(args["projectId"])
        if not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not add to it")
        data = _unionPlan(mapper, projectId, args.get("inputs"), args.get("removeDuplicates"), args.get("title"))
        return assistant_union.card(projectId, data, str(args.get("reason") or ""))

    def proposeImport(args: Dict[str, Any]):
        projectId = int(args["projectId"])
        project = allowed(projectId)
        if not _canWork(project):
            raise PermissionError("The user can only look at that project, not add to it")
        data = _importPlan(currentUser, args, mapper)
        name = str(project.get("name") or "").rstrip("/").rsplit("/", 1)[-1]
        return assistant_new_project.addCard(projectId, name, data, str(args.get("reason") or ""))

    def proposeClean(projectId: int, protocolIds: List[str], reason: str):
        project = allowed(projectId)
        if not _canWork(project):
            raise PermissionError("The user can only look at that project, not change it")
        return _cleanCard(mapper, project, projectId, protocolIds, reason)

    def proposeAlert(projectId: int, protocolIds: List[str], reason: str, stop: bool = False):
        allowed(projectId)
        return _alertCard(mapper, currentUser, projectId, protocolIds, reason, stop)

    def proposeCustom(args: Dict[str, Any]):
        projectId = int(args["projectId"])
        if not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not run things in it")
        data = _customPlan(mapper, currentUser, projectId, args.get("inputs"), args.get("script"),
                           args.get("operation"), args.get("title"), args.get("samplingRate"))
        return assistant_custom.card(projectId, data, str(args.get("reason") or ""))

    def proposeDelete(projectId: int, protocolId: str, reason: str):
        protocol = workable(projectId, protocolId)
        outputs = HelpChatPostgresqlMapper(mapper.db).protocolOutputs(projectId, protocolId)
        return assistant_actions.deleteCard(projectId, protocol, outputs,
                                            _children(service, mapper, currentUser, projectId, protocol), reason)

    # The web's pages, read with the user's own sign-in (so as the user)
    readPage = WebReader(authorization).read if authorization else None
    chains = TemplateChains(service, mapper, currentUser)

    def listTemplates(query: str, projectId=None, fromProtocolId=None, fromOutput=None):
        if projectId is not None:
            allowed(int(projectId))
            if fromProtocolId:
                _newDataGuard(dict(AssistantPostgresqlMapper(mapper.db).protocol(int(projectId), fromProtocolId) or {},
                                   protocolId=fromProtocolId), folders)
        return chains.find(query, int(projectId) if projectId is not None else None, fromProtocolId, fromOutput)

    def listChains(projectId: int):
        allowed(projectId)
        return chains.chainsOf(projectId)

    def searchProjects(words: str, since: Optional[str], until: Optional[str], status: str,
                       inParameters: bool = False):
        return search_projects.search(AssistantPostgresqlMapper(mapper.db),
                                      [row["id"] for row in listProjects()], words, since, until, status,
                                      inParameters)

    def searchResolutions(words: str, betterThan: Any, worseThan: Any):
        from app.backend.api.services import search_resolutions
        from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper
        from app.backend.viewers.postgresql_fsc_reader import PostgresqlFscReader

        outputs = AssistantPostgresqlMapper(mapper.db).fscOutputs(
            [row["id"] for row in listProjects()], search_projects._words(words), search_resolutions.MAX_READ)
        results = ProjectResultsPostgresqlMapper(mapper.db)
        return search_resolutions.search(
            outputs, lambda output: PostgresqlFscReader(mapper.db, output["projectId"], output["protocolDbId"],
                                                        output["outputName"]).getFscRows(search_resolutions.THRESHOLD),
            results.results, betterThan, worseThan)

    def prepareReport(projectId: int, protocolId: Optional[str]):
        from app.backend.api.services.workflow_report import protocolIdsOf

        project = allowed(projectId)
        ids = protocolIdsOf(mapper, projectId, protocolId)
        card = {"kind": "report", "projectId": int(projectId), "protocolId": protocolId or "",
                "project": str(project.get("name") or "").rstrip("/").split("/")[-1], "protocols": len(ids)}
        final = [] if protocolId else _finalProtocols(mapper, projectId)
        if final:
            # The final results marked: by default only what led to them, the whole project as the other choice
            card.update(final=final, finalProtocols=len(protocolIdsOf(mapper, projectId, final)))
        return card

    def compareProtocols(projectId: int, protocolIds: List[str]):
        from app.backend.api.services import compare_protocols
        from app.backend.api.services.workflow_report import describeProtocol

        allowed(projectId)
        ids = list(dict.fromkeys(protocolIds))
        if not compare_protocols.MIN_PROTOCOLS <= len(ids) <= compare_protocols.MAX_PROTOCOLS:
            raise ValueError("Compare two to four protocols")
        assistant, help_ = AssistantPostgresqlMapper(mapper.db), HelpChatPostgresqlMapper(mapper.db)
        for pid in ids:
            if not assistant.protocol(projectId, pid):
                raise ValueError("There is no protocol %s in that project" % pid)
        comparison = compare_protocols.compare([describeProtocol(assistant, help_, projectId, pid) for pid in ids])
        return dict(comparison, projectId=int(projectId))

    def serverLog(which: str, node: Optional[str], search: str):
        from app.backend.api.services.server_logs import readLog

        return readLog(which, node, search)

    def showProtocol(projectId: int, protocolId: str):
        allowed(projectId)
        row = AssistantPostgresqlMapper(mapper.db).protocol(projectId, protocolId)
        if not row:
            raise ProposalError("There is no protocol %s in that project" % protocolId)
        return {"projectId": int(projectId), "protocolId": str(row["protocolId"]), "label": row.get("label") or ""}

    def openOutput(projectId: int, protocolId: str, outputName: str):
        allowed(projectId)
        row = AssistantPostgresqlMapper(mapper.db).protocol(projectId, protocolId)
        if not row:
            raise ProposalError("There is no protocol %s in that project" % protocolId)
        outputs = HelpChatPostgresqlMapper(mapper.db).protocolOutputs(projectId, str(row["protocolId"]))
        return assistant_outputs.viewerFor(projectId, row, outputs, outputName)

    def openProject(projectId: int):
        project = allowed(projectId)
        return {"projectId": int(projectId), "name": str(project.get("name") or "").rstrip("/").split("/")[-1]}

    def machineResources():
        from app.backend.api.services import resources
        from app.backend.api.services.job_monitoring_service import JobMonitoringService

        reports, error = JobMonitoringService().getNodeResources(timeout=2.0)
        return resources.forAssistant(resources.resourcesView(mapper.db, currentUser, reports,
                                                              available=bool(reports), error=error))

    def diskUsage(projectId: int):
        allowed(projectId)
        from app.backend.api.services import assistant_disk, project_storage
        from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper
        from app.backend.mapper.storage_mapper import StoragePostgresqlMapper

        storage = StoragePostgresqlMapper(mapper.db)
        measure = storage.projectRuns(projectId)
        if assistant_disk.stale(measure) and not (measure or {}).get("startedAt"):
            # Measured in the background, without the user waiting for the walk
            project_storage.requestMeasure(mapper.db, [projectId])
        return assistant_disk.usage(measure, HelpChatPostgresqlMapper(mapper.db).projectProtocols(projectId),
                                    AssistantPostgresqlMapper(mapper.db).inputEdges(projectId),
                                    ProjectResultsPostgresqlMapper(mapper.db).results(projectId))

    reading = {"finalResults": finalResults, "diskUsage": diskUsage, "listQueues": listQueues, "readPage": readPage, "listTemplates": listTemplates, "listChains": listChains,
               "showProtocol": showProtocol, "openProject": openProject, "openOutput": openOutput,
               "searchProjects": searchProjects, "searchResolutions": searchResolutions, "prepareReport": prepareReport,
               "compareProtocols": compareProtocols,
               "machineResources": machineResources,
               # The server's logs only for who runs the installation
               "serverLog": serverLog if (hasPermission(currentUser, "settings.manage")
                                         or hasPermission(currentUser, "jobs.manage")) else None}
    if not canPropose:
        tools = AssistantTools(listProjects, listProtocols, protocolDetails, protocolLog, explainFailure, searchHelp,
                               **reading)
        tools.foldersSaid = folders
        return tools

    def proposeTemplate(projectId: int, templateId: str, fromProtocolId: Optional[str], fromOutput: Optional[str],
                        anchor: Optional[str], reason: str):
        if fromProtocolId:
            _newDataGuard(dict(workable(projectId, fromProtocolId), protocolId=fromProtocolId), folders)
        elif not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not run things in it")
        return chains.card(projectId, chains.plan(projectId, templateId, fromProtocolId, fromOutput, anchor), reason)

    def proposeSubset(projectId: int, protocolId: str, outputName: str, table: str, conditions, makes, name: str,
                      reason: str, choice: Optional[Dict[str, Any]] = None):
        protocol = workable(projectId, protocolId)
        plan = _subsetPlan(service, mapper, projectId, protocolId, outputName, table, conditions, makes, choice)
        return {"kind": "action", "action": "subset", "projectId": int(projectId), "protocolId": str(protocolId),
                "label": protocol.get("label") or "", "outputName": outputName, "table": table,
                "conditions": plan["conditions"], "makes": plan["action"], "also": plan["also"],
                "classItems": plan["items"], "actions": plan["actions"],
                "total": plan["total"], "kept": len(plan["kept"]), "removed": len(plan["removed"]),
                "examples": plan["examples"], "name": name or "subset of %s" % outputName,
                "limit": plan["limit"], "sortBy": plan["sortBy"], "descending": plan["descending"],
                "reason": str(reason or "")[:500]}

    def proposeShare(projectId: int, names: Any, access: Any, reason: str):
        from app.backend.api.services.access_service import AccessService

        project = allowed(projectId)
        try:
            checkProjectAccess(project, "manage")
        except HTTPException:
            raise PermissionError("Only who manages the project can share it")
        found = assistant_share.find(names, mapper.listUsers(excludeUserId=currentUser["id"]) or [],
                                     AccessService(mapper.db).listGroupNames(), int(currentUser["id"]))
        name = str(project.get("name") or "").rstrip("/").split("/")[-1]
        return assistant_share.card(projectId, name, found, assistant_share.level(access), reason)

    def proposeInstallPlugin(names: Any, reason: str):
        return assistant_plugins.card(assistant_plugins.find(names, _pluginCatalog()), reason)

    def proposeUninstallPlugin(name: Any, reason: str):
        plugin = assistant_plugins.installedPlugin(name, _pluginCatalog())
        usage, dependents = _pluginUse(mapper, plugin)
        return assistant_plugins.uninstallCard(plugin, usage, dependents, reason)

    def proposeContinue(projectId: int, chainId: int, stopProtocolId: Optional[str], reason: str):
        if stopProtocolId:
            workable(projectId, stopProtocolId)
        elif not _canWork(allowed(projectId)):
            raise PermissionError("The user can only look at that project, not run things in it")
        return chains.continueCard(projectId, chainId, stopProtocolId, reason)

    tools = AssistantTools(listProjects, listProtocols, protocolDetails, protocolLog, explainFailure, searchHelp,
                          proposeRelaunch, proposeStop, proposeNextStep, proposeDuplicate,
                          proposeDelete if canDelete else None, proposeTemplate=proposeTemplate,
                          proposeContinue=proposeContinue, proposeSubset=proposeSubset,
                          proposeSubworkflow=proposeSubworkflow, proposeTag=proposeTag, proposeRename=proposeRename,
                          proposeSchedule=proposeSchedule, proposeMany=proposeMany,
                          proposeNewProject=proposeNewProject, proposeWatch=proposeWatch,
                          proposeCustom=proposeCustom if hasPermission(currentUser, custom_code.PERMISSION) else None,
                          proposeAlert=proposeAlert, proposeClean=proposeClean, proposeImport=proposeImport,
                          proposeUnion=proposeUnion, proposeResult=proposeResult,
                          proposeShare=proposeShare if hasPermission(currentUser, "projects.share") else None,
                          proposeInstallPlugin=proposeInstallPlugin
                          if hasPermission(currentUser, "plugins.manage") else None,
                          proposeUninstallPlugin=proposeUninstallPlugin
                          if hasPermission(currentUser, "plugins.manage") else None,
                          **reading)
    tools.foldersSaid = folders
    return tools


def _askAssistant(payload: HelpQuestion, settings: AssistantSettings, mapper, currentUser,
                  authorization: str = "", history: Optional[List[Dict[str, Any]]] = None,
                  tutor: bool = False) -> Dict[str, Any]:
    stored = settings.stored()
    usage = AssistantPostgresqlMapper(mapper.db)
    userId = int(currentUser["id"])
    # 0: no limit
    limit = int(stored["dailyLimit"] or 0)
    if limit > 0 and usage.usageToday(userId)["questions"] >= limit:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="You asked the assistant %d times today, the most allowed. "
                                   "It answers again tomorrow." % limit)
    project = protocol = None
    if payload.projectId is not None:
        from app.backend.api.services.project_service import ProjectService

        project = ProjectService().getProjectDbRow(mapper, payload.projectId, currentUser)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        if payload.protocolId:
            protocol = HelpChatPostgresqlMapper(mapper.db).protocol(int(payload.projectId), payload.protocolId)
    progress = None
    if tutor and project:
        progress = tutorial_progress.progress(usage.projectOutputs(int(payload.projectId)))
    propose = stored.get("mode") == "propose"
    tools = _projectTools(mapper, currentUser, propose, propose and bool(stored.get("allowDelete")), authorization)
    turns = history if history is not None else [turn.dict() for turn in payload.history or []]
    # The data folders the user gave lately: the answer naming the workflow often comes a turn after the folder
    tools.foldersSaid[:] = foldersSaid([str(turn.get("text") or "") for turn in turns
                                        if turn.get("role") == "user"][-3:] + [payload.question])
    if project:
        tools.currentProjectId = int(payload.projectId)
        # Another project is reachable only when this question names it: earlier messages may speak of a project
        # the user has left since
        try:
            tools.namedProjectIds = namedProjects([payload.question],
                                                  ProjectService().listProjects(mapper, currentUser) or [])
        except Exception:
            logger.warning("Could not list the projects named in a question", exc_info=True)
    agent = AssistantAgent(_providerOf(stored), tools)
    try:
        answer = agent.answer(payload.question, contextLine(project, protocol),
                              turns,
                              (tutorial_progress.describe(progress) if progress else "") if tutor else None)
    except AssistantProviderError as error:
        logger.warning("The assistant could not answer: %s", error)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(error))
    if progress and progress.get("kind"):
        # Where the project is on its road, under every answer of the tutor
        answer["cards"] = [tutorial_progress.card(int(payload.projectId), progress)] + list(answer.get("cards") or [])
    tokens = answer.pop("usage")
    usage.addUsage(userId, 1, tokens["inputTokens"], tokens["outputTokens"])
    if limit > 0:
        answer["left"] = max(0, limit - usage.usageToday(userId)["questions"])
    return answer


@router.post("/ask")
def ask(payload: HelpQuestion, request: Request, currentUser: dict = Depends(getCurrentUser),
        mapper: PostgresqlFlatMapper = Depends(getMapperDependency)) -> Dict[str, Any]:
    """{text, cards}: a short sentence and the pieces of help that answer the question; from the assistant, also
    the steps it took and how many questions are left today."""
    conversations = AssistantPostgresqlMapper(mapper.db)
    userId = int(currentUser["id"])
    history = None
    mode = TUTOR if payload.mode == TUTOR else ""
    if payload.conversationId is not None:
        conversation = conversations.conversation(userId, payload.conversationId)
        if not conversation:
            raise HTTPException(status_code=404, detail="Conversation not found")
        mode = conversation.get("mode") or ""
        # The turns kept, not the ones the browser sends
        history = [{"role": row["role"], "text": row["text"]}
                   for row in conversations.messages(payload.conversationId, MAX_HISTORY_TURNS)]
    settings = _assistantFor(mapper, currentUser)
    if settings is not None:
        answer = _askAssistant(payload, settings, mapper, currentUser, request.headers.get("authorization") or "",
                               history, mode == TUTOR)
    elif mode == TUTOR:
        raise HTTPException(status_code=400, detail="The tutor needs the AI assistant, which is not on for you")
    else:
        answer = _askByRules(payload, mapper, currentUser)
    if mode:
        answer["mode"] = mode
    answer["conversationId"] = _keepTurn(conversations, userId, payload, answer, mode)
    return answer


def _keepTurn(conversations, userId: int, payload: HelpQuestion, answer: Dict[str, Any],
              mode: str = "") -> Optional[int]:
    """Keep the question and its answer in the user's conversation (a new one for a first question); the
    conversation's id. A conversation that cannot be kept does not lose the answer."""
    try:
        conversationId = payload.conversationId
        if conversationId is None:
            title = " ".join(payload.question.split())[:TITLE_CHARS]
            conversationId = conversations.addConversation(userId, payload.projectId, title, mode)
        conversations.addMessage(conversationId, "user", payload.question)
        kept = {key: value for key, value in answer.items() if key not in ("left", "conversationId")}
        conversations.addMessage(conversationId, "assistant", str(answer.get("text") or ""), kept)
        return conversationId
    except Exception:
        logger.warning("Could not keep the help chat conversation of user %s", userId, exc_info=True)
        return payload.conversationId


def _askByRules(payload: HelpQuestion, mapper, currentUser) -> Dict[str, Any]:
    """The answer of the help without a model (services/help_chat.py)."""
    projectProtocols = explainFailure = protocolOutputs = None
    if payload.projectId is not None:
        from app.backend.api.services.project_service import ProjectService
        from app.backend.api.services.protocol_failure import explainProtocolFailure

        service = ProjectService()
        if not service.getProjectDbRow(mapper, payload.projectId, currentUser):
            raise HTTPException(status_code=404, detail="Project not found")
        projectId = int(payload.projectId)

        def projectProtocols():
            return HelpChatPostgresqlMapper(mapper.db).projectProtocols(projectId)

        def protocolOutputs(protocolId: str) -> List[Dict[str, Any]]:
            return HelpChatPostgresqlMapper(mapper.db).protocolOutputs(projectId, protocolId)

        def explainFailure(protocolId: str) -> Dict[str, Any]:
            try:
                return explainProtocolFailure(mapper, service, projectId, int(protocolId))
            except Exception:
                logger.warning("Could not explain the failure of protocol %s", protocolId, exc_info=True)
                return {}

    chat = HelpChat(help_index.protocolsHelp, projectProtocols, explainFailure, protocolOutputs=protocolOutputs)
    return chat.answer(payload.question, payload.protocolId)


@router.post("/actions/apply")
def applyAction(payload: ActionPayload, currentUser: dict = Depends(getCurrentUser),
                mapper: PostgresqlFlatMapper = Depends(getMapperDependency)) -> Dict[str, Any]:
    """Run what the user confirmed on an assistant's card, checked again as things are now, through the same
    services as the web's own buttons."""
    from app.backend.api.services.project_service import ProjectService

    settings = _assistantFor(mapper, currentUser)
    stored = settings.stored() if settings is not None else {}
    if settings is None or stored.get("mode") != "propose":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The assistant may not propose actions")
    if payload.action in ("delete", "deletefrom") and not stored.get("allowDelete"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The assistant may not propose deletes")
    service = ProjectService()
    if payload.action == "newproject":
        return _applyNewProject(payload, service, mapper, currentUser)
    if payload.action == "installplugin":
        return _applyInstallPlugin(payload, currentUser)
    if payload.action == "uninstallplugin":
        return _applyUninstallPlugin(payload, mapper, currentUser)
    project = service.getProjectDbRow(mapper, payload.projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if payload.action in ("watch", "unwatch"):
        return _applyWatch(payload, mapper, currentUser)
    if payload.action in ("alert", "unalert"):
        return _applyAlert(payload, mapper, currentUser)
    checkProjectAccess(project, "work")
    if payload.action in ("template", "continue"):
        return _applyChain(payload, service, mapper, currentUser)
    if payload.action == "subset":
        return _applySubset(payload, service, mapper, currentUser)
    if payload.action in ("copyworkflow", "reset", "deletefrom"):
        return _applySubworkflow(payload, service, mapper, currentUser)
    if payload.action in ("tag", "untag"):
        return _applyTag(payload, service, mapper, currentUser)
    if payload.action == "rename":
        return _applyRename(payload, service, mapper, currentUser)
    if payload.action == "schedule":
        return _applySchedule(payload, service, mapper, currentUser)
    if payload.action in ("stopmany", "relaunchmany"):
        return _applyMany(payload, service, mapper, currentUser)
    if payload.action == "custom":
        return _applyCustom(payload, service, mapper, currentUser)
    if payload.action in ("markresult", "unmarkresult"):
        return _applyResult(payload, mapper, currentUser)
    if payload.action == "union":
        return _applyUnion(payload, service, mapper, currentUser)
    if payload.action == "prepare":
        return _applyPrepare(payload, service, mapper, currentUser)
    if payload.action == "share":
        return _applyShare(payload, service, mapper, currentUser, project)
    if payload.action == "addimport":
        return _applyImport(payload, service, mapper, currentUser)
    if payload.action == "cleantmp":
        return _applyClean(payload, mapper, currentUser, project)
    protocol = AssistantPostgresqlMapper(mapper.db).protocol(payload.projectId, payload.protocolId)
    try:
        help_ = help_index.protocolHelp((protocol or {}).get("className"))
        hasChildren = False
        if payload.action == "relaunch" and protocol is not None:
            preflight = _preflight(service, mapper, currentUser, payload.projectId, payload.protocolId,
                                   payload.mode or "restart")
            hasChildren = any(str(item.get("protocolId")) != str(protocol["protocolId"])
                              for item in preflight.get("affectedProtocols") or [])
        children = _children(service, mapper, currentUser, payload.projectId, protocol) \
            if payload.action == "delete" and protocol is not None else None
        plan = assistant_actions.applyChecks(protocol, help_, payload.action, payload.mode or "", payload.scope,
                                             payload.changes or {}, hasChildren, payload.confirm, children)
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))

    answer: Dict[str, Any] = {"ok": True}
    if payload.action in ("stop", "duplicate", "delete"):
        if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                               currentUser=currentUser):
            raise HTTPException(status_code=404, detail="Project not found")
    if payload.action == "stop":
        result = service.stopProtocol(mapper, payload.projectId, [payload.protocolId],
                                      protocolIdIsScipionId=True) or {}
    elif payload.action == "delete":
        result = service.deleteProtocol(mapper, payload.projectId, [payload.protocolId],
                                        protocolIdIsScipionId=True,
                                        requestedBy="%s via the assistant" % currentUser.get("email")) or {}
    elif payload.action == "duplicate":
        from app.backend.models.protocol_model import DuplicateItem

        result = _duplicate(service, mapper, payload.projectId, [DuplicateItem(id=payload.protocolId)])
        copies = result.get("duplicated") or []
        if copies and not result.get("errors"):
            answer["newProtocolId"] = str(copies[0].get("newId"))
            if plan["params"]:
                # With the copy's inputs, as the form saves: a save without them leaves them empty
                params = dict(AssistantPostgresqlMapper(mapper.db).pointerParams(payload.projectId,
                                                                                 answer["newProtocolId"], forForm=True),
                              **plan["params"])
                _, saveErrors = service.saveProtocol(mapper, payload.projectId, answer["newProtocolId"],
                                                     protocol["className"], params, setToSave=True,
                                                     protocolIdIsScipionId=True)
                result = dict(result, errors=list(result.get("errors") or []) + list(saveErrors or []))
            if payload.launch and not result.get("errors"):
                launched = _launchCopy(service, mapper, currentUser, payload.projectId, answer["newProtocolId"],
                                       protocol["className"], plan["params"], "single")
                result = dict(result, errors=list(launched.get("errors") or []))
                answer["started"] = not launched.get("errors")
    else:
        # With its inputs, as the protocol form relaunches one, and its queue if the card changed it
        try:
            choice = assistant_queues.queueChoice(payload.queue, _serverQueues(mapper, currentUser),
                                                  protocol.get("params") or {})
        except ProposalError as error:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
        params = dict(AssistantPostgresqlMapper(mapper.db).pointerParams(payload.projectId, payload.protocolId,
                                                                         forForm=True),
                      **plan["params"])
        params.update(assistant_queues.formParams(choice))
        result = _executeWorkflow(service, mapper, currentUser, payload.projectId, payload.protocolId,
                                  protocol["className"], params, plan["mode"], plan["scope"])
    errors = [str(error) for error in result.get("errors") or []]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                str(payload.protocolId), {"action": payload.action, "mode": plan.get("mode"),
                                          "scope": plan.get("scope"), "params": plan.get("params"),
                                          "queue": payload.queue, "newProtocolId": answer.get("newProtocolId"),
                                          "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return answer


def _launchCopy(service, mapper, currentUser, projectId: int, protocolId: str, className: str,
                params: Dict[str, Any], scope: str) -> Dict[str, Any]:
    """Launch a copy just made, with its inputs, as the protocol form launches a new protocol."""
    full = dict(AssistantPostgresqlMapper(mapper.db).pointerParams(projectId, protocolId, forForm=True),
                **(params or {}))
    return _executeWorkflow(service, mapper, currentUser, projectId, protocolId, className, full, "restart", scope)


def _duplicate(service, mapper, projectId: int, items) -> Dict[str, Any]:
    """The project's own copy (all or none); its refusal as errors, not raised."""
    try:
        return service.duplicateProtocol(mapper, projectId, items, protocolIdIsScipionId=True) or {}
    except HTTPException as error:
        return {"errors": ["The copy could not be made: %s" % "; ".join(_errorTexts(error.detail) or ["unknown"])]}


def _errorTexts(detail: Any) -> List[str]:
    """A service's error (a text, a list of texts, or {detail}) as texts the chat shows."""
    if isinstance(detail, (list, tuple)):
        return [text for item in detail for text in _errorTexts(item)]
    if isinstance(detail, dict):
        return _errorTexts(detail.get("detail") or detail.get("error") or detail.get("message") or str(detail))
    return [str(detail)] if detail not in (None, "") else []


def _executeWorkflow(service, mapper, currentUser, projectId: int, protocolId: str, className: str,
                     params: Dict[str, Any], mode: str, scope: str) -> Dict[str, Any]:
    """Launch or relaunch as the protocol form does: with the protocol's internal id (the launch takes an id as
    internal first, so the number the user sees could name another protocol of the project). Its refusals come
    back as errors, not raised."""
    from app.backend.runtime.protocol_identity import ProtocolIdentityResolver

    dbId = ProtocolIdentityResolver(mapper=mapper, projectId=projectId) \
        .resolvePostgresqlProtocolDbIdFromScipionProtocolId(protocolId)
    if dbId is None:
        return {"errors": ["Protocol #%s is not in the project any more" % protocolId]}
    try:
        return service.executeProtocolWorkflow(mapper=mapper, projectId=projectId, protocolId=int(dbId),
                                               protocolClassName=className, params=params, mode=mode, scope=scope,
                                               currentUserId=currentUser["id"]) or {}
    except HTTPException as error:
        return {"errors": _errorTexts(error.detail) or ["The launch was refused"]}


def _applySubworkflow(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Copy, reset or delete a protocol and everything depending on it, as the card listed them."""
    protocol = AssistantPostgresqlMapper(mapper.db).protocol(payload.projectId, payload.protocolId)
    try:
        if protocol is None:
            raise ProposalError("The protocol is not in the project any more")
        items = _subworkflow(service, mapper, currentUser, payload.projectId, protocol,
                             payload.action != "copyworkflow")
        if payload.action == "deletefrom":
            assistant_actions.deleteFromChecks(items, payload.protocolIds, payload.confirm)
        else:
            assistant_actions.subworkflowCard(payload.action, payload.projectId, items)
            assistant_actions.sameProtocols(payload.protocolIds, items)
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    ids = [item["protocolId"] for item in items]
    answer: Dict[str, Any] = {"ok": True, "protocols": len(ids)}
    if payload.action == "reset":
        result = service.resetProtocolFrom(mapper, payload.projectId, int(payload.protocolId)) or {}
    elif payload.action == "deletefrom":
        result = service.deleteProtocol(mapper, payload.projectId, ids, protocolIdIsScipionId=True,
                                        requestedBy="%s via the assistant" % currentUser.get("email")) or {}
    else:
        from app.backend.models.protocol_model import DuplicateItem

        result = _duplicate(service, mapper, payload.projectId, [DuplicateItem(id=item) for item in ids])
        copies = {str(item.get("sourceId")): str(item.get("newId")) for item in result.get("duplicated") or []}
        if copies.get(str(protocol["protocolId"])):
            answer["newProtocolId"] = copies[str(protocol["protocolId"])]
        if payload.launch and answer.get("newProtocolId") and not result.get("errors"):
            # The copy of the first protocol with everything after it
            launched = _launchCopy(service, mapper, currentUser, payload.projectId, answer["newProtocolId"],
                                   protocol["className"], {}, "all")
            result = dict(result, errors=list(launched.get("errors") or []))
            answer["started"] = not launched.get("errors")
    errors = [str(error) for error in result.get("errors") or []]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                str(payload.protocolId), {"action": payload.action, "protocols": ids,
                                          "newProtocolId": answer.get("newProtocolId"),
                                          "launch": bool(payload.launch), "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return answer


def _applyTag(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Add the tag (made if the project has none with that name) to the protocols the card listed."""
    from app.backend.api.schemas.tags_schema import ProtocolTagCreateIn

    helper = AssistantPostgresqlMapper(mapper.db)
    try:
        title = assistant_actions.tagTitle(payload.tag)
        ids = list(dict.fromkeys(str(item) for item in payload.protocolIds or []))
        if not ids or len(ids) > assistant_actions.MAX_TAGGED:
            raise ProposalError("Say which protocols to tag (at most %d)" % assistant_actions.MAX_TAGGED)
        missing = [protocolId for protocolId in ids if not helper.protocol(payload.projectId, protocolId)]
        if missing:
            raise ProposalError("Not in the project any more: %s" % ", ".join("#%s" % item for item in missing))
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    tag = _projectTag(mapper, payload.projectId, title)
    if payload.action == "untag":
        return _removeTag(payload, service, mapper, currentUser, tag, title, ids)
    created = tag is None
    if created:
        tag = service.createProjectTag(mapper=mapper, projectId=payload.projectId, currentUser=currentUser,
                                       payload=ProtocolTagCreateIn(title=title))
    current = _tagsOf(service, mapper, currentUser, payload.projectId, ids)
    tagged = []
    for protocolId in ids:
        if tag["id"] not in current[protocolId]:
            service.setProtocolTags(mapper=mapper, projectId=payload.projectId, protocolId=int(protocolId),
                                    tagIds=current[protocolId] + [tag["id"]], currentUser=currentUser,
                                    protocolIdIsScipionId=True)
            tagged.append(protocolId)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, ids[0],
                {"action": "tag", "tag": tag.get("title"), "created": created, "protocols": tagged})
    return {"ok": True, "tag": tag.get("title"), "newTag": created, "tagged": tagged}


def _applyRename(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Rename the protocol or change its comment, as the graph's own rename does."""
    protocol = AssistantPostgresqlMapper(mapper.db).protocol(payload.projectId, payload.protocolId)
    try:
        if protocol is None:
            raise ProposalError("The protocol is not in the project any more")
        name, comment = assistant_actions.renamed(
            protocol, _currentComment(service, mapper, currentUser, payload.projectId, payload.protocolId),
            payload.renames or [])
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    try:
        result = service.renameProtocol(mapper, payload.projectId, payload.protocolId, name, comment,
                                        protocolIdIsScipionId=True) or {}
    except HTTPException as error:
        result = {"errors": _errorTexts(error.detail)}
    errors = [str(error) for error in result.get("errors") or []]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                str(payload.protocolId), {"action": "rename", "name": name, "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "name": name}


def _applyMany(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Stop or relaunch the protocols the card listed, each as its own button would. One that fails does not
    stop the others: the answer says which went and which did not."""
    helper = AssistantPostgresqlMapper(mapper.db)
    listed = [str(item) for item in payload.protocolIds or []]
    try:
        protocols = [helper.protocol(payload.projectId, protocolId) for protocolId in listed]
        if not listed or None in protocols:
            raise ProposalError("A protocol of the card is not in the project any more")
        plan = assistant_actions.manyChecks(
            payload.action, protocols, _depending(service, mapper, currentUser, payload.projectId, protocols,
                                                  payload.action),
            listed, payload.mode == "restart", payload.scope)
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    done, failed = [], []
    if payload.action == "stopmany":
        if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                               currentUser=currentUser):
            raise HTTPException(status_code=404, detail="Project not found")
        try:
            result = service.stopProtocol(mapper, payload.projectId, plan["ids"], protocolIdIsScipionId=True) or {}
            errors = [str(error) for error in result.get("errors") or []]
        except HTTPException as error:
            errors = _errorTexts(error.detail) or ["The stop was refused"]
        if errors:
            failed = [{"protocolId": "", "error": "; ".join(errors)}]
        else:
            done = list(plan["ids"])
    else:
        classes = {str(item["protocolId"]): item.get("className") for item in protocols}
        for protocolId in plan["ids"]:
            params = helper.pointerParams(payload.projectId, protocolId, forForm=True)
            result = _executeWorkflow(service, mapper, currentUser, payload.projectId, protocolId,
                                      classes[protocolId], params, plan["modes"][protocolId], plan["scope"])
            errors = [str(error) for error in result.get("errors") or []]
            if errors:
                failed.append({"protocolId": protocolId, "error": "; ".join(errors)})
            else:
                done.append(protocolId)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                ",".join(plan["ids"])[:200], {"action": payload.action, "scope": plan.get("scope"),
                                              "modes": plan.get("modes"), "done": done,
                                              "failed": [item["protocolId"] for item in failed]})
    if not done:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="; ".join(("#%s: %s" % (item["protocolId"], item["error"])) if item["protocolId"]
                                             else item["error"] for item in failed) or "Nothing was done")
    return {"ok": True, "done": done, "failed": failed}


def _acquisitionReader(mapper):
    """Reads, as the facility's session watcher does, what the microscope wrote beside a folder's first file: with
    the detectors of the facility's microscopes (their calibrated pixels) and its calibration tolerance."""
    def read(folder: Path, first: str) -> Optional[Dict[str, Any]]:
        from app.backend.api.services.facility_session_watcher import readFirstMovie
        from app.backend.mapper.facility_microscope_mapper import FacilityMicroscopePostgresqlMapper

        detectors: List[Dict[str, Any]] = []
        tolerance = 0.10
        try:
            for microscope in FacilityMicroscopePostgresqlMapper(mapper.db).listMicroscopes():
                detectors += list(microscope.get("detectors") or [])
            from app.backend.api.services.facility_settings_service import FacilitySettingsService

            tolerance = float(FacilitySettingsService(mapper.db).values()["calibrationTolerancePercent"]) / 100
        except Exception:
            logger.debug("No facility detectors for the metadata reading", exc_info=True)
        return readFirstMovie(Path(folder) / first, Path(folder), detectors, None, tolerance)
    return read


def _newProjectWorkflowPlan(chains: TemplateChains, service, currentUser, name: Any,
                            given: Dict[str, Any], mapper=None) -> Dict[str, Any]:
    """A new project with a template: its import with what the user said, checked as things are now."""
    templateId = str(given.get("templateId") or "").strip()
    template = chains.template(templateId)
    content = service.materializeWorkflowTemplate(templateId, {})
    streaming = given.get("streaming")
    return assistant_new_project.workflowPlan(
        name, template, content, given.get("data"), given.get("folder"), given.get("pattern"), given,
        streaming if isinstance(streaming, bool) else None, given.get("gainFile"),
        hasPermission(currentUser, "files.browseServer"), help_index.protocolsHelp(),
        _acquisitionReader(mapper) if mapper is not None else None)


def _applyNewProjectWorkflow(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Make the project, add the template with its import as the card said, and launch up to its stops. A template
    that cannot be added takes the new project away again; protocols that could not be scheduled are told."""
    from app.backend.api.schemas.project_schema import ProjectCreate

    fields = payload.fields or {}
    chains = TemplateChains(service, mapper, currentUser)
    try:
        if not hasPermission(currentUser, "projects.create"):
            raise PermissionError("You may not create projects")
        data = _newProjectWorkflowPlan(chains, service, currentUser, payload.name, fields, mapper)
        if data.get("missing"):
            # Never launched with values that come from nowhere: the user says them
            raise ProposalError("Say the %s of these data: neither you, their metadata nor the template give it"
                                % " and the ".join(item[:1].lower() + item[1:] for item in data["missing"]))
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    known = {step["id"] for step in data["steps"]}
    stops = [str(item) for item in (payload.stops if payload.stops is not None else
                                    [step["id"] for step in data["steps"] if step["stop"]]) if str(item) in known]
    project = service.createProject(mapper, ProjectCreate(name=data["name"],
                                                          description="Made from the help chat"), currentUser)
    projectId = int(project["id"])
    result: Dict[str, Any] = {}
    errors: List[str] = []
    try:
        result = chains.apply(projectId, data["templateId"], None, None, None, {}, stops, {}, True,
                              {data["importId"]: data["overrides"]} if data.get("importId") else None)
    except ProposalError as error:
        errors = [str(error)]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The template was not added"]
    except Exception as error:
        logger.warning("Could not add the template to the new project %s", projectId, exc_info=True)
        errors = [str(error)]
    if errors:
        try:
            service.deleteProject(mapper, currentUser, projectId)
        except Exception:
            logger.warning("Could not take away the new project %s", projectId, exc_info=True)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", projectId, data["name"],
                {"action": "newproject", "templateId": data["templateId"], "folder": data.get("folder"),
                 "pattern": (data.get("files") or {}).get("pattern"), "launched": result.get("launched"),
                 "errors": (errors or result.get("errors") or [])[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="The project was not made: %s" % "; ".join(errors))
    return {"ok": True, "projectId": projectId, "newProtocolId": None, "chainId": result.get("chainId"),
            "created": result.get("created") or [], "launched": result.get("launched") or [],
            "errors": result.get("errors") or []}


def _applyNewProject(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Make the project, empty or with its import saved for the user to review; checked again as things are now.
    An import that cannot be added takes the new project away again."""
    from app.backend.api.schemas.project_schema import ProjectCreate
    from app.backend.api.schemas.protocols_schema import WorkflowImportRequest

    fields = payload.fields or {}
    if str(fields.get("templateId") or "").strip():
        return _applyNewProjectWorkflow(payload, service, mapper, currentUser)
    try:
        if not hasPermission(currentUser, "projects.create"):
            raise PermissionError("You may not create projects")
        data = assistant_new_project.plan(payload.name, fields.get("folder"), fields.get("data"),
                                          fields.get("pattern"), fields, fields.get("streaming") is True,
                                          fields.get("gainFile"), hasPermission(currentUser, "files.browseServer"),
                                          help_index.protocolsHelp(), _acquisitionReader(mapper))
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    project = service.createProject(mapper, ProjectCreate(name=data["name"],
                                                          description="Made from the help chat"), currentUser)
    projectId = int(project["id"])
    errors: List[str] = []
    protocolId = None
    if data["importClass"] is None:
        recordAudit(mapper, currentUser, "assistant.actionApplied", "project", projectId, data["name"],
                    {"action": "newproject"})
        return {"ok": True, "projectId": projectId, "newProtocolId": None}
    try:
        if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId,
                                                               currentUser=currentUser):
            raise RuntimeError("The new project could not be opened")
        imported = service.importWorkflowProtocolsService(
            mapper=mapper, projectId=projectId, currentUser=currentUser,
            payload=WorkflowImportRequest(workflow=[assistant_new_project.importProtocol(data)]))
        errors = [str(error) for error in imported.get("errors") or []]
        protocolId = next((str(item["newId"]) for item in imported.get("created") or []), None)
        if protocolId is None and not errors:
            errors = ["The import was not added"]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The import was not added"]
    except Exception as error:
        logger.warning("Could not add the import to the new project %s", projectId, exc_info=True)
        errors = [str(error)]
    if errors:
        try:
            service.deleteProject(mapper, currentUser, projectId)
        except Exception:
            logger.warning("Could not take away the new project %s", projectId, exc_info=True)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", projectId, data["name"],
                {"action": "newproject", "import": data["importClass"], "folder": data["folder"],
                 "pattern": (data["files"] or {}).get("pattern"), "files": (data["files"] or {}).get("count"),
                 "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="The project was not made: %s" % "; ".join(errors))
    return {"ok": True, "projectId": projectId, "newProtocolId": protocolId}


def _customPlan(mapper, currentUser, projectId: int, inputs: Any, script: Any, operation: Any,
                title: Any, samplingRate: Any = None) -> Dict[str, Any]:
    from app.backend.api.services.project_service import ProjectService

    protocols = AssistantPostgresqlMapper(mapper.db)
    outputs = HelpChatPostgresqlMapper(mapper.db)

    def columnsOf(protocolId: str, outputName: str) -> Optional[List[str]]:
        # A set's columns, as its metadata table names them (the script's CSV uses the same names)
        try:
            schema = ProjectService().getMetadataTableSchemaService(
                projectId=projectId, protocolId=int(protocolId), outputName=outputName, tableName="objects",
                mapper=mapper, protocolIdIsScipionId=True) or {}
        except Exception:
            logger.warning("Could not read the columns of %s.%s", protocolId, outputName, exc_info=True)
            return None
        return [str(column.get("name")) for column in schema.get("columns") or [] if column.get("name")]

    return assistant_custom.plan(inputs, script, operation, title, hasPermission(currentUser, custom_code.PERMISSION),
                                 lambda protocolId: protocols.protocol(projectId, protocolId),
                                 lambda protocolId: outputs.protocolOutputs(projectId, protocolId), columnsOf,
                                 samplingRate)


def _applyCustom(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Add the custom operation the card showed (checked again as the project is now) and launch it."""
    from types import SimpleNamespace

    from app.backend.api.services.assistant_chains import ID_MARGIN

    fields = payload.fields or {}
    try:
        data = _customPlan(mapper, currentUser, payload.projectId, fields.get("inputs"), fields.get("script"),
                           fields.get("operation"), payload.name, fields.get("samplingRate"))
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    helper = AssistantPostgresqlMapper(mapper.db)
    sourceId = helper.topProtocolId(payload.projectId) + ID_MARGIN
    protocolId = None
    try:
        imported = service.importWorkflowProtocolsService(
            mapper, payload.projectId, currentUser,
            SimpleNamespace(mode="append", workflow=[assistant_custom.workflowProtocol(data, sourceId)],
                            sourceProjectId=str(payload.projectId))) or {}
        errors = [str(error) for error in imported.get("errors") or []]
        protocolId = next((str(item["newId"]) for item in imported.get("created") or []), None)
        if protocolId is None and not errors:
            errors = ["The protocol was not added"]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The protocol was not added"]
    launched = False
    if protocolId is not None and not errors:
        params = helper.pointerParams(payload.projectId, protocolId, forForm=True)
        # Its inputs are a list, also when there is one (or none)
        if isinstance(params.get("inputs"), str):
            params["inputs"] = [params["inputs"]]
        params.setdefault("inputs", [])
        result = _executeWorkflow(service, mapper, currentUser, payload.projectId, protocolId,
                                  assistant_custom.CLASS_NAME, params, "restart", "single")
        errors = ["Protocol #%s was added but not launched: %s" % (protocolId, "; ".join(
            str(error) for error in result.get("errors")))] if result.get("errors") else []
        launched = not errors
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, protocolId or "",
                {"action": "custom", "title": data["title"], "operation": data["operation"],
                 "inputs": ["%s.%s" % (item["protocolId"], item["output"]) for item in data["inputs"]],
                 "script": data["script"], "newProtocolId": protocolId, "started": launched, "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "newProtocolId": protocolId, "started": True}


def _applyWatch(payload: ActionPayload, mapper, currentUser) -> Dict[str, Any]:
    """Begin or end watching a project for the user; begun with the stream as it is now."""
    from app.backend.api.services.streaming_monitor import watchSnapshot

    watches = AssistantPostgresqlMapper(mapper.db)
    name = streaming_watch.projectName(mapper.db, payload.projectId)
    active = watches.activeWatch(currentUser["id"], payload.projectId)
    try:
        if payload.action == "unwatch":
            streaming_watch.unwatchCard(payload.projectId, name, active)
            watches.endWatch(active["id"], "user")
            answer: Dict[str, Any] = {"ok": True}
        else:
            snapshot = watchSnapshot(mapper, payload.projectId)
            card = streaming_watch.watchCard(payload.projectId, name, snapshot, payload.hours, active)
            protocols = HelpChatPostgresqlMapper(mapper.db).projectProtocols(payload.projectId)
            start = streaming_watch.startingState(snapshot, protocols)
            row = watches.addWatch(currentUser["id"], payload.projectId, card["hours"], start["reference"])
            watches.saveWatch(row["id"], start["reference"], start["state"])
            answer = {"ok": True, "until": str(row.get("until") or "")}
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, name,
                {"action": payload.action, "hours": payload.hours})
    return answer


def _resultCard(mapper, projectId: int, protocolId: Any, output: Any, note: Any, remove: bool,
                reason: str = "") -> Dict[str, Any]:
    from app.backend.api.services.project_results import resultCard
    from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

    protocols = AssistantPostgresqlMapper(mapper.db)
    outputs = HelpChatPostgresqlMapper(mapper.db)
    return resultCard(projectId, protocolId, output, note, remove,
                      lambda pid: protocols.protocol(projectId, pid),
                      lambda pid: outputs.protocolOutputs(projectId, pid),
                      ProjectResultsPostgresqlMapper(mapper.db).results(projectId), reason)


def _applyResult(payload: ActionPayload, mapper, currentUser) -> Dict[str, Any]:
    """Mark the output the card showed as a final result of the project (or no longer), checked again."""
    from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

    fields = payload.fields or {}
    try:
        card = _resultCard(mapper, payload.projectId, payload.protocolId, payload.outputName, fields.get("note"),
                           payload.action == "unmarkresult")
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    results = ProjectResultsPostgresqlMapper(mapper.db)
    if payload.action == "unmarkresult":
        results.unmark(payload.projectId, card["protocolId"], card["output"])
    else:
        results.mark(payload.projectId, card["protocolId"], card["output"], card["note"], currentUser["id"])
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, card["protocolId"],
                {"action": payload.action, "output": card["output"], "note": card["note"]})
    return {"ok": True}


def _serverQueues(mapper, currentUser) -> Dict[str, Any]:
    """The server's queues as the protocol form offers them."""
    from app.backend.api.services.settings_service import SettingsService

    try:
        host = SettingsService().getRuntimeHostSettings(mapper, currentUser)
    except Exception:
        logger.warning("Could not read the server's queues", exc_info=True)
        host = {}
    return assistant_queues.queuesOf(host)


def _finalProtocols(mapper, projectId: int) -> List[str]:
    """The protocols of the project's final results, each once."""
    from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

    try:
        results = ProjectResultsPostgresqlMapper(mapper.db).results(projectId)
    except Exception:
        logger.warning("Could not read the final results of project %s", projectId, exc_info=True)
        return []
    return list(dict.fromkeys(str(item["protocolId"]) for item in results if item.get("label") is not None))


def _unionPlan(mapper, projectId: int, inputs: Any, removeDuplicates: Any, title: Any) -> Dict[str, Any]:
    protocols = AssistantPostgresqlMapper(mapper.db)
    outputs = HelpChatPostgresqlMapper(mapper.db)
    return assistant_union.plan(inputs, removeDuplicates, title,
                                lambda protocolId: protocols.protocol(projectId, protocolId),
                                lambda protocolId: outputs.protocolOutputs(projectId, protocolId))


def _preparePlan(mapper, projectId: int, help_: Dict[str, Any], source: Optional[Dict[str, Any]], changes,
                 inputs) -> Dict[str, Any]:
    protocols = AssistantPostgresqlMapper(mapper.db)
    outputs = HelpChatPostgresqlMapper(mapper.db)
    return {"links": assistant_prepare.links(help_, inputs, str(source["protocolId"]) if source else None,
                                             lambda protocolId: protocols.protocol(projectId, protocolId),
                                             lambda protocolId: outputs.protocolOutputs(projectId, protocolId)),
            "values": assistant_prepare.values(help_, changes)}


def _applyShare(payload: ActionPayload, service, mapper, currentUser, project: Dict[str, Any]) -> Dict[str, Any]:
    """Share the project with the people and groups the user picked on the card, as the Share dialog does (the
    sharing itself checks the manage access and the sharing permission)."""
    from app.backend.api.services import notify_events
    from app.backend.api.services.access_service import AccessService

    fields = payload.fields or {}
    try:
        access = assistant_share.level(fields.get("level"))
        picked = assistant_share.chosen(fields.get("userIds"), fields.get("groupIds"),
                                        mapper.listUsers(excludeUserId=currentUser["id"]) or [],
                                        AccessService(mapper.db).listGroupNames(), int(currentUser["id"]))
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    share = service.shareProjectWithUser(mapper=mapper, projectId=payload.projectId, currentUser=currentUser,
                                         targetUserIds=picked["userIds"], permission=access,
                                         targetGroupIds=picked["groupIds"])
    name = str(project.get("name") or "").rstrip("/").split("/")[-1]
    recordAudit(mapper, currentUser, "projects.shared", "project", payload.projectId, name,
                {"userIds": picked["userIds"], "groupIds": picked["groupIds"], "level": access,
                 "from": "assistant"})
    try:
        notify_events.projectShared(mapper.db, currentUser, payload.projectId, name, picked["userIds"],
                                    picked["groupIds"], (share or {}).get("permission") or access)
    except Exception:
        logger.warning("Could not tell the users project %s was shared with", payload.projectId, exc_info=True)
    return {"ok": True, "level": access, "users": len(picked["userIds"]), "groups": len(picked["groupIds"])}


MAX_NOT_INSTALLED_CARDS = 3


def _notInstalled(installed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The protocols of the plugins that are not installed (from the catalog of every plugin's protocols)."""
    try:
        protocol_catalog.refreshInBackground()
        return protocol_catalog.notInstalled([item.get("className") for item in installed],
                                             [item.get("package") for item in installed])
    except Exception:
        logger.warning("The protocols of the plugins not installed could not be read", exc_info=True)
        return []


def _notInstalledCards(query: str, installed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The protocols of plugins not installed that match what is searched, after the installed ones: each says it is
    not installed and which plugin brings it."""
    others = _notInstalled(installed)
    if not others:
        return []
    pluginOf = {item["className"]: item["plugin"] for item in others}
    found = HelpChat(lambda: others, guide=lambda: [])._search(query, None, False).get("cards") or []
    return [dict(card, installed=False, plugin=pluginOf[card["className"]]) for card in found
            if card.get("kind") == "protocol" and card.get("className") in pluginOf][:MAX_NOT_INSTALLED_CARDS]


def _notInstalledProtocol(className: str, installed: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return next((item for item in _notInstalled(installed) if item["className"] == className), None)


def _installFirst(protocol: Dict[str, Any], projectId: int, source: Optional[Dict[str, Any]],
                  reason: str) -> Dict[str, Any]:
    """The card installing the plugin a protocol comes with; once installed, the chat asks for the protocol again."""
    card = assistant_plugins.card(assistant_plugins.find([protocol["plugin"]], _pluginCatalog()), reason)
    card["found"] = [dict(item, matches=[match for match in item["matches"] if match["pipName"] == protocol["plugin"]]
                          or item["matches"]) for item in card["found"]]
    card["then"] = {"projectId": int(projectId), "protocolId": str((source or {}).get("protocolId") or ""),
                    "className": protocol["className"], "label": protocol.get("label") or protocol["className"]}
    return card


def _pluginCatalog() -> List[Dict[str, Any]]:
    """The plugins of the catalog, as the Plugins page lists them (installed or not)."""
    return _pluginRouter().service.getPlugins() or []


def _pluginRouter():
    import importlib

    return importlib.import_module("app.backend.api.routers.plugin_router")


def _startPluginInstall(pluginName: str, currentUser) -> Dict[str, Any]:
    """Start a plugin's installation as the Plugins page's button does (its task, log and audit)."""
    import functools

    import anyio

    started = anyio.from_thread.run(functools.partial(_pluginRouter().installPlugin, pluginName=pluginName,
                                                      skipBinaries=False, currentUser=currentUser))
    return {"pipName": pluginName, "taskId": getattr(started, "taskId", None)}


def _applyInstallPlugin(payload: ActionPayload, currentUser) -> Dict[str, Any]:
    """Install the plugins the user picked on the card, each as its own task of the plugins worker."""
    if not hasPermission(currentUser, "plugins.manage"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You may not install plugins")
    try:
        picked = assistant_plugins.chosen((payload.fields or {}).get("pipNames"), _pluginCatalog())
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    tasks = [_startPluginInstall(name, currentUser) for name in picked]
    return {"ok": True, "installing": tasks}


def _pluginUse(mapper, plugin: Dict[str, Any]):
    """({protocols, projects, live} of a plugin's protocols in every project, the installed plugins needing it)."""
    classes = assistant_plugins.classesOf(plugin, help_index.protocolsHelp())
    return (AssistantPostgresqlMapper(mapper.db).classUsage(classes),
            assistant_plugins.dependentsOf(str(plugin["pipName"])))


def _applyUninstallPlugin(payload: ActionPayload, mapper, currentUser) -> Dict[str, Any]:
    """Uninstall the plugin the user confirmed by writing its name, checked again as things are now."""
    import functools

    import anyio

    if not hasPermission(currentUser, "plugins.manage"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You may not uninstall plugins")
    fields = payload.fields or {}
    plugins = _pluginCatalog()
    plugin = next((item for item in plugins if item.get("pipName") == str(fields.get("pipName") or "")), None)
    try:
        usage, dependents = _pluginUse(mapper, plugin) if plugin is not None else ({}, [])
        card = assistant_plugins.checkUninstall(fields.get("pipName"), fields.get("confirm"), plugins, usage,
                                                dependents)
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    started = anyio.from_thread.run(functools.partial(_pluginRouter().uninstallPlugin, pluginName=card["pipName"],
                                                      currentUser=currentUser))
    return {"ok": True, "pipName": card["pipName"], "taskId": getattr(started, "taskId", None)}


def _applyPrepare(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Add the protocol the card showed, its input linked and its values set (checked again as the project is
    now), saved and not launched: its form opens for the user to check and launch it."""
    from types import SimpleNamespace

    from app.backend.api.services.assistant_chains import ID_MARGIN

    fields = payload.fields or {}
    help_ = help_index.protocolHelp(str(fields.get("className") or ""))
    helper = AssistantPostgresqlMapper(mapper.db)
    try:
        if help_ is None:
            raise ProposalError("That protocol is not installed")
        source = None
        if payload.protocolId:
            source = helper.protocol(payload.projectId, payload.protocolId)
            if source is None:
                raise ProposalError("There is no protocol %s in that project" % payload.protocolId)
        plan = _preparePlan(mapper, payload.projectId, help_, source, payload.changes or {}, fields.get("inputs"))
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    protocolId = None
    try:
        imported = service.importWorkflowProtocolsService(
            mapper, payload.projectId, currentUser,
            SimpleNamespace(mode="append", sourceProjectId=str(payload.projectId), workflow=[
                assistant_prepare.workflowProtocol(help_, plan["links"], plan["values"],
                                                   helper.topProtocolId(payload.projectId) + ID_MARGIN)])) or {}
        errors = [str(error) for error in imported.get("errors") or []]
        protocolId = next((str(item["newId"]) for item in imported.get("created") or []), None)
        if protocolId is None and not errors:
            errors = ["The protocol was not added"]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The protocol was not added"]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, protocolId or "",
                {"action": "prepare", "className": help_["className"], "from": payload.protocolId,
                 "inputs": ["%s <- %s.%s" % (link["param"], link["protocolId"], link["output"])
                            for link in plan["links"]],
                 "values": {change["name"]: change["to"] for change in plan["values"]},
                 "newProtocolId": protocolId, "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "newProtocolId": protocolId}


def _applyUnion(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Add the join the card showed (checked again as the project is now) and launch it."""
    from types import SimpleNamespace

    from app.backend.api.services.assistant_chains import ID_MARGIN

    fields = payload.fields or {}
    try:
        data = _unionPlan(mapper, payload.projectId, fields.get("inputs"), fields.get("removeDuplicates"),
                          payload.name)
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    helper = AssistantPostgresqlMapper(mapper.db)
    protocolId = None
    try:
        imported = service.importWorkflowProtocolsService(
            mapper, payload.projectId, currentUser,
            SimpleNamespace(mode="append", sourceProjectId=str(payload.projectId), workflow=[
                assistant_union.workflowProtocol(data, helper.topProtocolId(payload.projectId) + ID_MARGIN)])) or {}
        errors = [str(error) for error in imported.get("errors") or []]
        protocolId = next((str(item["newId"]) for item in imported.get("created") or []), None)
        if protocolId is None and not errors:
            errors = ["The protocol was not added"]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The protocol was not added"]
    started = False
    if protocolId is not None and not errors:
        params = helper.pointerParams(payload.projectId, protocolId, forForm=True)
        # Its inputs are a list, also when there is one
        if isinstance(params.get("inputSets"), str):
            params["inputSets"] = [params["inputSets"]]
        result = _executeWorkflow(service, mapper, currentUser, payload.projectId, protocolId,
                                  assistant_union.CLASS_NAME, params, "restart", "single")
        errors = ["Protocol #%s was added but not launched: %s" % (protocolId, "; ".join(
            str(error) for error in result.get("errors")))] if result.get("errors") else []
        started = not errors
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, protocolId or "",
                {"action": "union", "inputs": ["%s.%s" % (item["protocolId"], item["output"])
                                               for item in data["inputs"]],
                 "removeDuplicates": data["removeDuplicates"], "newProtocolId": protocolId, "started": started,
                 "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "newProtocolId": protocolId, "started": started}


def _importPlan(currentUser, fields: Dict[str, Any], mapper) -> Dict[str, Any]:
    return assistant_new_project.addPlan(fields.get("data"), fields.get("folder"), fields.get("pattern"), fields,
                                         fields.get("streaming") is True, fields.get("gainFile"),
                                         hasPermission(currentUser, "files.browseServer"), help_index.protocolsHelp(),
                                         _acquisitionReader(mapper))


def _applyImport(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Add the import the card showed to the project (checked again as things are now) and launch it when it can
    run as it is; if not, it stays saved for its form."""
    from app.backend.api.services.assistant_chains import ID_MARGIN
    from app.backend.api.schemas.protocols_schema import WorkflowImportRequest

    try:
        data = _importPlan(currentUser, payload.fields or {}, mapper)
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    helper = AssistantPostgresqlMapper(mapper.db)
    protocol = assistant_new_project.importProtocol(data)
    protocol["object.id"] = str(helper.topProtocolId(payload.projectId) + ID_MARGIN)
    protocolId = None
    try:
        imported = service.importWorkflowProtocolsService(
            mapper=mapper, projectId=payload.projectId, currentUser=currentUser,
            payload=WorkflowImportRequest(workflow=[protocol], mode="append", sourceProjectId=payload.projectId))
        errors = [str(error) for error in imported.get("errors") or []]
        protocolId = next((str(item["newId"]) for item in imported.get("created") or []), None)
        if protocolId is None and not errors:
            errors = ["The import was not added"]
    except HTTPException as error:
        errors = _errorTexts(error.detail) or ["The import was not added"]
    started = False
    if protocolId is not None and not errors and data["launchable"] and payload.launch is not False:
        result = _executeWorkflow(service, mapper, currentUser, payload.projectId, protocolId, data["importClass"],
                                  helper.pointerParams(payload.projectId, protocolId, forForm=True), "restart",
                                  "single")
        errors = ["Import #%s was added but not launched: %s" % (protocolId, "; ".join(
            str(error) for error in result.get("errors")))] if result.get("errors") else []
        started = not errors
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, protocolId or "",
                {"action": "addimport", "import": data["importClass"], "folder": data["folder"],
                 "pattern": (data["files"] or {}).get("pattern"), "files": (data["files"] or {}).get("count"),
                 "started": started, "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "newProtocolId": protocolId, "started": started}


def _cleanCard(mapper, project: Dict[str, Any], projectId: int, protocolIds: List[str],
               reason: str = "") -> Dict[str, Any]:
    """The card for freeing the temporary folders of those protocols (or of the ones that did not finish well)."""
    from app.backend.api.services import assistant_cleanup

    asked = [str(item).strip().lstrip("#") for item in protocolIds or [] if str(item).strip()]
    rows = HelpChatPostgresqlMapper(mapper.db).projectProtocols(projectId)
    if asked:
        byId = {str(row["protocolId"]): row for row in rows}
        missing = [pid for pid in asked if pid not in byId]
        if missing:
            raise ProposalError("There is no protocol %s in that project" % ", ".join(missing))
        rows = [byId[pid] for pid in dict.fromkeys(asked)]
    if len(rows) > assistant_cleanup.MAX_PROTOCOLS and not asked:
        rows = [row for row in rows if row.get("status") in assistant_cleanup.UNFINISHED]
    path = project.get("name") or ""
    candidates = []
    for row in rows[:assistant_cleanup.MAX_PROTOCOLS]:
        folder = assistant_cleanup.tmpFolder(path, row.get("protocolId"), row.get("className"))
        candidates.append(dict(row, bytes=assistant_cleanup.folderBytes(folder) if folder else 0,
                               onScratch=bool(folder and folder.is_symlink())))
    name = str(path).rstrip("/").rsplit("/", 1)[-1]
    return assistant_cleanup.cleanCard(projectId, name, candidates, bool(asked), reason)


def _applyClean(payload: ActionPayload, mapper, currentUser, project: Dict[str, Any]) -> Dict[str, Any]:
    """Free the temporary folders the card listed, checked again as the project is now."""
    from app.backend.api.services import assistant_cleanup

    try:
        card = _cleanCard(mapper, project, payload.projectId, payload.protocolIds or [payload.protocolId])
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    classes = {str(row["protocolId"]): row.get("className")
               for row in HelpChatPostgresqlMapper(mapper.db).projectProtocols(payload.projectId)}
    removed = assistant_cleanup.clean(project.get("name") or "", [
        {"protocolId": item["protocolId"], "className": classes.get(str(item["protocolId"]))}
        for item in card["protocols"]])
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, card["label"],
                {"action": "cleantmp", "protocols": removed, "bytes": card["bytes"]})
    return {"ok": True, "protocols": removed, "bytes": card["bytes"]}


def _alertCard(mapper, currentUser, projectId: int, protocolIds: List[str], reason: str = "",
               stop: bool = False) -> Dict[str, Any]:
    """The card for being told (or no longer) when those protocols end, checked as the project is now."""
    from app.backend.api.services.assistant_alerts import alertCard

    helper = AssistantPostgresqlMapper(mapper.db)
    asked = list(dict.fromkeys(str(item).strip().lstrip("#") for item in protocolIds if str(item).strip()))
    return alertCard(projectId, [helper.protocol(projectId, pid) for pid in asked], asked,
                     helper.activeAlerts(currentUser["id"], projectId), reason, stop)


def _applyAlert(payload: ActionPayload, mapper, currentUser) -> Dict[str, Any]:
    """Begin or end telling the user when the card's protocols end."""
    try:
        card = _alertCard(mapper, currentUser, payload.projectId, payload.protocolIds or [payload.protocolId],
                          stop=payload.action == "unalert")
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    protocolIds = [item["protocolId"] for item in card["protocols"]]
    helper = AssistantPostgresqlMapper(mapper.db)
    if payload.action == "unalert":
        helper.cancelAlerts(currentUser["id"], payload.projectId, protocolIds)
    else:
        helper.addAlerts(currentUser["id"], payload.projectId, protocolIds)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, ",".join(protocolIds),
                {"action": payload.action, "protocols": protocolIds})
    return {"ok": True, "protocols": protocolIds}


def _applySchedule(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """Schedule the protocol: it starts by itself when the protocols it waits for (and its inputs) finish."""
    protocol = AssistantPostgresqlMapper(mapper.db).protocol(payload.projectId, payload.protocolId)
    try:
        if protocol is None:
            raise ProposalError("The protocol is not in the project any more")
        waitFor = _waitFor(mapper, payload.projectId, payload.protocolIds or [])
        depending = [item["protocolId"] for item in
                     _subworkflow(service, mapper, currentUser, payload.projectId, protocol)[1:]]
        card = assistant_actions.scheduleCard(payload.projectId, protocol, waitFor, depending)
    except (ProposalError, PermissionError) as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    ids = [item["protocolId"] for item in card["waitFor"]]
    params = dict(AssistantPostgresqlMapper(mapper.db).pointerParams(payload.projectId, payload.protocolId,
                                                                     forForm=True),
                  _prerequisites=assistant_actions.prerequisitesWith(
                      (protocol.get("params") or {}).get("_prerequisites"), ids))
    try:
        result = service.launchProtocol(mapper=mapper, projectId=payload.projectId, protocolId=payload.protocolId,
                                        protocolClassName=protocol["className"], params=params,
                                        executeMode="schedule", currentUserId=currentUser["id"],
                                        protocolIdIsScipionId=True) or {}
    except HTTPException as error:
        result = {"errors": _errorTexts(error.detail)}
    errors = [str(error) for error in result.get("errors") or []]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                str(payload.protocolId), {"action": "schedule", "waitFor": ids, "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "waitFor": ids}


def _removeTag(payload: ActionPayload, service, mapper, currentUser, tag: Optional[Dict[str, Any]], title: str,
               ids: List[str]) -> Dict[str, Any]:
    """Take the tag off the protocols that have it; the tag stays in the project."""
    if tag is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The project has no tag called %s" % title)
    current = _tagsOf(service, mapper, currentUser, payload.projectId, ids)
    untagged = []
    for protocolId in ids:
        if tag["id"] in current[protocolId]:
            service.setProtocolTags(mapper=mapper, projectId=payload.projectId, protocolId=int(protocolId),
                                    tagIds=[item for item in current[protocolId] if item != tag["id"]],
                                    currentUser=currentUser, protocolIdIsScipionId=True)
            untagged.append(protocolId)
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, ids[0],
                {"action": "untag", "tag": tag.get("title"), "protocols": untagged})
    return {"ok": True, "tag": tag.get("title"), "untagged": untagged}


def _subsetPlan(service, mapper, projectId: int, protocolId: str, outputName: str, table: str, conditions,
                makes: Optional[str], choice: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """choice: {limit, sortBy, descending}: keep only that many (the first by id, or by that column)."""
    from app.backend.api.services import subset_by_values

    common = {"projectId": projectId, "protocolId": int(protocolId), "outputName": outputName, "tableName": table,
              "mapper": mapper, "protocolIdIsScipionId": True}
    try:
        schema = service.getMetadataTableSchemaService(**common) or {}
    except Exception:
        logger.warning("Could not read the table %s of %s.%s", table, protocolId, outputName, exc_info=True)
        raise subset_by_values.SubsetError("Protocol %s has no table %s in %s" % (protocolId, table, outputName))
    return subset_by_values.plan(
        schema, lambda page, size: service.getMetadataTablePageService(
            page=page, pageSize=size, sortBy="id", asc=True, selectionOnly=False, **common), conditions, makes,
        **{key: value for key, value in (choice or {}).items() if key in ("limit", "sortBy", "descending")},
        also=(choice or {}).get("alsoMakes"))


def _applySubset(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """The subset the user confirmed, chosen again by its values now, made with the viewer's own action."""
    from app.backend.api.services.subset_by_values import SubsetError

    table = payload.table or "objects"
    try:
        if not payload.outputName or not payload.protocolId:
            raise SubsetError("Which output?")
        plan = _subsetPlan(service, mapper, payload.projectId, payload.protocolId, payload.outputName, table,
                           payload.conditions or [], payload.makes,
                           dict(payload.fields or {}, alsoMakes=payload.alsoMakes or []))
    except SubsetError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    if not service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=payload.projectId,
                                                           currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    name = (payload.name or "").strip() or "subset of %s" % payload.outputName
    made = [plan["action"]] + list(plan["also"])
    errors: List[str] = []
    for action in made:
        # One subset per thing made, each named after what it holds when there are several
        result = service.runMetadataTableActionService(
            projectId=payload.projectId, protocolId=int(payload.protocolId), outputName=payload.outputName,
            tableName=table, action=action, subsetName=name if len(made) == 1 else "%s (%s)" % (name, action),
            ids=plan["kept"], currentUser=currentUser, mapper=mapper, protocolIdIsScipionId=True)
        failed = [str(error) for error in (result.get("errors") or [])] if isinstance(result, dict) else []
        if isinstance(result, dict) and result.get("success") is False and not failed:
            failed = [str(result.get("message") or "The subset could not be made")]
        errors += ["%s: %s" % (action, error) if len(made) > 1 else error for error in failed]
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId, str(payload.protocolId),
                {"action": "subset", "output": payload.outputName, "table": table, "makes": made,
                 "conditions": plan["conditions"], "limit": plan["limit"], "sortBy": plan["sortBy"],
                 "kept": len(plan["kept"]), "total": plan["total"],
                 "errors": errors[:3]})
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="; ".join(errors))
    return {"ok": True, "kept": len(plan["kept"]), "total": plan["total"], "made": made, "classItems": plan["items"]}


def _applyChain(payload: ActionPayload, service, mapper, currentUser) -> Dict[str, Any]:
    """A template added (and launched up to its first stops) or a chain gone on with after a stop."""
    chains = TemplateChains(service, mapper, currentUser)
    try:
        if payload.action == "template":
            if not payload.templateId:
                raise ProposalError("Which template?")
            result = chains.apply(payload.projectId, payload.templateId, payload.protocolId or None,
                                  payload.fromOutput, payload.anchor, payload.links or {}, payload.stops or [],
                                  payload.fields or {}, payload.launch is not False)
        else:
            if payload.chainId is None:
                raise ProposalError("Which chain?")
            result = chains.launchNext(payload.projectId, payload.chainId, payload.protocolId or None)
    except ProposalError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error))
    recordAudit(mapper, currentUser, "assistant.actionApplied", "project", payload.projectId,
                str(payload.templateId or payload.chainId or ""),
                {"action": payload.action, "templateId": payload.templateId, "chainId": result.get("chainId") or
                 payload.chainId, "from": payload.protocolId, "launched": result.get("launched"),
                 "errors": (result.get("errors") or [])[:3]})
    return dict(result, ok=not result.get("errors"))


@router.post("/report")
def processingReport(payload: ReportPayload, currentUser: dict = Depends(getCurrentUser),
                     mapper: PostgresqlFlatMapper = Depends(getMapperDependency)):
    """The processing report of a project (or of what led to one protocol) as a PDF, or its workflow file."""
    from fastapi.responses import Response

    from app.backend.api.services import workflow_report, workflow_report_pdf
    from app.backend.api.services.project_service import ProjectService

    upTo: Any = payload.protocolId or None
    if payload.final:
        upTo = _finalProtocols(mapper, payload.projectId)
        if not upTo:
            raise HTTPException(status_code=400, detail="The project has no final result marked")
    try:
        report = workflow_report.reportData(ProjectService(), mapper, currentUser, payload.projectId, upTo,
                                            final=payload.final)
    except PermissionError:
        raise HTTPException(status_code=404, detail="Project not found")
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    stem = "%s%s" % (report["project"], "_final" if payload.final else
                     "_up_to_%s" % payload.protocolId if payload.protocolId else "")
    stem = "".join(char if char.isalnum() or char in "-_." else "_" for char in stem)
    if payload.format == "workflow":
        if not report["workflowFile"]:
            raise HTTPException(status_code=500, detail="The workflow could not be exported")
        if payload.directoryPath:
            return ProjectService().saveToBrowserFolder(mapper, payload.projectId, payload.directoryPath,
                                                        payload.filename or "%s_workflow.json" % stem,
                                                        report["workflowFile"].encode("utf-8"), ".json")
        return Response(report["workflowFile"], media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="%s_workflow.json"' % stem})
    methods = None
    settings = _assistantFor(mapper, currentUser) if payload.methods else None
    if settings is not None:
        try:
            written = workflow_report.writeMethods(_providerOf(settings.stored()), report)
            methods = written["text"] or None
            AssistantPostgresqlMapper(mapper.db).addUsage(int(currentUser["id"]), 1,
                                                          written["usage"]["inputTokens"],
                                                          written["usage"]["outputTokens"])
        except AssistantProviderError as error:
            logger.warning("The assistant could not write the methods of project %s: %s", payload.projectId, error)
    try:
        from scipionapi_cli.version import __version__ as version
    except Exception:
        version = ""
    try:
        pdf = workflow_report_pdf.render(report, methods, version)
    except workflow_report_pdf.ReportUnavailable as error:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=str(error))
    if payload.directoryPath:
        return ProjectService().saveToBrowserFolder(mapper, payload.projectId, payload.directoryPath,
                                                    payload.filename or "%s_report.pdf" % stem, pdf, ".pdf")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="%s_report.pdf"' % stem})


# Conversations ----------------------------------------------------------------------------------------------------

@router.get("/conversations")
def listConversations(currentUser: dict = Depends(getCurrentUser),
                      mapper: PostgresqlFlatMapper = Depends(getMapperDependency)) -> Dict[str, Any]:
    """The user's conversations, the newest first."""
    rows = AssistantPostgresqlMapper(mapper.db).conversations(int(currentUser["id"]), MAX_CONVERSATIONS)
    return {"conversations": [{
        "id": row["id"], "title": row.get("title") or "", "projectId": row.get("projectId"),
        "mode": row.get("mode") or "",
        "project": str(row.get("projectPath") or "").rstrip("/").split("/")[-1] or None,
        "messages": int(row.get("messages") or 0),
        "createdAt": row["createdAt"].isoformat() if hasattr(row.get("createdAt"), "isoformat") else row.get("createdAt"),
        "updatedAt": row["updatedAt"].isoformat() if hasattr(row.get("updatedAt"), "isoformat") else row.get("updatedAt"),
    } for row in rows]}


@router.get("/conversations/{conversationId}")
def getConversation(conversationId: int, currentUser: dict = Depends(getCurrentUser),
                    mapper: PostgresqlFlatMapper = Depends(getMapperDependency)) -> Dict[str, Any]:
    """One of the user's conversations with its messages (an answer as it was, cards and steps included)."""
    conversations = AssistantPostgresqlMapper(mapper.db)
    conversation = conversations.conversation(int(currentUser["id"]), conversationId)
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"id": conversation["id"], "title": conversation.get("title") or "",
            "projectId": conversation.get("projectId"), "mode": conversation.get("mode") or "",
            "messages": [{"role": row["role"], "text": row["text"], "answer": row.get("answer")}
                         for row in conversations.messages(conversationId)]}


@router.delete("/conversations/{conversationId}", status_code=status.HTTP_204_NO_CONTENT)
def deleteConversation(conversationId: int, currentUser: dict = Depends(getCurrentUser),
                       mapper: PostgresqlFlatMapper = Depends(getMapperDependency)):
    if not AssistantPostgresqlMapper(mapper.db).deleteConversation(int(currentUser["id"]), conversationId):
        raise HTTPException(status_code=404, detail="Conversation not found")


# Settings (administrators) ---------------------------------------------------------------------------------------

@router.get("/settings")
def getAssistantSettings(mapper: PostgresqlFlatMapper = Depends(getMapperDependency),
                         currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    settings = AssistantSettings(mapper.db)
    answer = settings.view()
    try:
        answer["usage"] = {"today": AssistantPostgresqlMapper(mapper.db).totals(0),
                           "last30Days": AssistantPostgresqlMapper(mapper.db).totals(29)}
    except Exception:
        # The settings still load without the usage (its table comes with a migration)
        logger.warning("Could not read the assistant's usage", exc_info=True)
        mapper.db.rollback()
    return answer


@router.put("/settings")
def saveAssistantSettings(payload: AssistantSettingsPayload, mapper: PostgresqlFlatMapper = Depends(getMapperDependency),
                          currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    settings = AssistantSettings(mapper.db).save(payload.dict(), userId=currentUser.get("id"))
    recordAudit(mapper, currentUser, "settings.assistantUpdated", "settings", None, "assistant",
                {"enabled": settings["enabled"], "provider": settings["provider"], "model": settings["model"],
                 "dailyLimit": settings["dailyLimit"], "key": "changed" if payload.key is not None else "kept"})
    return settings


def _providerForPayload(payload: AssistantSettingsPayload, mapper):
    """The provider as the form shows it now, before it is saved: the key typed, or the one kept."""
    stored = AssistantSettings(mapper.db).merged(payload.dict())
    if not baseUrlOf(stored):
        raise HTTPException(status_code=400, detail="A local model needs its address")
    if PROVIDERS[stored["provider"]]["needsKey"] and not stored.get("keyEncrypted"):
        raise HTTPException(status_code=400, detail="Write the provider's key first")
    return _providerOf(stored)


@router.post("/settings/models")
def listAssistantModels(payload: AssistantSettingsPayload, mapper: PostgresqlFlatMapper = Depends(getMapperDependency),
                        currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    """The models the provider offers with that key."""
    try:
        return {"models": _providerForPayload(payload, mapper).models()}
    except AssistantProviderError as error:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(error))


@router.post("/settings/test")
def testAssistant(payload: AssistantSettingsPayload, mapper: PostgresqlFlatMapper = Depends(getMapperDependency),
                  currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    """Ask the model one tiny question, to see that the provider, the key and the model work together."""
    provider = _providerForPayload(payload, mapper)
    if not provider.model:
        raise HTTPException(status_code=400, detail="Choose a model first")
    try:
        reply = provider.chat([{"role": "user", "content": "Answer only with the word: ready"}])
    except AssistantProviderError as error:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(error))
    return {"ok": True, "reply": str(reply["message"].get("content") or "")[:200]}
