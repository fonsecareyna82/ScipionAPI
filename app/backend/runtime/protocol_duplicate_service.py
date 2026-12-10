# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
import copy
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException, status

from pyworkflow.protocol.params import (
    MultiPointerParam,
    PointerParam,
    RelationParam,
)
from pyworkflow.object import Pointer, PointerList
from pyworkflow.protocol import MODE_RESTART
from pyworkflow.project.project import REGEX_NUMBER_ENDING_CP
from app.backend.runtime.protocol_graph_repository import ProtocolGraphRepository
from app.backend.runtime.protocol_identity import ProtocolIdentityResolver
from app.backend.runtime.pointer_resolver import RuntimePointerResolver

logger = logging.getLogger(__name__)


class RuntimeProtocolDuplicateState:
    """Mutable state collected while duplicating PostgreSQL runtime protocols."""

    def __init__(self):
        self.duplicated: List[Dict[str, Any]] = []
        self.syncReports: List[Dict[str, Any]] = []
        self.dependenciesCount: int = 0
        self.duplicatedItems: List[Dict[str, Any]] = []
        self.sourceToDuplicatedProtocolId: Dict[str, str] = {}
        self.sourceDbToDuplicatedDbId: Dict[int, int] = {}
        # Every copy saved so far (Scipion ids), to delete them all when the duplicate fails half way
        self.createdProtocolIds: List[str] = []


class RuntimeProtocolDuplicateService:
    """Runtime helpers for PostgreSQL protocol duplication."""

    runtimeParamKeysToDrop = (
        "status",
        "initTime",
        "endTime",
        "_error",
        "_resultFiles",
        "_outputs",
        "_useOutputList",
        "_jobId",
        "_pid",
        "_stepsDone",
        "_cpuTime",
        "_numberOfSteps",
        "lastUpdateTimeStamp",
        # A copy starts fresh: it must not reuse the original's runtime state
        # (e.g. its cryoSPARC jobs).
        "_scipionRuntimeAttributes",
    )

    def createDuplicateState(self) -> RuntimeProtocolDuplicateState:
        return RuntimeProtocolDuplicateState()

    def duplicatePostgresqlRuntimeProtocols(
            self,
            *,
            discardDuplicatedProtocolsCallback: Optional[Callable] = None,
            **kwargs,
    ):
        """Duplicate the protocols, all or none: when it fails half way, the copies already made are deleted
        (discardDuplicatedProtocolsCallback(protocolIds), the project's own delete) and the error is raised as
        it was."""
        duplicateState = self.createDuplicateState()
        try:
            return self._duplicatePostgresqlRuntimeProtocols(duplicateState=duplicateState, **kwargs)
        except Exception:
            created = list(dict.fromkeys(duplicateState.createdProtocolIds))
            if created and callable(discardDuplicatedProtocolsCallback):
                try:
                    report = discardDuplicatedProtocolsCallback(created) or {}
                    if report.get("errors"):
                        logger.warning("The half-made copies %s were not all deleted: %s", created,
                                       report.get("errors"))
                    else:
                        logger.info("Deleted the half-made copies %s of a duplicate that failed", created)
                except Exception:
                    logger.warning("Could not delete the half-made copies %s of a duplicate that failed", created,
                                   exc_info=True)
            raise

    def _duplicatePostgresqlRuntimeProtocols(
            self,
            *,
            duplicateState: RuntimeProtocolDuplicateState,
            mapper,
            projectId: int,
            protocols,
            getScipionProtocolForRuntimeCallback: Callable,
            getScipionProtocolByRuntimeIdCallback: Callable,
            getScipionObjectIdCallback: Callable,
            saveProtocolCallback: Callable,
            syncPostgresqlRuntimeProtocolCallback: Callable,
            storeProtocolCallback: Callable,
            buildProtocolMutationResultCallback: Callable,
            resolveRuntimeInputObjectCallback: Optional[Callable] = None,
    ):

        # ------------------------------------------------------------------
        # Phase 1: resolve all source protocols and create all duplicated
        # protocol rows, without copying refs yet.
        # ------------------------------------------------------------------
        protocolGraphRepository = ProtocolGraphRepository()
        protocolIdentityResolver = ProtocolIdentityResolver(mapper=mapper, projectId=projectId)
        existingRunNames = self._getProjectProtocolRunNames(mapper=mapper, projectId=projectId)

        for item in protocols or []:
            sourceProtocolId = getattr(item, "id", None)

            if sourceProtocolId is None:
                continue

            sourceProtocol = getScipionProtocolForRuntimeCallback(
                mapper=mapper,
                projectId=projectId,
                protocolId=sourceProtocolId,
            )

            sourceScipionProtocolId = getScipionObjectIdCallback(sourceProtocol)

            sourceProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
                sourceScipionProtocolId
            )

            if sourceProtocolDbId is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Source protocol %s was not found in PostgreSQL" % sourceProtocolId,
                )

            sourceRow = protocolGraphRepository.getProtocolRuntimeInfoByDbId(
                mapper=mapper,
                projectId=projectId,
                protocolDbId=sourceProtocolDbId,
            )

            if not sourceRow:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Source protocol row was not found: %s"
                           % sourceProtocolId,
                )
            # The source protocol and its PostgreSQL graph are strictly
            # read-only during duplication. Input refs and dependencies
            # are copied from their persisted PostgreSQL snapshot below.

            protocolClassName = sourceRow.get(
                "protocolClassName"
            )
            sourceParams = sourceRow.get("params") or {}

            params = self.buildDuplicatedProtocolParams(sourceProtocol=sourceProtocol,
                                                        sourceParams=sourceParams,
                                                        existingRunNames=existingRunNames)

            newProtocol, saveErrors = saveProtocolCallback(mapper=mapper,
                                                           projectId=projectId,
                                                           protocolId=None,
                                                           protocolClassName=protocolClassName,
                                                           params=params,
                                                           setToSave=False,
                                                           validateParams=False)

            savedId = getScipionObjectIdCallback(newProtocol) if newProtocol is not None else None
            if savedId is not None:
                duplicateState.createdProtocolIds.append(str(savedId))

            if saveErrors:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=saveErrors,
                )

            duplicatedRunName = self._extractRunNameFromParams(params)

            if duplicatedRunName:
                existingRunNames.append(duplicatedRunName)

            newProtocol.setSaved()
            newProtocol.runMode.set(MODE_RESTART)
            duplicatedProtocolId = getScipionObjectIdCallback(newProtocol)

            duplicatedProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
                duplicatedProtocolId
            )

            if duplicatedProtocolDbId is None:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Duplicated protocol %s was not found in PostgreSQL" % duplicatedProtocolId,
                )

            self.registerDuplicatedProtocol(
                state=duplicateState,
                sourceScipionProtocolId=sourceScipionProtocolId,
                sourceProtocolDbId=sourceProtocolDbId,
                duplicatedProtocol=newProtocol,
                duplicatedProtocolId=duplicatedProtocolId,
                duplicatedProtocolDbId=duplicatedProtocolDbId,
            )

            self.copyProtocolTags(
                mapper=mapper,
                projectId=projectId,
                sourceProtocolDbId=sourceProtocolDbId,
                duplicatedProtocolDbId=duplicatedProtocolDbId,
            )

        if not self.hasDuplicatedProtocols(duplicateState):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No valid protocols to duplicate",
            )

        # ------------------------------------------------------------------
        # Phase 2: copy refs/dependencies using the full old -> new map.
        # ------------------------------------------------------------------
        for item in duplicateState.duplicatedItems:
            syncContext = self.buildDuplicatedProtocolSyncContext(item)

            newProtocol = syncContext["duplicatedProtocol"]
            sourceScipionProtocolId = syncContext["sourceScipionProtocolId"]
            duplicatedProtocolId = syncContext["duplicatedProtocolId"]

            try:
                protocolSync = syncPostgresqlRuntimeProtocolCallback(
                    mapper=mapper,
                    projectId=projectId,
                    protocolId=duplicatedProtocolId,
                    protocolIdIsScipionId=True,
                    registerOutputs=False,
                    syncRelations=False,
                    protocol=newProtocol,
                )

                dependencySync = self.copyPostgresqlInputRefsForDuplicatedProtocol(
                    state=duplicateState,
                    mapper=mapper,
                    projectId=projectId,
                    sourceProtocolId=sourceScipionProtocolId,
                    duplicatedProtocolId=duplicatedProtocolId,
                )

                logger.info(
                    "Copied PostgreSQL input refs for duplicated protocol. projectId=%s report=%s",
                    projectId,
                    dependencySync,
                )

                pointerRestore = self.restorePostgresqlPointerInputsBeforeCopy(
                    mapper=mapper,
                    projectId=projectId,
                    protocol=newProtocol,
                    getScipionProtocolByRuntimeIdCallback=getScipionProtocolByRuntimeIdCallback,
                    resolveRuntimeInputObjectCallback=resolveRuntimeInputObjectCallback,
                    # The copies made now have not run: their outputs come when they do
                    notRunProtocolIds=set(duplicateState.sourceToDuplicatedProtocolId.values()),
                )

                if pointerRestore.get("errors"):
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail="Failed to restore duplicated protocol pointers: %s"
                               % pointerRestore.get("errors"),
                    )

                storeProtocolCallback(newProtocol)

                self.registerDuplicatedProtocolSyncReport(
                    state=duplicateState,
                    sourceScipionProtocolId=sourceScipionProtocolId,
                    duplicatedProtocolId=duplicatedProtocolId,
                    protocolSync=protocolSync,
                    dependencySync=dependencySync,
                    pointerRestore=pointerRestore,
                )

            except HTTPException:
                raise

            except Exception as e:
                logger.exception(
                    "Failed to sync duplicated PostgreSQL runtime protocol. "
                    "projectId=%s sourceProtocolId=%s duplicatedProtocolId=%s",
                    projectId,
                    sourceScipionProtocolId,
                    duplicatedProtocolId,
                )

                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=(
                            "Protocol was duplicated but PostgreSQL runtime sync failed: %s"
                            % e
                    ),
                )

        resultPayload = self.buildPostgresqlRuntimeDuplicateResultPayload(
            state=duplicateState,
        )

        return buildProtocolMutationResultCallback(
            "Protocol was duplicated successfully",
            **resultPayload,
        )

    @staticmethod
    def copyProtocolTags(*, mapper, projectId: int, sourceProtocolDbId: int, duplicatedProtocolDbId: int) -> None:
        """A duplicate keeps the tags of its source. Failing to copy them never fails the duplicate."""
        copyTags = getattr(mapper, "copyProtocolTagAssignments", None)
        if not callable(copyTags):
            return
        try:
            copyTags(
                projectId=projectId,
                sourceProtocolDbId=int(sourceProtocolDbId),
                targetProtocolDbId=int(duplicatedProtocolDbId),
            )
        except Exception:
            logger.warning(
                "The tags of protocol %s were not copied to its duplicate %s (project %s)",
                sourceProtocolDbId, duplicatedProtocolDbId, projectId, exc_info=True,
            )

    @staticmethod
    def _getScipionObjectId(obj) -> Optional[int]:
        for getterName in ("getObjId", "getId"):
            getter = getattr(obj, getterName, None)

            if not callable(getter):
                continue

            try:
                value = getter()
            except Exception:
                continue

            if value is None:
                continue

            try:
                return int(value)
            except Exception:
                continue

        return None

    def sanitizeProtocolPointerTargetsForPersistence(
            self,
            protocol,
    ) -> Dict[str, Any]:
        """
        Clear textual Pointer placeholders before rebuilding persisted inputs.
        PostgreSQL snapshots may temporarily expose pointer values as strings
        such as:
            8.outputTiltSeries
        These placeholders must be cleared before restoring the real Scipion
        object targets from protocol_input_refs.
        """
        cleared = []
        errors = []
        visited = set()

        def visit(obj, path=""):
            if obj is None:
                return

            objectIdentity = id(obj)

            if objectIdentity in visited:
                return

            visited.add(objectIdentity)

            try:
                attributes = list(
                    obj.getAttributesToStore()
                )
            except Exception:
                attributes = []

            for attributeName, attribute in attributes:
                if attribute is None:
                    continue

                attributePath = (
                    "%s.%s" % (path, attributeName)
                    if path
                    else str(attributeName)
                )

                try:
                    isPointer = bool(
                        attribute.isPointer()
                    )
                except Exception:
                    isPointer = False

                if isPointer:
                    try:
                        pointerValue = (
                            attribute.getObjValue()
                        )
                    except Exception as error:
                        errors.append({
                            "path": attributePath,
                            "error": str(error),
                        })
                        continue

                    if isinstance(pointerValue, str):
                        try:
                            attribute.set(None)

                            cleared.append({
                                "path": attributePath,
                                "value": pointerValue,
                            })

                        except Exception as error:
                            errors.append({
                                "path": attributePath,
                                "value": pointerValue,
                                "error": str(error),
                            })

                    continue

                visit(
                    attribute,
                    attributePath,
                )

        visit(protocol)

        return {
            "cleared": cleared,
            "errors": errors,
        }

    def validateProtocolPointerTargetsForPersistence(
            self,
            protocol,
            resolveOutputCallback: Optional[Callable] = None,
            notRunProtocolIds: Optional[set] = None,
    ) -> Dict[str, Any]:
        """
        Verify that every non-empty Pointer target is a Scipion object.
        This validation must run before the duplicated protocol is persisted.

        resolveOutputCallback(parentProtocol, outputName): the parent's output read from the database, for a
        parent protocol loaded without its outputs (a pointer to one item of its set is checked on it).

        notRunProtocolIds: protocols that have not run (the other copies of a subworkflow being duplicated).
        A pointer to an item of their output waits for it, as in Scipion: their outputs come when they run.
        """
        notRun = {str(protocolId) for protocolId in (notRunProtocolIds or ())}
        errors = []
        visited = set()

        def visit(obj, path=""):
            if obj is None:
                return

            objectIdentity = id(obj)

            if objectIdentity in visited:
                return

            visited.add(objectIdentity)

            try:
                attributes = list(
                    obj.getAttributesToStore()
                )
            except Exception:
                attributes = []

            for attributeName, attribute in attributes:
                if attribute is None:
                    continue

                attributePath = (
                    "%s.%s" % (path, attributeName)
                    if path
                    else str(attributeName)
                )

                try:
                    isPointer = bool(
                        attribute.isPointer()
                    )
                except Exception:
                    isPointer = False

                if isPointer:
                    try:
                        hasValue = bool(
                            attribute.hasValue()
                        )
                    except Exception:
                        hasValue = False

                    if not hasValue:
                        continue

                    try:
                        pointerValue = (
                            attribute.getObjValue()
                        )
                    except Exception as error:
                        errors.append({
                            "path": attributePath,
                            "error": str(error),
                        })
                        continue

                    if pointerValue is None:
                        continue

                    hasObjId = getattr(
                        pointerValue,
                        "hasObjId",
                        None,
                    )

                    if not callable(hasObjId):
                        errors.append({
                            "path": attributePath,
                            "value": str(pointerValue),
                            "valueClass": (
                                pointerValue
                                .__class__
                                .__name__
                            ),
                            "error": (
                                "Pointer target is not a "
                                "Scipion object"
                            ),
                        })

                    # GREEN67: validate Scipion Set-member identity before protocol duplication.
                    # The source object may be perfectly valid while a numeric
                    # Pointer extension refers to a missing/different member.
                    # Do not change legacy direct-output/protocol pointers.
                    # A copy that has not run has no outputs yet: nothing to check on it.
                    pointsToNotRun = bool(notRun) and str(self._getScipionObjectId(pointerValue)) in notRun
                    if callable(hasObjId) and not pointsToNotRun:
                        extended = ""
                        try:
                            getExtended = getattr(
                                attribute,
                                "getExtended",
                                None,
                            )
                            extended = (
                                str(getExtended() or "").strip()
                                if callable(getExtended)
                                else ""
                            )
                            extensionParts = [
                                part for part in extended.split(".") if part
                            ]

                            if any(part.isdigit() for part in extensionParts):
                                # Native Pointer.get() must resolve the entire
                                # path, including attributes after a Set item.
                                pointedObject = attribute.get()
                                currentObject = pointerValue
                                walkParts = extensionParts
                                if (
                                        pointedObject is None
                                        and callable(resolveOutputCallback)
                                        and not extensionParts[0].isdigit()
                                ):
                                    # The parent was loaded without its outputs: read the output itself
                                    currentObject = resolveOutputCallback(
                                        pointerValue,
                                        extensionParts[0],
                                    )
                                    walkParts = extensionParts[1:]
                                    if currentObject is None:
                                        raise ValueError(
                                            "Pointer output %s was not found"
                                            % extensionParts[0]
                                        )
                                elif pointedObject is None:
                                    raise ValueError(
                                        "Pointer extension %s resolved to None"
                                        % extended
                                    )

                                for part in walkParts:
                                    if (
                                            part.isdigit()
                                            and callable(getattr(currentObject, "__getitem__", None))
                                    ):
                                        expectedItemId = int(part)
                                        member = currentObject[expectedItemId]
                                        if member is None:
                                            raise ValueError(
                                                "Scipion Set member %s is absent"
                                                % expectedItemId
                                            )

                                        getMemberId = getattr(member, "getObjId", None)
                                        actualItemId = (
                                            getMemberId()
                                            if callable(getMemberId)
                                            else None
                                        )
                                        if (
                                                actualItemId is None
                                                or int(actualItemId) != expectedItemId
                                        ):
                                            raise ValueError(
                                                "Scipion Set member %s resolved to item %s"
                                                % (expectedItemId, actualItemId)
                                            )
                                        currentObject = member
                                    else:
                                        currentObject = getattr(
                                            currentObject,
                                            part,
                                            None,
                                        )
                                        if currentObject is None:
                                            raise ValueError(
                                                "Pointer extension %s has no attribute %s"
                                                % (extended, part)
                                            )

                        except Exception as error:
                            errors.append({
                                "path": attributePath,
                                "extension": extended,
                                "error": (
                                    "Unresolved Scipion Set-member pointer %s: %s"
                                    % (
                                        extended,
                                        error,
                                    )
                                ),
                            })

                    continue

                visit(
                    attribute,
                    attributePath,
                )

        visit(protocol)

        return {
            "valid": not errors,
            "errors": errors,
        }

    def buildDuplicatedProtocolParams(self, sourceProtocol, sourceParams: Dict[str, Any],
                                      existingRunNames: Optional[List[str]] = None) -> Dict[str, Any]:
        """Build params for a duplicated protocol."""
        params = copy.deepcopy(sourceParams or {})

        for key in list(params.keys()):
            try:
                param = sourceProtocol.getParam(key)
            except Exception:
                param = None

            if isinstance(param, (PointerParam, MultiPointerParam, RelationParam)):
                params.pop(key, None)
                continue

            if str(key).startswith("object."):
                params.pop(key, None)
                continue

            if str(key).startswith("_outputs"):
                params.pop(key, None)
                continue

            if key in self.runtimeParamKeysToDrop:
                params.pop(key, None)

        if "_queueParams" in params:
            queueName, queueParams = sourceProtocol.getQueueParams()
            params["_queueName"] = str(queueName or "")
            params["_queueParams"] = copy.deepcopy(queueParams) if isinstance(queueParams, dict) else {}

        self._setScipionCopyRunName(params=params, sourceProtocol=sourceProtocol,
                                    existingRunNames=existingRunNames or [])

        return params

    @staticmethod
    def _extractRunNameFromParams(params: Dict[str, Any]) -> str:
        if not isinstance(params, dict):
            return ""

        runName = params.get("runName")

        if isinstance(runName, dict):
            for key in ("value", "editableValue", "default", "objValue", "_value"):
                value = runName.get(key)

                if value not in (None, ""):
                    return str(value).strip()

            return ""

        return str(runName or "").strip()

    def _getProjectProtocolRunNames(self, mapper, projectId: int) -> List[str]:
        rows = mapper.getProtocols(projectId) or []
        runNames = []

        for row in rows:
            params = row.get("params") or {}

            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except Exception:
                    params = {}

            runName = self._extractRunNameFromParams(params)

            if runName:
                runNames.append(runName)

        return runNames

    @staticmethod
    def _buildScipionCopyRunName(sourceRunName: str, existingRunNames: List[str]) -> str:
        oldProtName = str(sourceRunName or "").strip()

        if not oldProtName:
            return ""

        maxSuffix = 0
        oldMatch = REGEX_NUMBER_ENDING_CP.match(oldProtName)

        if oldMatch:
            newProtPrefix = oldMatch.groupdict()["prefix"]
            oldSuffix = oldMatch.groupdict()["number"]

            try:
                oldNumber = 1 if oldSuffix == "" else int(oldSuffix)
            except (TypeError, ValueError):
                newProtPrefix = oldProtName + " (copy"
                oldNumber = 0
        else:
            newProtPrefix = oldProtName + " (copy"
            oldNumber = 0

        newNumber = oldNumber + 1

        for otherProtLabel in existingRunNames or []:
            otherMatch = REGEX_NUMBER_ENDING_CP.match(str(otherProtLabel or "").strip())

            if not otherMatch or otherMatch.groupdict()["prefix"] != newProtPrefix:
                continue

            stringSuffix = otherMatch.groupdict()["number"]

            if stringSuffix == "":
                stringSuffix = 1

            try:
                suffixNumber = int(stringSuffix)
            except (TypeError, ValueError):
                continue

            maxSuffix = max(maxSuffix, suffixNumber)

            if newNumber <= maxSuffix:
                newNumber = maxSuffix + 1

        if newNumber == 1:
            return newProtPrefix + ")"

        return "%s %d)" % (newProtPrefix, newNumber)

    def _setScipionCopyRunName(self, params: Dict[str, Any], sourceProtocol, existingRunNames: List[str]) -> None:
        sourceRunName = sourceProtocol.getRunName()
        newRunName = self._buildScipionCopyRunName(sourceRunName=sourceRunName, existingRunNames=existingRunNames)

        if not newRunName:
            return

        runName = params.get("runName")

        if isinstance(runName, dict):
            runName["value"] = newRunName
            runName["editableValue"] = newRunName
        else:
            params["runName"] = newRunName

    def buildPostgresqlRuntimeDuplicateResultPayload(
            self,
            state: RuntimeProtocolDuplicateState,
    ) -> Dict[str, Any]:
        return {
            "protocolsCount": len(state.duplicated or []),
            "dependenciesCount": int(state.dependenciesCount or 0),
            "duplicated": state.duplicated or [],
            "errors": [],
            "postgresqlRuntimeDuplicate": True,
            "syncReports": state.syncReports or [],
            "duplicateRemap": {
                "protocolIds": state.sourceToDuplicatedProtocolId or {},
                "protocolDbIds": {
                    str(k): str(v)
                    for k, v in (state.sourceDbToDuplicatedDbId or {}).items()
                },
            },
        }

    def registerDuplicatedProtocol(
            self,
            state: RuntimeProtocolDuplicateState,
            sourceScipionProtocolId,
            sourceProtocolDbId,
            duplicatedProtocol,
            duplicatedProtocolId,
            duplicatedProtocolDbId,
    ) -> None:
        state.sourceToDuplicatedProtocolId[str(sourceScipionProtocolId)] = str(duplicatedProtocolId)
        state.sourceDbToDuplicatedDbId[int(sourceProtocolDbId)] = int(duplicatedProtocolDbId)

        state.duplicatedItems.append({
            "sourceScipionProtocolId": sourceScipionProtocolId,
            "duplicatedProtocol": duplicatedProtocol,
            "duplicatedProtocolId": duplicatedProtocolId,
        })

        state.duplicated.append({
            "sourceId": str(sourceScipionProtocolId),
            "newId": str(duplicatedProtocolId),
        })

    def hasDuplicatedProtocols(
            self,
            state: RuntimeProtocolDuplicateState,
    ) -> bool:
        return bool(state.duplicatedItems)

    def buildDuplicatedProtocolSyncContext(
            self,
            duplicatedItem: Dict[str, Any],
    ) -> Dict[str, Any]:
        return {
            "duplicatedProtocol": duplicatedItem["duplicatedProtocol"],
            "sourceScipionProtocolId": duplicatedItem["sourceScipionProtocolId"],
            "duplicatedProtocolId": duplicatedItem["duplicatedProtocolId"],
        }

    def registerDuplicatedProtocolSyncReport(
            self,
            state: RuntimeProtocolDuplicateState,
            sourceScipionProtocolId,
            duplicatedProtocolId,
            protocolSync: Dict[str, Any],
            dependencySync: Dict[str, Any],
            pointerRestore: Dict[str, Any],
    ) -> None:
        state.syncReports.append({
            "sourceProtocolId": str(sourceScipionProtocolId),
            "duplicatedProtocolId": str(duplicatedProtocolId),
            "protocolSync": protocolSync,
            "dependencySync": dependencySync,
            "pointerRestore": pointerRestore,
        })

        state.dependenciesCount = int(state.dependenciesCount or 0) + int(
            (dependencySync or {}).get("dependenciesSaved", 0) or 0
        )

    def copyPostgresqlInputRefsForDuplicatedProtocol(
            self,
            state: RuntimeProtocolDuplicateState,
            mapper,
            projectId: int,
            sourceProtocolId,
            duplicatedProtocolId,
    ) -> Dict[str, Any]:
        protocolIdentityResolver = ProtocolIdentityResolver(
            mapper=mapper,
            projectId=projectId,
        )

        sourceProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
            sourceProtocolId
        )

        duplicatedProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
            duplicatedProtocolId
        )

        if sourceProtocolDbId is None:
            raise ValueError(
                "Source protocol %s was not found in PostgreSQL"
                % sourceProtocolId
            )

        if duplicatedProtocolDbId is None:
            raise ValueError(
                "Duplicated protocol %s was not found in PostgreSQL"
                % duplicatedProtocolId
            )

        sourceToDuplicatedProtocolId = {
            str(k): str(v)
            for k, v in (state.sourceToDuplicatedProtocolId or {}).items()
            if k is not None and v is not None
        }

        sourceDbToDuplicatedDbId = {
            int(k): int(v)
            for k, v in (state.sourceDbToDuplicatedDbId or {}).items()
            if k is not None and v is not None
        }

        protocolGraphRepository = ProtocolGraphRepository()
        rows = protocolGraphRepository.loadInputRefsForProtocolCopy(
            mapper=mapper,
            projectId=projectId,
            protocolDbId=sourceProtocolDbId,
        )

        refs = []
        parentProtocolDbIds = []
        parentProtocolIds = []

        for row in rows or []:
            originalParentProtocolDbId = row.get("parentProtocolDbId")
            originalParentProtocolId = row.get("parentProtocolId")

            parentProtocolDbId = originalParentProtocolDbId
            parentProtocolId = originalParentProtocolId
            remappedToDuplicatedParent = False

            if originalParentProtocolDbId not in (None, ""):
                try:
                    originalParentProtocolDbIdInt = int(originalParentProtocolDbId)

                    if originalParentProtocolDbIdInt in sourceDbToDuplicatedDbId:
                        parentProtocolDbId = sourceDbToDuplicatedDbId[originalParentProtocolDbIdInt]
                        remappedToDuplicatedParent = True
                    else:
                        parentProtocolDbId = originalParentProtocolDbIdInt

                except Exception:
                    parentProtocolDbId = originalParentProtocolDbId

            if originalParentProtocolId not in (None, ""):
                originalParentProtocolIdText = str(originalParentProtocolId).strip()

                if originalParentProtocolIdText in sourceToDuplicatedProtocolId:
                    parentProtocolId = sourceToDuplicatedProtocolId[originalParentProtocolIdText]
                    remappedToDuplicatedParent = True
                else:
                    parentProtocolId = originalParentProtocolIdText

            if parentProtocolDbId in (None, "") and parentProtocolId not in (None, ""):
                parentProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
                    parentProtocolId
                )

            if parentProtocolDbId not in (None, ""):
                try:
                    parentProtocolDbId = int(parentProtocolDbId)

                    if parentProtocolDbId not in parentProtocolDbIds:
                        parentProtocolDbIds.append(parentProtocolDbId)
                except Exception:
                    pass

            if parentProtocolId not in (None, ""):
                try:
                    cleanParentProtocolId = int(parentProtocolId)

                    if cleanParentProtocolId not in parentProtocolIds:
                        parentProtocolIds.append(cleanParentProtocolId)
                except Exception:
                    pass

            refs.append({
                "projectId": int(projectId),
                "protocolDbId": int(duplicatedProtocolDbId),
                "protocolId": str(duplicatedProtocolId),
                "inputName": row.get("inputName"),
                "itemIndex": row.get("itemIndex"),
                "parentProtocolDbId": parentProtocolDbId,
                "parentProtocolId": str(parentProtocolId) if parentProtocolId not in (None, "") else None,
                "parentOutputName": row.get("parentOutputName"),
                "objectClassName": row.get("objectClassName"),
                "objectId": None if remappedToDuplicatedParent else row.get("objectId"),
            })

        dependenciesSaved = protocolGraphRepository.replaceDependenciesForProtocol(
            mapper=mapper,
            projectId=projectId,
            childProtocolDbId=int(duplicatedProtocolDbId),
            parentProtocolDbIds=parentProtocolDbIds,
        )

        inputRefsSaved = protocolGraphRepository.replaceInputRefsForProtocol(
            mapper=mapper,
            projectId=projectId,
            protocolDbId=int(duplicatedProtocolDbId),
            refs=refs,
        )

        protocolGraphRepository.updateProtocolParentIds(
            mapper=mapper,
            projectId=projectId,
            protocolDbId=int(duplicatedProtocolDbId),
            parentProtocolIds=parentProtocolIds,
        )

        return {
            "sourceProtocolId": str(sourceProtocolId),
            "sourceProtocolDbId": int(sourceProtocolDbId),
            "duplicatedProtocolId": str(duplicatedProtocolId),
            "duplicatedProtocolDbId": int(duplicatedProtocolDbId),
            "inputRefsSaved": inputRefsSaved,
            "dependenciesSaved": dependenciesSaved,
            "parentProtocolIds": parentProtocolIds,
            "parentProtocolDbIds": parentProtocolDbIds,
        }

    def restorePostgresqlPointerInputsBeforeCopy(
            self,
            mapper,
            projectId: int,
            protocol,
            getScipionProtocolByRuntimeIdCallback: Callable,
            parentProtocolsById: Optional[Dict[str, Any]] = None,
            resolveRuntimeInputObjectCallback: Optional[Callable] = None,
            notRunProtocolIds: Optional[set] = None,
    ) -> Dict[str, Any]:
        """
        Restore PointerParam/MultiPointerParam attributes from
        protocol_input_refs before storing a protocol through Scipion's
        runtime mapper.

        resolveRuntimeInputObjectCallback(runtimeObjectId): a parent's output read from the database, to check a
        pointer to one item of a set when the parent protocol was loaded without its outputs.
        """
        protocolId = self._getScipionObjectId(
            protocol
        )

        if protocolId is None:
            return {
                "protocolId": None,
                "restored": 0,
                "skipped": True,
                "reason": "protocol_without_id",
            }

        protocolIdentityResolver = (
            ProtocolIdentityResolver(
                mapper=mapper,
                projectId=projectId,
            )
        )

        protocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
            protocolId
        )

        if protocolDbId is None:
            return {
                "protocolId": str(protocolId),
                "protocolDbId": None,
                "restored": 0,
                "skipped": True,
                "reason": (
                    "protocol_not_found_in_postgresql"
                ),
            }

        protocolGraphRepository = (
            ProtocolGraphRepository()
        )

        selfInputRefs = (
            protocolGraphRepository
            .loadSelfInputRefs(
                mapper=mapper,
                projectId=projectId,
                protocolDbId=protocolDbId,
            )
        )

        if selfInputRefs:
            raise ValueError(
                "Protocol %s has PostgreSQL runtime "
                "self input refs: %s"
                % (
                    protocolId,
                    selfInputRefs,
                )
            )

        inputNames = []

        try:
            for inputName, _attribute in (
                    protocol.iterInputAttributes()
            ):
                if (
                        inputName
                        and inputName not in inputNames
                ):
                    inputNames.append(
                        inputName
                    )

        except Exception:
            pass

        sanitization = (
            self
            .sanitizeProtocolPointerTargetsForPersistence(
                protocol
            )
        )

        pointerResolver = (
            RuntimePointerResolver()
        )

        refsByInputName = (
            pointerResolver
            .loadInputRefsByInputName(
                mapper=mapper,
                projectId=projectId,
                protocolDbId=protocolDbId,
            )
        )

        for inputName in refsByInputName:
            if inputName not in inputNames:
                inputNames.append(
                    inputName
                )

        restored = []
        clearedInputs = []
        errors = list(
            sanitization.get("errors")
            or []
        )

        def resolveParentProtocol(
                parentProtocolId,
        ):
            parentScipionProtocolId = protocolIdentityResolver.toOptionalInt(parentProtocolId)

            if parentScipionProtocolId is None:
                raise ValueError(
                    "Invalid Scipion parent protocol id: %s"
                    % parentProtocolId
                )

            parentProtocolDbId = protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(
                parentScipionProtocolId
            )

            if parentProtocolDbId is None:
                raise ValueError(
                    "Parent protocol %s was not found in PostgreSQL"
                    % parentScipionProtocolId
                )

            parentProtocol = None

            if parentProtocolsById:
                parentProtocol = (
                        parentProtocolsById.get(str(parentScipionProtocolId))
                        or parentProtocolsById.get(parentScipionProtocolId)
                )

            if parentProtocol is None:
                parentProtocol = getScipionProtocolByRuntimeIdCallback(parentScipionProtocolId)

            if parentProtocol is None:
                raise ValueError(
                    "Parent protocol %s was not found in Scipion runtime"
                    % parentScipionProtocolId
                )

            return parentScipionProtocolId, parentProtocol

        for inputName in inputNames:
            try:
                param = protocol.getParam(
                    inputName
                )
            except Exception:
                param = None

            if not isinstance(
                    param,
                    (
                        PointerParam,
                        MultiPointerParam,
                        RelationParam,
                    ),
            ):
                continue

            inputRefs = (
                refsByInputName.get(
                    inputName
                )
                or []
            )

            if not inputRefs:
                try:
                    if isinstance(
                            param,
                            MultiPointerParam,
                    ):
                        setattr(
                            protocol,
                            inputName,
                            PointerList(),
                        )
                    else:
                        setattr(
                            protocol,
                            inputName,
                            Pointer(),
                        )

                    clearedInputs.append(
                        inputName
                    )

                except Exception as error:
                    errors.append({
                        "inputName": inputName,
                        "error": str(error),
                    })

                continue

            try:
                restoreReport = (
                    pointerResolver
                    .restorePointerAttributeFromInputRefs(
                        protocol=protocol,
                        inputName=inputName,
                        inputRefs=inputRefs,
                        isMultiPointer=isinstance(
                            param,
                            MultiPointerParam,
                        ),
                        resolveParentProtocolCallback=(
                            resolveParentProtocol
                        ),
                    )
                )

                restored.extend(
                    restoreReport.get(
                        "restored"
                    )
                    or []
                )

            except Exception as error:
                logger.exception(
                    "Failed to restore PostgreSQL pointer "
                    "input before protocol persistence. "
                    "projectId=%s protocolId=%s "
                    "inputName=%s",
                    projectId,
                    protocolId,
                    inputName,
                )

                errors.append({
                    "inputName": inputName,
                    "error": str(error),
                })

        def resolveParentOutput(parentProtocol, outputName):
            if not callable(resolveRuntimeInputObjectCallback):
                return None
            parentScipionProtocolId = self._getScipionObjectId(parentProtocol)
            parentDbId = (
                protocolIdentityResolver.resolvePostgresqlProtocolDbIdFromScipionProtocolId(parentScipionProtocolId)
                if parentScipionProtocolId is not None else None
            )
            if parentDbId is None:
                return None
            outputInfo = protocolGraphRepository.getPostgresqlRuntimeOutputInfo(
                mapper=mapper,
                projectId=projectId,
                parentProtocolDbId=parentDbId,
                outputName=outputName,
            ) or {}
            runtimeObjectId = outputInfo.get("runtimeObjectId")
            if not outputInfo.get("exists") or runtimeObjectId in (None, ""):
                return None
            return resolveRuntimeInputObjectCallback(int(runtimeObjectId))

        validation = (
            self
            .validateProtocolPointerTargetsForPersistence(
                protocol,
                resolveParentOutput,
                notRunProtocolIds=notRunProtocolIds,
            )
        )

        for validationError in (
                validation.get("errors")
                or []
        ):
            errors.append({
                "inputName": validationError.get(
                    "path"
                ),
                "error": (
                    "Unresolved pointer target: %s"
                    % validationError
                ),
            })

        report = {
            "protocolId": str(protocolId),
            "protocolDbId": int(protocolDbId),
            "restored": len(restored),
            "items": restored,
            "clearedInputs": clearedInputs,
            "sanitizedPointers": (
                sanitization.get("cleared")
                or []
            ),
            "validation": validation,
            "errors": errors,
            "skipped": False,
        }

        logger.info(
            "Restored PostgreSQL pointer inputs before "
            "protocol persistence. "
            "projectId=%s protocolId=%s report=%s",
            projectId,
            protocolId,
            report,
        )

        return report
