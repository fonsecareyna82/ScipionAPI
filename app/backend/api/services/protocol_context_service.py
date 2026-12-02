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
# * All comments concerning this program package may be sent to the
# * e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
from typing import Any, Callable, Dict

from pyworkflow.protocol import (STATUS_ABORTED,
                                 STATUS_FAILED,
                                 STATUS_FINISHED,
                                 STATUS_LAUNCHED,
                                 STATUS_RUNNING,
                                 STATUS_SCHEDULED)

from app.backend.api.services.protocol_form_serializer import (
    ProtocolFormSerializer,
)
from app.backend.api.services.protocol_wizard_service import (
    findProtocolWizardsWeb,
)
from app.backend.runtime.protocol_status_sync_service import (
    RuntimeProtocolStatusSyncService,
)
from app.backend.runtime.protocol_output_persistence_service import (
    RuntimeProtocolOutputPersistenceService,
)
from app.backend.runtime.protocol_graph_repository import ProtocolGraphRepository


class ProtocolContextService:
    """Build the web context for a Scipion protocol."""

    def _hasUnavailablePostgresqlInputs(
            self,
            *,
            mapper,
            projectId: int,
            protocol,
            getScipionObjectIdCallback: Callable,
            resolvePostgresqlProtocolDbIdCallback: Callable,
    ) -> bool:
        if mapper is None:
            return False

        protocolId = getScipionObjectIdCallback(protocol)

        if protocolId in (None, ""):
            return False

        protocolDbId = resolvePostgresqlProtocolDbIdCallback(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
        )

        if protocolDbId is None:
            return False

        protocolGraphRepository = ProtocolGraphRepository()

        inputRefs = protocolGraphRepository.loadInputRefsForProtocol(
            mapper=mapper,
            projectId=projectId,
            protocolDbId=int(protocolDbId),
        )

        for inputRef in inputRefs or []:
            parentOutputName = str(inputRef.get("parentOutputName") or "").strip()

            if not parentOutputName:
                continue

            parentProtocolDbId = inputRef.get("parentProtocolDbId")

            if parentProtocolDbId in (None, ""):
                return True

            rootOutputName = parentOutputName.split(".", 1)[0]

            outputInfo = protocolGraphRepository.getPostgresqlRuntimeOutputInfo(
                mapper=mapper,
                projectId=projectId,
                parentProtocolDbId=int(parentProtocolDbId),
                outputName=rootOutputName,
                # Only whether it is there: counting its rows took seconds on big Sets
                countItems=False,
            )

            if not outputInfo.get("exists") or outputInfo.get("runtimeObjectId") in (None, ""):
                return True

        return False

    def buildContext(
            self,
            *,
            project,
            projectId: int,
            protocol,
            mapper=None,
            getResourceLogoCallback: Callable,
            getProtocolColorCallback: Callable,
            buildProtocolThumbnailUrlCallback: Callable,
            buildProtocolThumbnailRebuildUrlCallback: Callable,
            findViewersWebCallback: Callable,
            getScipionObjectIdCallback: Callable,
            resolvePostgresqlProtocolDbIdCallback: Callable,
            splitPointerValueCallback: Callable,
            protocolStatusOverride=None,
    ) -> Dict[str, Any]:
        """
        Build the complete web context for the selected protocol.

        This operation only reads and serializes protocol information.
        It does not persist protocols, modify parent protocols or mutate
        protocol outputs.
        """
        # Which step makes a slow form slow (logged only when slow, see slow_requests)
        from app.backend.api.slow_requests import PhaseTimer

        steps = PhaseTimer("Form context of %s" % type(protocol).__name__)
        headerParams = [
            "runName",
            "_objComment",
            "_useQueue",
            "_prerequisites",
            "gpuList",
            "numberOfThreads",
            "numberOfMpi",
        ]

        package = protocol.getClassPackage()
        hasExpert = protocol.hasExpert()

        if hasExpert:
            headerParams.append("expertLevel")

        logoPath = ""
        packageLogoPath = getattr(
            package,
            "_logo",
            "",
        )

        if packageLogoPath != "":
            logoPath = getResourceLogoCallback(
                packageLogoPath
            )

        protocolName = str(protocol)

        if protocol.runName.get() is None:
            runName = protocol.getRunName()
        else:
            runName = protocol.runName.get()

        protocolStatus = (
            protocolStatusOverride
            if protocolStatusOverride not in (
                None,
                "",
            )
            else protocol.getStatus()
        )
        protocolClassName = protocol.getClassName()
        hosts = project.getHostNames()

        context = {}

        info = {
            "protocolId": protocol.getObjId(),
            "label": protocolName,
            "runName": runName,
            "status": protocolStatus,
            "expertLevel": hasExpert,
            "packageLogo": logoPath,
            "color": getProtocolColorCallback(
                protocolStatus
            ),
            "hosts": hosts,
            "projectId": projectId,
            "protocolClassName": protocolClassName,
            "thumbnailUrl": (
                buildProtocolThumbnailUrlCallback(
                    projectId,
                    int(protocol.getObjId()),
                )
                if protocol.hasObjId()
                else None
            ),
            "thumbnailRebuildUrl": (
                buildProtocolThumbnailRebuildUrlCallback(
                    projectId,
                    int(protocol.getObjId()),
                )
                if protocol.hasObjId()
                else None
            ),
        }

        steps.mark("header and info")
        references = protocol.citations()
        protocolHelp = protocol.getHelpText() + "\n\n"

        if references != ["No references provided"]:
            for reference in references:
                protocolHelp += reference + "\n"

        form = {
            "references": references,
            "help": protocolHelp,
        }

        steps.mark("help and citations")
        wizards = findProtocolWizardsWeb(
            project,
            protocol,
        )
        steps.mark("wizards")

        # Preserve the current viewer discovery call even though its
        # result is not currently included in the returned context.
        viewers = findViewersWebCallback(protocol)
        steps.mark("viewers")

        protocolFormSerializer = ProtocolFormSerializer()

        info["inputs"] = (
            protocolFormSerializer
            .serializeProtocolInputs(
                protocol=protocol,
                mapper=mapper,
                projectId=projectId,
                getScipionObjectIdCallback=getScipionObjectIdCallback,
                resolvePostgresqlProtocolDbIdCallback=resolvePostgresqlProtocolDbIdCallback,
                splitPointerValueCallback=splitPointerValueCallback,
            )
        )

        steps.mark("inputs")
        persistedOutputs = {}

        if mapper is not None:
            protocolId = getScipionObjectIdCallback(
                protocol
            )

            if protocolId not in (None, ""):
                persistedOutputs = RuntimeProtocolOutputPersistenceService().loadPersistedProtocolOutputs(
                    mapper=mapper,
                    projectId=projectId,
                    protocolId=protocolId,
                )

        info["outputs"] = (
            protocolFormSerializer
            .serializeProtocolOutputs(
                protocol=protocol,
                protocolName=protocolName,
                persistedOutputs=(
                    persistedOutputs
                ),
            )
        )

        steps.mark("outputs")
        paramsData, paramsValue = (
            protocolFormSerializer
            .serializeProtocolSections(
                protocol=protocol,
                wizards=wizards,
                mapper=mapper,
                projectId=projectId,
                headerParams=headerParams,
                runName=runName,
                getScipionObjectIdCallback=getScipionObjectIdCallback,
                resolvePostgresqlProtocolDbIdCallback=resolvePostgresqlProtocolDbIdCallback,
                splitPointerValueCallback=splitPointerValueCallback,
            )
        )

        try:
            paramsValue = dict(paramsValue or {})
        except Exception:
            paramsValue = {}


        if protocol.hasQueueParams():
            queueName, queueParams = (
                protocol.getQueueParams()
            )

            paramsValue["_queueName"] = str(
                queueName
                or ""
            )

            paramsValue["_queueParams"] = (
                queueParams
                if isinstance(
                    queueParams,
                    dict,
                )
                else {}
            )

        runtimeStatusSyncService = (
            RuntimeProtocolStatusSyncService()
        )

        paramsValue[
            runtimeStatusSyncService.RUNTIME_METADATA_KEY
        ] = runtimeStatusSyncService.buildRuntimeMetadata(
            protocol
        )

        protocolStatusText = str(protocolStatus or "").strip().lower()
        failedStatusTexts = {str(STATUS_FAILED).strip().lower(), str(STATUS_ABORTED).strip().lower()}
        finishedStatusText = str(STATUS_FINISHED).strip().lower()
        isStreaming = bool(protocol.worksInStreaming())

        if protocolStatusText in failedStatusTexts or (protocolStatusText == finishedStatusText and isStreaming):
            info["executeMode"] = {
                "continue": {"label": "Continue",
                             "help": "Continue the protocol execution preserving the existing execution state when possible."},
                "restart": {"label": "Restart",
                            "help": "Restart the protocol execution from scratch (keeps current params)."},
            }
        elif protocolStatusText == finishedStatusText:
            info["executeMode"] = {
                "restart": {"label": "Restart",
                            "help": "Restart the protocol execution from scratch (keeps current params)."},
            }
        else:
            info["executeMode"] = {
                "launch": {"label": "Launch", "help": "Start the protocol from its current configuration"},
                "restart": {"label": "Restart",
                            "help": "Restart the protocol execution from scratch (keeps current params)."},
            }

        steps.mark("params and execute modes")
        emptyInput, openSetPointer, emptyPointers = protocol.getInputStatus()
        steps.mark("input status")

        unavailablePostgresqlInputs = self._hasUnavailablePostgresqlInputs(
            mapper=mapper,
            projectId=projectId,
            protocol=protocol,
            getScipionObjectIdCallback=getScipionObjectIdCallback,
            resolvePostgresqlProtocolDbIdCallback=resolvePostgresqlProtocolDbIdCallback,
        )

        if openSetPointer or emptyPointers or unavailablePostgresqlInputs:
            info["executeMode"] = {
                "schedule": {
                    "label": "Schedule",
                    "help": (
                        "Schedule the protocol from its "
                        "current configuration"
                    ),
                },
            }

        if protocolStatus in (
                STATUS_LAUNCHED,
                STATUS_RUNNING,
                STATUS_SCHEDULED,
        ):
            info["executeMode"] = {
                "stop": {
                    "label": "Stop",
                    "help": "Stop the protocol",
                },
            }

        form["sections"] = paramsData

        context["info"] = info
        context["form"] = form
        context["values"] = paramsValue

        steps.mark("unavailable inputs and the rest")
        steps.logIfSlow()
        return context