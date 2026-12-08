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
import threading
import inspect
from types import SimpleNamespace
from contextlib import contextmanager

import pytest

import app.backend.runtime.postgresql_protocol_worker as postgresqlProtocolWorkerModule

from pyworkflow.object import (
    Object,
    Set,
)

from app.backend.runtime.postgresql_protocol_worker import (
    POSTGRESQL_RUN_MODE_RESUME,
    RuntimePostgresqlProtocolWorker,
    RuntimePostgresqlStepAdapter,
)


class ProtocolStub:
    def __init__(
            self,
            streaming=False,
            prerequisites=None,
            inputConditions=None,
    ):
        self.streaming = streaming
        self.prerequisites = [] if prerequisites is None else prerequisites
        self.inputConditions = dict(inputConditions or {})

    def worksInStreaming(self):
        return self.streaming

    def getPrerequisites(self):
        return self.prerequisites

    def getParam(self, paramName):
        return SimpleNamespace()

    def evalParamCondition(self, paramName):
        return self.inputConditions.get(paramName, True)


def buildWorker(
        streaming,
        parentStatus="running",
        outputExists=True,
        prerequisites=None,
        prerequisiteStatuses=None,
        validationErrors=None,
        inputRestoreErrors=None,
        inputCondition=True,
        parentOutputName="outputSet",
        outputKind="set",
        outputItemsCount=1,
        outputPublishedItemsCount=None,
):
    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = ProtocolStub(
        streaming=streaming,
        prerequisites=prerequisites,
        inputConditions={
            "inputSet": inputCondition,
        },
    )

    worker.loadParentStatuses = lambda: [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": parentStatus,
        },
    ]

    worker.loadInputRefs = lambda: [
        {
            "inputName": "inputSet",
            "itemIndex": 0,
            "parentProtocolDbId": 20,
            "parentProtocolId": 2,
            "parentOutputName": parentOutputName,
        },
    ]

    worker.getRuntimeOutputInfo = (
        lambda inputRef: {
            "exists": outputExists,
            "kind": (
                outputKind
                if outputExists
                else None
            ),
            "itemsCount": (
                outputItemsCount
                if outputExists
                else None
            ),
            "runtimeObjectId": (
                200
                if outputExists
                else None
            ),
            **(
                {"publishedItemsCount": outputPublishedItemsCount}
                if outputPublishedItemsCount is not None
                else {}
            ),
        }
    )

    prerequisiteStatuses = (
        prerequisiteStatuses
        or {}
    )

    def loadPrerequisiteStatuses(
            protocolIds,
    ):
        result = {}

        for protocolId in protocolIds:
            if (
                    protocolId
                    not in prerequisiteStatuses
            ):
                continue

            result[protocolId] = {
                "protocolDbId": (
                    100 + protocolId
                ),
                "protocolId": protocolId,
                "status": (
                    prerequisiteStatuses[
                        protocolId
                    ]
                ),
            }

        return result

    worker.loadPrerequisiteStatuses = (
        loadPrerequisiteStatuses
    )

    worker.validateAvailableInputs = (
        lambda inputRefs=None: {
            "inputRestoreErrors": list(
                inputRestoreErrors
                or []
            ),
            "validationErrors": list(
                validationErrors
                or []
            ),
        }
    )

    return worker


def test_WorkerDoesNotExecuteDirectPostgresqlQueries():
    source = inspect.getsource(RuntimePostgresqlProtocolWorker)

    assert "self.mapper.db.fetchOne(" not in source
    assert "self.mapper.db.fetchAll(" not in source
    assert "self.mapper.db.execute(" not in source


def test_WorkerLoadUsesMapperProjectRuntimeMetadata(
        authTestEnv,
        monkeypatch,
        tmp_path,
):
    projectPath = tmp_path / "runtime-project"
    import app.backend.database as databaseModule
    projectPath.mkdir()

    calls = {
        "runtimeMetadata": [],
    }

    class ForbiddenDbStub:
        def fetchOne(self, *args, **kwargs):
            raise AssertionError(
                "Worker load must not execute direct project SQL"
            )

    class MapperStub:
        def __init__(self):
            self.db = ForbiddenDbStub()

        def getProjectRuntimeMetadata(self, projectId):
            calls["runtimeMetadata"].append(projectId)

            return {
                "id": projectId,
                "name": str(projectPath),
            }

    runtimeMapper = object()

    class ProtocolStub:
        def getHostConfig(self):
            return SimpleNamespace(
                isQueueMandatory=lambda: 0,
            )

        def makeWorkingDir(self):
            calls["workingDirCreated"] = True

    protocol = ProtocolStub()

    class ProjectStub:
        def __init__(
                self,
                domain,
                path,
                projectId,
                flatMapper,
        ):
            calls["projectInit"] = {
                "domain": domain,
                "path": path,
                "projectId": projectId,
                "flatMapper": flatMapper,
            }

        def load(self, chdir=False):
            calls["projectLoadChdir"] = chdir

        def getPostgresqlRuntimeMapper(self):
            return runtimeMapper

        def getProtocol(self, protocolId):
            calls["loadedProtocolId"] = protocolId
            return protocol

    mapper = MapperStub()

    monkeypatch.setattr(
        databaseModule,
        "getMapper",
        lambda: mapper,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "PostgresqlProject",
        ProjectStub,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.Config,
        "getDomain",
        lambda: "test-domain",
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=7,
        protocolId=31,
    )

    worker.configureSchedulingLogging = lambda: None
    worker.load()

    assert calls == {
        "runtimeMetadata": [7],
        "projectInit": {
            "domain": "test-domain",
            "path": str(projectPath),
            "projectId": 7,
            "flatMapper": mapper,
        },
        "projectLoadChdir": True,
        "loadedProtocolId": 31,
        "workingDirCreated": True,
    }

    assert worker.mapper is mapper
    assert worker.runtimeMapper is runtimeMapper
    assert worker.protocol is protocol


def test_WorkerProtocolDbIdUsesStrictScipionIdentity():
    class IdentityMapperStub:
        def __init__(self):
            self.scipionLookups = []
            self.dbLookups = []

        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            self.scipionLookups.append({
                "projectId": projectId,
                "protocolId": protocolId,
            })
            return None

        def getProjectProtocolByDbId(self, projectId, protocolDbId):
            self.dbLookups.append({
                "projectId": projectId,
                "protocolDbId": protocolDbId,
            })

            return {
                "id": 31,
                "protocolId": "99",
            }

    mapper = IdentityMapperStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=7,
        protocolId=31,
    )
    worker.mapper = mapper

    with pytest.raises(
            RuntimeError,
            match="Protocol 31 was not found in PostgreSQL",
    ):
        worker.getProtocolDbId()

    assert mapper.scipionLookups == [
        {
            "projectId": 7,
            "protocolId": "31",
        },
    ]
    assert mapper.dbLookups == []


def test_WorkerAppliesTransientQueueOverrideInMemory():
    class QueueProtocolStub:
        def __init__(self):
            self.queueParams = None

        def useQueue(self):
            return True

        def setQueueParams(self, queueParams):
            self.queueParams = queueParams

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
        queueName="gpu",
        queueParams={
            "JOB_TIME": "72",
        },
    )

    worker.protocol = protocol

    assert worker._applyQueueLaunchOverride() is True

    assert protocol.queueParams == [
        "gpu",
        {
            "JOB_TIME": "72",
        },
    ]


@pytest.mark.parametrize(
    (
        "mandatoryCores",
        "numberOfMpi",
        "numberOfThreads",
        "initialUseQueue",
        "expectedUseQueue",
        "expectedApplied",
    ),
    [
        (0, 1, 1, False, False, False),
        (1, 1, 1, False, True, True),
        (1, 1, 1, True, True, False),
        (8, 2, 2, False, False, False),
        (8, 2, 4, False, True, True),
    ],
)
def test_WorkerAppliesMandatoryQueueRequirement(
        mandatoryCores,
        numberOfMpi,
        numberOfThreads,
        initialUseQueue,
        expectedUseQueue,
        expectedApplied,
):
    class ValueStub:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class HostConfigStub:
        def isQueueMandatory(self):
            return mandatoryCores

    class QueueProtocolStub:
        def __init__(self):
            self._useQueue = ValueStub(initialUseQueue)
            self.numberOfMpi = ValueStub(numberOfMpi)
            self.numberOfThreads = ValueStub(numberOfThreads)

        def getHostConfig(self):
            return HostConfigStub()

        def useQueue(self):
            return bool(self._useQueue.get())

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = protocol

    applied = worker._applyMandatoryQueueRequirement()

    assert applied is expectedApplied
    assert protocol.useQueue() is expectedUseQueue



def test_MandatoryQueueRequirementDoesNotPersistUseQueueSelection():
    class ValueStub:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class HostConfigStub:
        def isQueueMandatory(self):
            return 1

    class QueueProtocolStub:
        def __init__(self):
            self._useQueue = ValueStub(False)
            self.numberOfMpi = ValueStub(1)
            self.numberOfThreads = ValueStub(1)

        def getHostConfig(self):
            return HostConfigStub()

        def useQueue(self):
            return bool(
                self._useQueue.get()
            )

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = protocol

    assert (
        worker
        ._applyMandatoryQueueRequirement()
        is True
    )

    # Host policy must affect this execution only.
    # The persisted user choice remains untouched.
    assert protocol._useQueue.get() is False

    # Runtime behavior still sees the effective host policy.
    assert protocol.useQueue() is True


def test_QueuedWorkerKeepsTransientQueueExecutionAfterHostPolicyChanges():
    class ValueStub:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class HostConfigStub:
        def isQueueMandatory(self):
            return 0

    class QueueProtocolStub:
        def __init__(self):
            self._useQueue = ValueStub(False)
            self.numberOfMpi = ValueStub(1)
            self.numberOfThreads = ValueStub(1)
            self.queueParams = None

        def getHostConfig(self):
            return HostConfigStub()

        def useQueue(self):
            return bool(
                self._useQueue.get()
            )

        def setQueueParams(
                self,
                queueParams,
        ):
            self.queueParams = queueParams

    protocol = QueueProtocolStub()

    # queueParams are passed only to the worker already launched inside
    # the scheduler allocation. The host policy may have changed since
    # the original submission, but this execution is still queued.
    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
        queueName="gpu",
        queueParams={
            "JOB_TIME": "72",
        },
    )

    worker.protocol = protocol

    assert (
        worker
        ._applyMandatoryQueueRequirement()
        is False
    )

    assert (
        worker
        ._applyQueueLaunchOverride()
        is True
    )

    assert protocol._useQueue.get() is False
    assert protocol.useQueue() is True

    assert protocol.queueParams == [
        "gpu",
        {
            "JOB_TIME": "72",
        },
    ]


def test_WorkerMandatoryQueueAllowsQueueLaunchOverride():
    class ValueStub:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    class HostConfigStub:
        def isQueueMandatory(self):
            return 1

    class QueueProtocolStub:
        def __init__(self):
            self._useQueue = ValueStub(False)
            self.numberOfMpi = ValueStub(1)
            self.numberOfThreads = ValueStub(1)
            self.queueParams = None

        def getHostConfig(self):
            return HostConfigStub()

        def useQueue(self):
            return bool(self._useQueue.get())

        def setQueueParams(self, queueParams):
            self.queueParams = queueParams

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
        queueName="gpu",
        queueParams={
            "JOB_TIME": "72",
        },
    )

    worker.protocol = protocol

    assert worker._applyMandatoryQueueRequirement() is True
    assert worker._applyQueueLaunchOverride() is True

    assert protocol.useQueue() is True
    assert protocol.queueParams == [
        "gpu",
        {
            "JOB_TIME": "72",
        },
    ]


def test_StepAdapterProtocolDbIdUsesStrictScipionIdentity():
    class IdentityMapperStub:
        def __init__(self):
            self.scipionLookups = []
            self.dbLookups = []

        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            self.scipionLookups.append({
                "projectId": projectId,
                "protocolId": protocolId,
            })
            return None

        def getProjectProtocolByDbId(self, projectId, protocolDbId):
            self.dbLookups.append({
                "projectId": projectId,
                "protocolDbId": protocolDbId,
            })

            return {
                "id": 31,
                "protocolId": "99",
            }

    class ProtocolIdentityStub:
        def getObjId(self):
            return 31

    mapper = IdentityMapperStub()

    with pytest.raises(
            RuntimeError,
            match="Protocol 31 was not found in PostgreSQL",
    ):
        RuntimePostgresqlStepAdapter(
            mapper=mapper,
            projectId=7,
            protocol=ProtocolIdentityStub(),
        )

    assert mapper.scipionLookups == [
        {
            "projectId": 7,
            "protocolId": "31",
        },
    ]
    assert mapper.dbLookups == []


def test_RestoreDirectProtocolPointerExposesPersistedParentOutputs():
    bareParentProtocol = Object()
    bareParentProtocol.setObjId(2)

    hydratedParentProtocol = Object()
    hydratedParentProtocol.setObjId(2)
    hydratedParentProtocol.outputCoordinates = Object()

    class ProjectStub:
        def __init__(self):
            self.getProtocolCalls = []

        def getProtocol(self, protocolId):
            self.getProtocolCalls.append(int(protocolId))
            return bareParentProtocol

    class RuntimeMapperStub:
        def __init__(self):
            self.detachedCalls = []

        def selectDetachedProtocolViewById(
                self,
                protocolId,
                outputNames=None,
        ):
            self.detachedCalls.append({
                "protocolId": int(protocolId),
                "outputNames": outputNames,
            })
            return hydratedParentProtocol

    class InputProtocolStub:
        def getParam(self, paramName):
            assert paramName == "inputPickingProtocol"
            return SimpleNamespace()

    project = ProjectStub()
    runtimeMapper = RuntimeMapperStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = object()
    worker.project = project
    worker.runtimeMapper = runtimeMapper
    worker.protocol = InputProtocolStub()
    worker.getProtocolDbId = lambda: 30

    report = worker.restoreExecutionInputs(
        persistResolvedRefs=False,
        inputRefs=[{
            "inputName": "inputPickingProtocol",
            "itemIndex": 0,
            "parentProtocolDbId": 20,
            "parentProtocolId": 2,
            "parentOutputName": None,
        }],
    )

    assert report["errors"] == []
    assert report["restored"] == 1

    pointedProtocol = (
        worker.protocol
        .inputPickingProtocol
        .get()
    )

    assert pointedProtocol is hydratedParentProtocol
    assert hasattr(
        pointedProtocol,
        "outputCoordinates",
    )
    assert runtimeMapper.detachedCalls == [{
        "protocolId": 2,
        "outputNames": None,
    }]


def test_RestoreExecutionInputsRefreshesDetachedSetWithoutMutatingParentOutput(
        monkeypatch,
):
    class InputSet(Set):
        def __init__(self, size):
            super().__init__()
            self._size.set(size)
            self.refreshCalls = 0
            self.cloneCalls = 0
            self.lastClone = None
            self.cloneKwargs = []

        def clone(self, **kwargs):
            self.cloneCalls += 1
            self.cloneKwargs.append(dict(kwargs))

            runtimeClone = InputSet(self.getSize())
            runtimeClone.setObjId(self.getObjId())

            self.lastClone = runtimeClone
            return runtimeClone

        def refreshPostgresqlRuntimeState(self):
            self.refreshCalls += 1
            self._size.set(5236)
            return self

    class RuntimeMapperStub:
        def __init__(self, outputSet):
            self.outputSet = outputSet
            self.selectCalls = []

        def selectRuntimeInputObjectById(
                self,
                runtimeObjectId,
                runtimeObjectResolver=None,
        ):
            assert callable(runtimeObjectResolver)
            self.selectCalls.append(runtimeObjectId)
            return self.outputSet

    class GraphRepositoryStub:
        def getPostgresqlRuntimeOutputInfo(self, **kwargs):
            assert kwargs["projectId"] == 1
            assert kwargs["parentProtocolDbId"] == 20
            assert kwargs["outputName"] == "outputParticles"

            return {
                "exists": True,
                "runtimeObjectId": 44,
                "className": "SetOfParticles",
            }

    class InputProtocolStub:
        def getParam(self, paramName):
            assert paramName == "inputParticles"
            return SimpleNamespace()

    parentOutputSet = InputSet(2236)
    parentOutputSet.setObjId(44)

    runtimeMapper = RuntimeMapperStub(parentOutputSet)

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = object()
    worker.runtimeMapper = runtimeMapper
    worker.protocol = InputProtocolStub()
    worker.getProtocolDbId = lambda: 30

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "ProtocolGraphRepository",
        GraphRepositoryStub,
    )

    inputRefs = [{
        "inputName": "inputParticles",
        "itemIndex": 0,
        "parentProtocolDbId": 20,
        "parentProtocolId": 2,
        "parentOutputName": "outputParticles",
    }]

    firstReport = worker.restoreExecutionInputs(
        persistResolvedRefs=False,
        inputRefs=inputRefs,
    )

    assert firstReport["errors"] == []
    assert firstReport["restored"] == 1

    runtimeInputSet = parentOutputSet.lastClone

    assert runtimeInputSet is not None
    assert runtimeInputSet is not parentOutputSet
    assert parentOutputSet.cloneCalls == 1
    assert parentOutputSet.cloneKwargs == [
        {
            "_postgresqlDetachedConsumer": True,
        }
    ]
    assert parentOutputSet.refreshCalls == 0
    assert parentOutputSet.getSize() == 2236

    assert runtimeInputSet.refreshCalls == 1
    assert runtimeInputSet.getSize() == 5236
    assert worker.protocol.inputParticles.get() is runtimeInputSet
    assert firstReport["items"][0]["parentProtocolModified"] is False

    secondReport = worker.restoreExecutionInputs(
        persistResolvedRefs=False,
        inputRefs=inputRefs,
    )

    assert secondReport["errors"] == []
    assert parentOutputSet.cloneCalls == 1
    assert parentOutputSet.refreshCalls == 0
    assert parentOutputSet.getSize() == 2236

    assert runtimeInputSet.refreshCalls == 2
    assert runtimeInputSet.getSize() == 5236
    assert worker.protocol.inputParticles.get() is runtimeInputSet

    assert runtimeMapper.selectCalls == [
        44,
    ]


def test_ExecutionInputGenericObjectUsesDetachedRuntimeResolver():
    genericInput = Object()

    class RuntimeMapperStub:
        def __init__(self):
            self.calls = []

        def selectRuntimeInputObjectById(
                self,
                runtimeObjectId,
                runtimeObjectResolver=None,
        ):
            self.calls.append({
                "runtimeObjectId": runtimeObjectId,
                "runtimeObjectResolver": runtimeObjectResolver,
            })

            genericInput._postgresqlRuntimeObjectResolver = runtimeObjectResolver

            return genericInput

    runtimeMapper = RuntimeMapperStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.runtimeMapper = runtimeMapper

    firstResult = worker._getExecutionInputObject(
        700
    )

    secondResult = worker._getExecutionInputObject(
        700
    )

    assert firstResult is genericInput
    assert secondResult is genericInput

    assert len(runtimeMapper.calls) == 1
    assert runtimeMapper.calls[0]["runtimeObjectId"] == 700
    assert callable(
        runtimeMapper.calls[0]["runtimeObjectResolver"]
    )

    assert worker._executionInputObjectsByRuntimeObjectId == {
        700: genericInput,
    }
    assert genericInput._postgresqlRuntimeObjectResolver is runtimeMapper.calls[0]["runtimeObjectResolver"]

    worker._closeExecutionInputSets()

    assert "_postgresqlRuntimeObjectResolver" not in genericInput.__dict__
    assert worker._executionInputObjectsByRuntimeObjectId == {}


def test_CloseClosesDetachedExecutionInputSets():
    class RuntimeInputSet:
        def __init__(self):
            self.closeCalls = 0

        def close(self):
            self.closeCalls += 1

    runtimeInputSet = RuntimeInputSet()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker._executionInputSetsByRuntimeObjectId = {
        44: runtimeInputSet,
    }

    worker.close()

    assert runtimeInputSet.closeCalls == 1
    assert worker._executionInputSetsByRuntimeObjectId == {}


def test_NonStreamingProtocolWaitsForRunningParent():
    worker = buildWorker(
        streaming=False,
        parentStatus="running",
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "running",
            "reason": (
                "input_parent_not_finished"
            ),
        },
    ]


def test_NonStreamingProtocolWaitsForInteractiveParent():
    worker = buildWorker(
        streaming=False,
        parentStatus="interactive",
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "interactive",
            "reason": (
                "input_parent_not_finished"
            ),
        },
    ]


def test_NonStreamingProtocolStartsAfterParentFinished():
    worker = buildWorker(
        streaming=False,
        parentStatus="finished",
        outputExists=True,
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "failedParents"
    ] == []

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingInputs"
    ] == []

    assert readiness[
        "validationErrors"
    ] == []


def test_StreamingProtocolStartsWhenInputsValidate():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=True,
        validationErrors=[],
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingInputs"
    ] == []

    assert readiness[
        "validationErrors"
    ] == []


def test_StreamingProtocolWaitsForFirstSetItem():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=True,
        outputKind="set",
        outputItemsCount=0,
    )

    worker.validateAvailableInputs = (
        lambda inputRefs=None: pytest.fail(
            "Empty streaming Set must not "
            "reach protocol validation"
        )
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "validationErrors"
    ] == []

    assert readiness[
        "missingInputs"
    ] == [
        {
            "inputName": "inputSet",
            "itemIndex": 0,
            "parentProtocolDbId": 20,
            "parentProtocolId": 2,
            "parentOutputName": (
                "outputSet"
            ),
            "reason": (
                "parent_output_empty"
            ),
        },
    ]


def test_StreamingProtocolWaitsUntilTheParentWritesTheSetWithItems():
    # The item is stored at the append, the Set's attributes (e.g. odd/even) only at Set.write()
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=True,
        outputKind="set",
        outputItemsCount=1,
        outputPublishedItemsCount=0,
    )
    worker.validateAvailableInputs = (
        lambda inputRefs=None: pytest.fail("An unwritten streaming Set must not reach protocol validation")
    )

    readiness = worker.getReadinessState()

    assert [item["reason"] for item in readiness["missingInputs"]] == ["parent_output_empty"]


def test_StreamingProtocolAllowsEmptySetAfterParentFinished():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        outputExists=True,
        outputKind="set",
        outputItemsCount=0,
        validationErrors=[],
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingInputs"
    ] == []

    assert readiness[
        "validationErrors"
    ] == []


def test_StreamingProtocolStartsWithExistingOutputFromFailedParent():
    worker = buildWorker(
        streaming=True,
        parentStatus="failed",
        outputExists=True,
        validationErrors=[],
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingProtocolStartsWithExistingOutputFromAbortedParent():
    worker = buildWorker(
        streaming=True,
        parentStatus="aborted",
        outputExists=True,
        validationErrors=[],
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingProtocolFailsWhenFailedParentOutputDoesNotExist():
    worker = buildWorker(
        streaming=True,
        parentStatus="failed",
        outputExists=False,
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "failed",
        },
    ]
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingDirectProtocolInputFailsWhenParentFailed():
    worker = buildWorker(
        streaming=True,
        parentStatus="failed",
        parentOutputName=None,
    )

    worker.getRuntimeOutputInfo = lambda inputRef: (
        pytest.fail(
            "Direct protocol pointers must not resolve a parent output"
        )
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "failed",
        },
    ]
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_DirectProtocolInputStartsWhenParentIsInteractive():
    worker = buildWorker(
        streaming=False,
        parentStatus="interactive",
        parentOutputName=None,
        validationErrors=[],
    )

    worker.getRuntimeOutputInfo = lambda inputRef: (
        pytest.fail(
            "Direct protocol pointers must not resolve a parent output"
        )
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingProtocolValidatesExistingOutputFromFailedParent():
    worker = buildWorker(
        streaming=True,
        parentStatus="failed",
        outputExists=True,
        validationErrors=[
            "Input set does not contain enough items",
        ],
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == [
        "Input set does not contain enough items",
    ]


def test_NonStreamingProtocolStartsWithExistingOutputFromFailedParent():
    worker = buildWorker(
        streaming=False,
        parentStatus="failed",
        outputExists=True,
        validationErrors=[],
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingDirectProtocolInputWaitsForParentToFinish():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        parentOutputName=None,
    )

    worker.getRuntimeOutputInfo = lambda inputRef: (
        pytest.fail(
            "Direct protocol pointers must not resolve a parent output"
        )
    )

    readiness = worker.getReadinessState()

    assert readiness["pendingParents"] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "running",
            "reason": "input_parent_not_finished",
        },
    ]

    assert readiness["missingInputs"] == []


def test_StreamingDirectProtocolInputStartsAfterParentFinishes():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        parentOutputName=None,
        validationErrors=[],
    )

    worker.getRuntimeOutputInfo = lambda inputRef: (
        pytest.fail(
            "Direct protocol pointers must not resolve a parent output"
        )
    )

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []


def test_StreamingInputParentPrerequisiteWaitsForTerminalStatus():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=True,
        prerequisites="2",
        prerequisiteStatuses={
            2: "running",
        },
        validationErrors=[],
    )

    readiness = worker.getReadinessState()

    assert readiness["pendingParents"] == [
        {
            "protocolDbId": 102,
            "protocolId": 2,
            "status": "running",
            "reason": "prerequisite_not_terminal",
        },
    ]

    assert readiness["failedParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["missingPrerequisites"] == []


def test_StreamingProtocolWaitsUntilParentOutputExists():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=False,
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingInputs"
    ] == [
        {
            "inputName": "inputSet",
            "itemIndex": 0,
            "parentProtocolDbId": 20,
            "parentProtocolId": 2,
            "parentOutputName": "outputSet",
            "reason": (
                "parent_output_not_available"
            ),
        },
    ]


def test_StreamingProtocolIgnoresInputDisabledByCondition():
    validatedInputRefs = []

    worker = buildWorker(
        streaming=True,
        parentStatus="scheduled",
        outputExists=False,
        inputCondition=False,
        validationErrors=[],
    )

    def validateAvailableInputs(inputRefs=None):
        validatedInputRefs.append(list(inputRefs or []))

        return {
            "inputRestoreErrors": [],
            "validationErrors": [],
        }

    worker.validateAvailableInputs = validateAvailableInputs

    readiness = worker.getReadinessState()

    assert readiness["failedParents"] == []
    assert readiness["pendingParents"] == []
    assert readiness["missingInputs"] == []
    assert readiness["missingPrerequisites"] == []
    assert readiness["inputRestoreErrors"] == []
    assert readiness["validationErrors"] == []
    assert validatedInputRefs == [[]]


def test_StreamingProtocolWaitsWhileValidationFails():
    worker = buildWorker(
        streaming=True,
        parentStatus="running",
        outputExists=True,
        validationErrors=[
            "Input set does not contain enough items",
        ],
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingInputs"
    ] == []

    assert readiness[
        "validationErrors"
    ] == [
        "Input set does not contain enough items",
    ]


def test_CommaSeparatedPrerequisitesAreParsed():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        prerequisites="5, 8; 13",
    )

    assert (
        worker
        .getPrerequisiteProtocolIds()
        == {
            5,
            8,
            13,
        }
    )


def test_PrerequisiteIsCheckedWhenNotInputParent():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        outputExists=True,
        prerequisites="9",
        prerequisiteStatuses={
            9: "running",
        },
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == [
        {
            "protocolDbId": 109,
            "protocolId": 9,
            "status": "running",
            "reason": (
                "prerequisite_not_terminal"
            ),
        },
    ]


def test_FailedPrerequisiteDoesNotBlockProtocol():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        outputExists=True,
        prerequisites="9",
        prerequisiteStatuses={
            9: "failed",
        },
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "failedParents"
    ] == []

    assert readiness[
        "pendingParents"
    ] == []

    assert readiness[
        "missingPrerequisites"
    ] == []


def test_MissingPrerequisiteIsReported():
    worker = buildWorker(
        streaming=True,
        parentStatus="finished",
        outputExists=True,
        prerequisites="9",
        prerequisiteStatuses={},
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "missingPrerequisites"
    ] == [
        {
            "protocolId": 9,
            "reason": (
                "prerequisite_not_found"
            ),
        },
    ]


class DependencyEventListenerStub:
    def __init__(
            self,
            event=None,
    ):
        self.event = event
        self.waitCalls = []

    def wait(
            self,
            timeoutSeconds,
    ):
        self.waitCalls.append(
            timeoutSeconds
        )

        return self.event


def test_WaitForDependencyChangeUsesEventListener():
    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    listener = (
        DependencyEventListenerStub(
            event={
                "eventType": (
                    "protocol_changed"
                ),
                "projectId": 1,
                "protocolId": 2,
            }
        )
    )

    worker.dependencyEventListener = (
        listener
    )

    event = worker.waitForDependencyChange(
        90
    )

    assert event == {
        "eventType": (
            "protocol_changed"
        ),
        "projectId": 1,
        "protocolId": 2,
    }

    assert listener.waitCalls == [
        90,
    ]


def test_WaitUntilReadyReleasesPostgresqlResourcesBeforeBlocking(monkeypatch):
    events = []
    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)

    waitingState = {
        "failedParents": [],
        "pendingParents": [{
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "running",
            "reason": "dependency_not_finished",
        }],
        "missingInputs": [],
        "missingPrerequisites": [],
        "inputRestoreErrors": [],
        "validationErrors": [],
    }
    readyState = {
        "failedParents": [],
        "pendingParents": [],
        "missingInputs": [],
        "missingPrerequisites": [],
        "inputRestoreErrors": [],
        "validationErrors": [],
    }
    readinessStates = iter([waitingState, readyState])

    worker.getSchedulingProtocolLabel = lambda: "Protocol"
    worker.openDependencyEventListener = lambda: events.append("listener")
    worker.getReadinessState = lambda: next(readinessStates)
    worker.releaseCurrentThreadPostgresqlResources = lambda: events.append("release")
    worker.waitForDependencyChange = lambda seconds: events.append(("wait", seconds))

    monkeypatch.setenv("SCIPION_POSTGRESQL_EVENT_WAIT_SECONDS", "1")
    worker.waitUntilReady()

    assert events == [
        "listener",
        "release",
        ("wait", 1.0),
    ]


def test_StreamingProtocolWaitsForScheduledParent():
    worker = buildWorker(
        streaming=True,
        parentStatus="scheduled",
        outputExists=True,
    )

    readiness = (
        worker.getReadinessState()
    )

    assert readiness[
        "pendingParents"
    ] == [
        {
            "protocolDbId": 20,
            "protocolId": 2,
            "status": "scheduled",
            "reason": (
                "streaming_input_parent_not_started"
            ),
        },
    ]

    assert readiness[
        "missingInputs"
    ] == []



class ProtocolJobStoreStub:
    def __init__(self):
        self._jobId = []
        self._lock = threading.RLock()
        self.originalStoreCalls = []

    def _store(
            self,
            *objects,
    ):
        self.originalStoreCalls.append(
            objects
        )

    def _runSteps(
            self,
            doneSteps,
    ):
        return doneSteps


def test_StepAdapterPersistsQueueJobIdsInsteadOfChildObject():
    protocol = (
        ProtocolJobStoreStub()
    )

    adapter = object.__new__(
        RuntimePostgresqlStepAdapter
    )

    adapter.protocol = protocol

    persistedJobIds = []

    adapter.persistProtocolProcessIdentity = (
        lambda: persistedJobIds.append(
            list(
                protocol._jobId
            )
        )
    )

    adapter.install()

    protocol._jobId.append(
        "77"
    )

    protocol._store(
        protocol._jobId
    )

    assert persistedJobIds == [
        [
            "77",
        ],
    ]

    assert (
        protocol.originalStoreCalls
        == []
    )

    otherObject = object()

    protocol._store(
        otherObject
    )

    assert (
        protocol.originalStoreCalls
        == [
            (
                otherObject,
            ),
        ]
    )


def test_StepAdapterRedirectsNativeStepPersistenceToPostgresql():
    events = []

    class ProtocolStub:
        def __init__(self):
            self._jobId = []
            self._lock = threading.RLock()

        def loadSteps(self):
            raise AssertionError("Native loadSteps must not be used")

        def _runSteps(
                self,
                doneSteps,
        ):
            return doneSteps

        def _storeSteps(self):
            raise AssertionError("Native _storeSteps must not be used")

        def _Protocol__updateStep(self, step):
            raise AssertionError("Native __updateStep must not be used")

        def _updateSteps(self, updater, where="1"):
            raise AssertionError("Native _updateSteps must not be used")

        def _store(self, *objects):
            events.append(("originalStore", objects))

    protocol = ProtocolStub()

    adapter = object.__new__(
        RuntimePostgresqlStepAdapter
    )

    adapter.protocol = protocol

    adapter.loadPreviousSteps = (
        lambda: events.append("loadPreviousSteps") or ["previous"]
    )

    adapter.replaceSteps = (
        lambda: events.append("replaceSteps")
    )

    adapter.upsertStep = (
        lambda step: events.append(("upsertStep", step))
    )

    adapter.persistProtocolProcessIdentity = (
        lambda: events.append("persistProtocolProcessIdentity")
    )

    adapter.install()

    step = object()

    assert protocol.loadSteps() == ["previous"]

    protocol._storeSteps()
    protocol._Protocol__updateStep(step)

    assert events == [
        "loadPreviousSteps",
        "replaceSteps",
        ("upsertStep", step),
    ]


def test_StepAdapterReleasesPostgresqlResourcesAfterStepThreadFinishes():
    events = []

    class DbStub:
        def closeCurrentThreadResources(self):
            events.append(
                (
                    "close",
                    threading.get_ident(),
                )
            )

    class MapperStub:
        def __init__(self):
            self.db = DbStub()

    class ProtocolStub:
        def __init__(self):
            self._jobId = []
            self._lock = threading.RLock()

        def _store(self, *objects):
            pass

        def _runSteps(
                self,
                doneSteps,
        ):
            return doneSteps

    class StepStub:
        def _run(self):
            events.append(
                (
                    "run",
                    threading.get_ident(),
                )
            )

            return "done"

    protocol = ProtocolStub()
    step = StepStub()

    adapter = object.__new__(
        RuntimePostgresqlStepAdapter
    )

    adapter.protocol = protocol
    adapter.mapper = MapperStub()
    adapter.projectId = 7
    adapter.protocolId = 31

    adapter.upsertStep = lambda step: events.append(
        (
            "upsert",
            id(step),
        )
    )

    adapter.install()

    # Scipion calls this before creating StepThread.
    protocol._Protocol__updateStep(step)

    # Calling it again must not wrap _run twice.
    protocol._Protocol__updateStep(step)

    result = []

    thread = threading.Thread(
        target=lambda: result.append(
            step._run()
        )
    )

    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive()

    assert result == [
        "done",
    ]

    runEvents = [
        event
        for event in events
        if event[0] == "run"
    ]

    closeEvents = [
        event
        for event in events
        if event[0] == "close"
    ]

    assert len(runEvents) == 1
    assert len(closeEvents) == 1

    # Cleanup happens inside the same StepThread
    # that used PostgreSQL.
    assert closeEvents[0][1] == runEvents[0][1]


class UpdatedRuntimeStepStub:
    def getIndex(self):
        return 4


class DirectStepPersistenceServiceStub:
    def __init__(self):
        self.calls = []

    def buildProtocolStepForPostgresql(self, step, event="snapshot"):
        self.calls.append((step, event))
        return {"index": 4, "name": "finalStep", "status": "finished", "elapsedSeconds": 10.0}

    def buildProtocolStepsForPostgresql(self, protocol):
        raise AssertionError("upsertStep must serialize the updated step directly")


class ProtocolStepMapperStub:
    def __init__(self):
        self.calls = []

    def upsertProtocolStep(self, **kwargs):
        self.calls.append(kwargs)


def test_StepAdapterPersistsExactUpdatedStepSnapshot():
    step = UpdatedRuntimeStepStub()
    mapper = ProtocolStepMapperStub()
    stepService = DirectStepPersistenceServiceStub()
    adapter = object.__new__(RuntimePostgresqlStepAdapter)
    adapter.mapper = mapper
    adapter.projectId = 1
    adapter.protocolDbId = 20
    adapter.protocolId = 30
    adapter.protocol = SimpleNamespace(_steps=[object()])
    adapter.stepService = stepService

    adapter.upsertStep(step)

    assert stepService.calls == [(step, "step-updated")]
    assert mapper.calls[0]["step"]["status"] == "finished"
    assert mapper.calls[0]["step"]["elapsedSeconds"] == 10.0


class ResumeItemStub(Object):
    pass


class ResumeSetStub(Set):
    ITEM_TYPE = ResumeItemStub

    def __init__(self):
        super().__init__()
        self.enablePostgresqlWriteCalls = 0
        self.writeCalls = 0

    def supportsPostgresqlNativeWrite(self):
        return True

    def enablePostgresqlWrite(self):
        self.enablePostgresqlWriteCalls += 1
        return self

    def write(self, properties=True):
        self.writeCalls += 1


class ForbiddenSqliteMaterializer:
    def __getattr__(self, attributeName):
        raise AssertionError("SQLite materializer must not be used. attributeName=%s" % attributeName)


class ResumeObjectMapperStub:
    def listProtocolStoredObjects(
            self,
            projectId,
            protocolDbId,
    ):
        return [
            {
                "path": "outputParticles",
                "name": "outputParticles",
                "parentObjectId": None,
                "scipionObjId": 44,
            },
        ]


class ResumeRuntimeMapperStub:
    def __init__(
            self,
            outputSet,
    ):
        self.outputSet = outputSet

        self.objectMapper = (
            ResumeObjectMapperStub()
        )

    def selectRuntimeInputObjectById(
            self,
            runtimeObjectId,
    ):
        assert runtimeObjectId == 44
        return self.outputSet


class ResumeProtocolStub:
    def __init__(self):
        self._outputs = []

        self._useOutputList = (
            SimpleNamespace(
                set=lambda value: None
            )
        )


def test_ResumeUsesNativePostgresqlWritableSet():
    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
        runMode=(
            POSTGRESQL_RUN_MODE_RESUME
        ),
    )

    outputSet = ResumeSetStub()
    outputSet.setObjId(44)

    # The test must fail if the SQLite compatibility materializer is accessed.
    outputSet._postgresqlSqliteMaterializer = ForbiddenSqliteMaterializer()

    worker.protocol = (
        ResumeProtocolStub()
    )

    worker.runtimeMapper = (
        ResumeRuntimeMapperStub(
            outputSet
        )
    )

    worker.getProtocolDbId = (
        lambda: 20
    )

    report = (
        worker.restoreResumeOutputs()
    )

    assert report["errors"] == []
    assert report["restored"] == 1

    assert (
        outputSet
        .enablePostgresqlWriteCalls
        == 1
    )

    assert outputSet.writeCalls == 1

    assert (
        worker.protocol.outputParticles
        is outputSet
    )

    assert (
        report["items"][0][
            "writablePostgresql"
        ]
        is True
    )

    assert (
        outputSet.getStreamState()
        == Set.STREAM_OPEN
    )



def test_MarkFailedFinalizesManagedElapsedBeforeStoringFailedProtocol(
        monkeypatch,
):
    events = []
    elapsedSnapshot = {
        "elapsedTimeSeconds": 12.0,
        "elapsedUpdatedAtEpochSeconds": 100.0,
    }

    class StatusServiceStub:
        def captureProtocolElapsedState(
                self,
                mapper,
                projectId,
                protocolId,
        ):
            events.append("capture_elapsed")
            return dict(elapsedSnapshot)

        def finalizeProtocolElapsedTime(
                self,
                mapper,
                projectId,
                protocolId,
                elapsedSnapshot,
                stoppedAtEpochSeconds,
        ):
            events.append((
                "finalize_elapsed",
                dict(elapsedSnapshot),
                stoppedAtEpochSeconds,
            ))
            return {
                "elapsedTimeSeconds": 27.0,
            }

    class FailedProtocolStub:
        def setFailed(
                self,
                message,
        ):
            events.append((
                "failed",
                message,
            ))

    database = SimpleNamespace(
        rollback=lambda: events.append(
            "rollback"
        )
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=344,
        protocolId=24,
    )

    worker.mapper = SimpleNamespace(
        db=database
    )

    worker.protocol = FailedProtocolStub()

    worker.storeProtocol = (
        lambda: events.append(
            "store"
        )
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "RuntimeProtocolStatusSyncService",
        StatusServiceStub,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.time,
        "time",
        lambda: 115.0,
    )

    worker.markFailed(
        RuntimeError(
            "database failure"
        )
    )

    assert events == [
        "rollback",
        "capture_elapsed",
        (
            "finalize_elapsed",
            elapsedSnapshot,
            115.0,
        ),
        (
            "failed",
            "database failure",
        ),
        "store",
    ]


def test_MarkFailedRollsBackBeforeStoringProtocol(
        monkeypatch,
):
    events = []

    class StatusServiceStub:
        def captureProtocolElapsedState(
                self,
                mapper,
                projectId,
                protocolId,
        ):
            return {}

        def finalizeProtocolElapsedTime(
                self,
                mapper,
                projectId,
                protocolId,
                elapsedSnapshot,
                stoppedAtEpochSeconds,
        ):
            return {
                "elapsedTimeSeconds": 0.0,
            }

    class FailedProtocolStub:
        def setFailed(
                self,
                message,
        ):
            events.append(
                (
                    "failed",
                    message,
                )
            )

    database = SimpleNamespace(
        rollback=lambda: events.append(
            "rollback"
        )
    )

    worker = (
        RuntimePostgresqlProtocolWorker(
            projectId=344,
            protocolId=24,
        )
    )

    worker.mapper = SimpleNamespace(
        db=database
    )

    worker.protocol = (
        FailedProtocolStub()
    )

    worker.storeProtocol = (
        lambda: events.append(
            "store"
        )
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "RuntimeProtocolStatusSyncService",
        StatusServiceStub,
    )

    worker.markFailed(
        RuntimeError(
            "database failure"
        )
    )

    assert events == [
        "rollback",
        (
            "failed",
            "database failure",
        ),
        "store",
    ]


def test_RunCleansStaleCompatibilitySqliteWorkersBeforeLoad():
    events = []

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.cleanupStaleCompatibilitySqliteSnapshots = (
        lambda: events.append(
            "stale-cleanup"
        )
    )

    worker.load = lambda: events.append(
        "load"
    )

    worker.waitUntilReady = lambda: events.append(
        "wait"
    )

    worker.execute = (
        lambda: events.append(
            "execute"
        )
        or 0
    )

    worker.close = lambda: events.append(
        "close"
    )

    worker.cleanupCompatibilitySqliteSnapshots = (
        lambda: events.append(
            "cleanup"
        )
    )

    assert worker.run(
        execute=True
    ) == 0

    assert events == [
        "stale-cleanup",
        "load",
        "wait",
        "execute",
        "close",
        "cleanup",
    ]

def test_RunClosesWorkerBeforeCleaningCompatibilitySqliteSnapshots():
    events = []

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.load = lambda: events.append("load")
    worker.waitUntilReady = lambda: events.append("wait")
    worker.execute = lambda: events.append("execute") or 0
    worker.close = lambda: events.append("close")
    worker.cleanupCompatibilitySqliteSnapshots = lambda: events.append("cleanup")

    assert worker.run(
        execute=True
    ) == 0

    assert events == [
        "load",
        "wait",
        "execute",
        "close",
        "cleanup",
    ]


def test_RunCleansCompatibilitySqliteSnapshotsAfterFailure():
    events = []

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.load = lambda: events.append("load")
    worker.waitUntilReady = lambda: events.append("wait")

    def failExecution():
        events.append("execute")
        raise RuntimeError("protocol failure")

    worker.execute = failExecution

    worker.markFailed = lambda error: events.append(
        (
            "failed",
            str(error),
        )
    )

    worker.close = lambda: events.append("close")
    worker.cleanupCompatibilitySqliteSnapshots = lambda: events.append("cleanup")

    assert worker.run(
        execute=True
    ) == 1

    assert events == [
        "load",
        "wait",
        "execute",
        (
            "failed",
            "protocol failure",
        ),
        "close",
        "cleanup",
    ]


def test_CompatibilitySqliteCleanupFailureIsBestEffort(
        monkeypatch,
):
    def failCleanup(cls):
        raise RuntimeError(
            "cleanup failure"
        )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.PostgresqlRuntimeSetSqliteMaterializer,
        "cleanupCurrentWorkerDirectory",
        classmethod(failCleanup),
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    report = worker.cleanupCompatibilitySqliteSnapshots()

    assert report["removed"] is False
    assert report["deletedCount"] == 0
    assert report["registryEntriesRemoved"] == 0
    assert report["error"] == "cleanup failure"


def test_WaitForUserExecutionSlotWaitsUntilRunningSlotIsAvailable(
        monkeypatch,
):
    slotUsages = iter([
        {
            "count": 2,
            "executionRunning": False,
        },
        {
            "count": 1,
            "executionRunning": False,
        },
    ])

    lockEvents = []
    sleepCalls = []
    storedStatuses = []

    class MapperStub:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            return {
                "status": "launched",
                "params": {
                    "_scipionWebRuntime": {
                    "launchedByUserId": 7,
                    "executionId": "execution-123",
},
                },
            }

        @contextmanager
        def protocolExecutionUserLock(
                self,
                userId,
        ):
            lockEvents.append(
                ("enter", userId)
            )

            try:
                yield
            finally:
                lockEvents.append(
                    ("exit", userId)
                )

        def getRunningExecutionSlotUsageForUser(
                self,
                userId,
                executionId,
        ):
            assert userId == 7

            assert (
                    executionId
                    == "execution-123"
            )

            return next(
                slotUsages
            )

    class ProtocolStub:
        def __init__(self):
            self.status = "launched"

        def getStatus(self):
            return self.status

        def setStatus(
                self,
                status,
        ):
            self.status = status

    class SettingsServiceStub:
        def getRuntimeInstanceSettings(
                self,
                mapper,
                currentUser,
        ):
            return {
                "maxConcurrentRunsPerUser": 2,
            }

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()

    worker.storeProtocol = lambda: (
        storedStatuses.append(
            worker.protocol.getStatus()
        )
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        SettingsServiceStub,
    )

    monkeypatch.setenv(
        "SCIPION_POSTGRESQL_EXECUTION_SLOT_POLL_SECONDS",
        "0.25",
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.time,
        "sleep",
        lambda seconds: sleepCalls.append(
            seconds
        ),
    )

    assert (
        worker.waitForUserExecutionSlot()
        is True
    )

    assert sleepCalls == [
        0.25,
    ]

    assert lockEvents == [
        ("enter", 7),
        ("exit", 7),
        ("enter", 7),
        ("exit", 7),
    ]

    assert storedStatuses == [
        "running",
    ]

    assert (
        worker.protocol.getStatus()
        == "running"
    )


def test_WaitForUserExecutionSlotReleasesPostgresqlResourcesWhileSleeping(monkeypatch):
    slotUsages = iter([
        {"count": 2, "executionRunning": False},
        {"count": 1, "executionRunning": False},
    ])
    events = []

    class MapperStub:
        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            return {
                "status": "launched",
                "params": {
                    "_scipionWebRuntime": {
                        "launchedByUserId": 7,
                        "executionId": "execution-123",
                    },
                },
            }

        @contextmanager
        def protocolExecutionUserLock(self, userId):
            yield

        def getRunningExecutionSlotUsageForUser(self, userId, executionId):
            return next(slotUsages)

    class ProtocolStub:
        def __init__(self):
            self.status = "launched"

        def getStatus(self):
            return self.status

        def setStatus(self, status):
            self.status = status

    class SettingsServiceStub:
        def getRuntimeInstanceSettings(self, mapper, currentUser):
            return {"maxConcurrentRunsPerUser": 2}

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()
    worker.storeProtocol = lambda: None
    worker.releaseCurrentThreadPostgresqlResources = lambda: events.append("release")

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        SettingsServiceStub,
    )
    monkeypatch.setenv(
        "SCIPION_POSTGRESQL_EXECUTION_SLOT_POLL_SECONDS",
        "0.25",
    )
    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.time,
        "sleep",
        lambda seconds: events.append(("sleep", seconds)),
    )

    assert worker.waitForUserExecutionSlot() is True
    assert events == [
        "release",
        ("sleep", 0.25),
    ]


def test_WaitForUserExecutionSlotReusesRunningWorkflowExecutionSlot(
        monkeypatch,
):
    storedStatuses = []
    slotUsageCalls = []

    class MapperStub:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            return {
                "status": "launched",
                "params": {
                    "_scipionWebRuntime": {
                        "launchedByUserId": 7,
                        "executionId": (
                            "workflow-execution-123"
                        ),
                    },
                },
            }

        @contextmanager
        def protocolExecutionUserLock(
                self,
                userId,
        ):
            assert userId == 7
            yield

        def getRunningExecutionSlotUsageForUser(
                self,
                userId,
                executionId,
        ):
            slotUsageCalls.append({
                "userId": userId,
                "executionId": executionId,
            })

            return {
                "count": 4,
                "executionRunning": True,
            }

    class ProtocolStub:
        def __init__(self):
            self.status = "launched"

        def getStatus(self):
            return self.status

        def setStatus(
                self,
                status,
        ):
            self.status = status

    class SettingsServiceStub:
        def getRuntimeInstanceSettings(
                self,
                mapper,
                currentUser,
        ):
            return {
                "maxConcurrentRunsPerUser": 4,
            }

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()

    worker.storeProtocol = lambda: (
        storedStatuses.append(
            worker.protocol.getStatus()
        )
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        SettingsServiceStub,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule.time,
        "sleep",
        lambda seconds: pytest.fail(
            "A protocol belonging to an already "
            "running workflow execution must not "
            "wait for another slot."
        ),
    )

    assert (
        worker.waitForUserExecutionSlot()
        is True
    )

    assert slotUsageCalls == [
        {
            "userId": 7,
            "executionId": (
                "workflow-execution-123"
            ),
        },
    ]

    assert storedStatuses == [
        "running",
    ]

    assert (
        worker.protocol.getStatus()
        == "running"
    )


def test_WaitForUserExecutionSlotDoesNotLimitProtocolWithoutExecutionUser(
        monkeypatch,
):
    class MapperStub:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            return {
                "status": "launched",
                "params": {},
            }

        def getRunningExecutionSlotUsageForUser(
                self,
                userId,
                executionId,
        ):
            raise AssertionError(
                "Protocol without execution user "
                "must not use the per-user limit."
            )

    class ProtocolStub:
        def __init__(self):
            self.status = "launched"

        def getStatus(self):
            return self.status

        def setStatus(
                self,
                status,
        ):
            self.status = status

    class FailSettingsService:
        def __init__(self):
            raise AssertionError(
                "Protocol without execution user "
                "must not read the concurrency setting."
            )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        FailSettingsService,
    )

    assert (
        worker.waitForUserExecutionSlot()
        is True
    )

    assert (
        worker.protocol.getStatus()
        == "launched"
    )


def test_WaitForUserExecutionSlotStopsWaitingAfterProtocolBecomesTerminal(
        monkeypatch,
):
    @contextmanager
    def executionLock(
            userId,
    ):
        yield

    class MapperStub:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            return {
                "status": "aborted",
                "params": {
                    "_scipionWebRuntime": {
                        "launchedByUserId": 7,
                    },
                },
            }

        protocolExecutionUserLock = staticmethod(
            executionLock
        )

        def getRunningExecutionSlotUsageForUser(
                self,
                userId,
                executionId,
        ):
            raise AssertionError(
                "Terminal protocol must not "
                "try to acquire a slot."
            )

    class ProtocolStub:
        def getStatus(self):
            return "launched"

        def setStatus(
                self,
                status,
        ):
            pass

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()

    assert (
        worker.waitForUserExecutionSlot()
        is False
    )


def test_ExecuteWaitsForUserExecutionSlotBeforeRunningProtocol():
    source = inspect.getsource(
        RuntimePostgresqlProtocolWorker.execute
    )

    assert (
        "waitForUserExecutionSlot"
        in source
    )

    assert (
        source.index(
            "waitForUserExecutionSlot"
        )
        < source.index(
            "self.protocol.run()"
        )
    )


def test_EffectiveQueueLaunchParamsUsesRuntimeApiSettings(monkeypatch):
    class SettingsServiceStub:
        def getRuntimeInstanceSettings(self, mapper, currentUser):
            return {
                "defaultQueueName": "gpu",
            }

        def getRuntimeHostSettings(self, mapper, currentUser):
            return {
                "queues": [
                    {
                        "name": "cpu",
                        "params": [
                            {
                                "variableName": "JOB_TIME",
                                "value": "24",
                            },
                        ],
                    },
                    {
                        "name": "gpu",
                        "params": [
                            {
                                "variableName": "JOB_TIME",
                                "value": "72",
                            },
                            {
                                "variableName": "JOB_MEMORY",
                                "value": "64000",
                            },
                            {
                                "variableName": "GPU_COUNT",
                                "value": "1",
                            },
                        ],
                    },
                ],
            }

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        SettingsServiceStub,
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = object()

    queueName, queueParams = worker._getEffectiveQueueLaunchParams()

    assert queueName == "gpu"
    assert queueParams == {
        "JOB_TIME": "72",
        "JOB_MEMORY": "64000",
        "GPU_COUNT": "1",
    }


def test_EffectiveQueueLaunchParamsFallsBackToFirstConfiguredQueue(monkeypatch):
    class SettingsServiceStub:
        def getRuntimeInstanceSettings(self, mapper, currentUser):
            return {
                "defaultQueueName": "missing",
            }

        def getRuntimeHostSettings(self, mapper, currentUser):
            return {
                "queues": [
                    {
                        "name": "gpu",
                        "params": [
                            {
                                "variableName": "JOB_TIME",
                                "value": "72",
                            },
                        ],
                    },
                ],
            }

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "SettingsService",
        SettingsServiceStub,
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.mapper = object()

    queueName, queueParams = worker._getEffectiveQueueLaunchParams()

    assert queueName == "gpu"
    assert queueParams == {
        "JOB_TIME": "72",
    }



def test_EnsureQueueLaunchParamsIgnoresEmptyPersistedQueueSelection():
    class QueueProtocolStub:
        def __init__(self):
            # This is the shape currently left by a protocol whose
            # queue UI selection is empty.
            self.queueParams = [
                "",
                {},
            ]

        def hasQueueParams(self):
            return True

        def getQueueParams(self):
            return self.queueParams

        def setQueueParams(
                self,
                queueParams,
        ):
            self.queueParams = queueParams

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = protocol

    worker._getEffectiveQueueLaunchParams = lambda: (
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    )

    queueName, queueParams = (
        worker._ensureQueueLaunchParams()
    )

    # Empty persisted queue metadata is not a usable queue
    # selection. Mandatory runtime queue execution must fall
    # back to the effective host/instance queue configuration.
    assert queueName == "gpu"

    assert queueParams == {
        "JOB_TIME": "72",
        "JOB_MEMORY": "64000",
    }

    assert protocol.queueParams == [
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    ]


def test_EnsureQueueLaunchParamsUsesEffectiveSettingsWhenOverrideIsMissing():
    class QueueProtocolStub:
        def __init__(self):
            self.queueParams = None

        def hasQueueParams(self):
            return self.queueParams is not None

        def getQueueParams(self):
            return self.queueParams

        def setQueueParams(self, queueParams):
            self.queueParams = queueParams

    protocol = QueueProtocolStub()

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = protocol

    worker._getEffectiveQueueLaunchParams = lambda: (
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    )

    queueName, queueParams = (
        worker._ensureQueueLaunchParams()
    )

    assert queueName == "gpu"

    assert queueParams == {
        "JOB_TIME": "72",
        "JOB_MEMORY": "64000",
    }

    assert protocol.queueParams == [
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    ]


def test_BuildStepsExecutorUsesEffectiveQueueParams(
        monkeypatch,
):
    calls = {}

    class QueueStepsProtocolStub:
        def __init__(self):
            self.queueParams = None
            self.numberOfThreads = SimpleNamespace(
                get=lambda: 1
            )

        def getHostConfig(self):
            return "host"

        def getGpuList(self):
            return []

        def useQueue(self):
            return True

        def useQueueForSteps(self):
            return True

        def modeParallel(self):
            return False

        def hasQueueParams(self):
            return self.queueParams is not None

        def getQueueParams(self):
            return self.queueParams

        def setQueueParams(self, queueParams):
            self.queueParams = queueParams

        def getSubmitDict(self):
            queueName, queueParams = self.queueParams

            submitDict = {
                "JOB_QUEUE": queueName,
            }

            submitDict.update(
                queueParams
            )

            return submitDict

    def buildQueueStepExecutor(
            hostConfig,
            submitDict,
            numberOfThreads,
            gpuList=None,
    ):
        calls["hostConfig"] = hostConfig
        calls["submitDict"] = dict(
            submitDict
        )
        calls["numberOfThreads"] = (
            numberOfThreads
        )
        calls["gpuList"] = gpuList

        return "queue-executor"

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "QueueStepExecutor",
        buildQueueStepExecutor,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "anonimizeGPUs",
        lambda gpuList: gpuList,
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = (
        QueueStepsProtocolStub()
    )

    worker._getEffectiveQueueLaunchParams = lambda: (
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    )

    executor = worker.buildStepsExecutor()

    assert executor == "queue-executor"

    assert calls["submitDict"] == {
        "JOB_QUEUE": "gpu",
        "JOB_TIME": "72",
        "JOB_MEMORY": "64000",
    }


def test_SubmitToQueueForwardsEffectiveParamsToExecuteWorker(
        monkeypatch,
):
    calls = {}

    class QueueProtocolStub:
        def __init__(self):
            self.queueParams = None
            self.jobId = None
            self.pid = None
            self.status = None

        def hasQueueParams(self):
            return self.queueParams is not None

        def getQueueParams(self):
            return self.queueParams

        def setQueueParams(self, queueParams):
            self.queueParams = queueParams

        def getHostConfig(self):
            return "host"

        def getSubmitDict(self):
            queueName, queueParams = self.queueParams

            submitDict = {
                "JOB_QUEUE": queueName,
            }

            submitDict.update(
                queueParams
            )

            return submitDict

        def setJobId(self, jobId):
            self.jobId = jobId

        def setPid(self, pid):
            self.pid = pid

        def setStatus(self, status):
            self.status = status

    def buildWorkerCommand(**kwargs):
        calls["commandArgs"] = kwargs
        return ["worker-command"]

    def submit(
            hostConfig,
            submitDict,
            cwd,
            env,
    ):
        calls["hostConfig"] = hostConfig
        calls["submitDict"] = dict(
            submitDict
        )
        calls["cwd"] = cwd

        return "12345", None

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "buildPostgresqlWorkerCommand",
        buildWorkerCommand,
    )

    monkeypatch.setattr(
        postgresqlProtocolWorkerModule,
        "_submit",
        submit,
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )

    worker.protocol = QueueProtocolStub()

    worker.project = SimpleNamespace(
        path="/tmp/project"
    )

    worker._getEffectiveQueueLaunchParams = lambda: (
        "gpu",
        {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    )

    worker.storeProtocol = lambda: None
    worker.markProtocolExecutionLaunched = lambda: None

    assert worker.submitToQueue() == 0

    assert calls["commandArgs"] == {
        "projectId": 1,
        "protocolId": 30,
        "execute": True,
        "runMode": "restart",
        "queueName": "gpu",
        "queueParams": {
            "JOB_TIME": "72",
            "JOB_MEMORY": "64000",
        },
    }

    assert calls["submitDict"]["JOB_QUEUE"] == "gpu"
    assert calls["submitDict"]["JOB_TIME"] == "72"
    assert calls["submitDict"]["JOB_MEMORY"] == "64000"


def test_ExecuteFinalizesManagedElapsedBeforeTerminalStore():
    source = inspect.getsource(
        RuntimePostgresqlProtocolWorker.execute
    )

    markIndex = source.index(
        'self.markProtocolExecutionLaunched()'
    )

    waitIndex = source.index(
        'self.waitForUserExecutionSlot()',
        markIndex,
    )

    runIndex = source.index(
        'self.protocol.run()',
        waitIndex,
    )

    captureIndex = source.index(
        '.captureProtocolElapsedState(',
        runIndex,
    )

    finalizeIndex = source.index(
        '.finalizeProtocolElapsedTime(',
        captureIndex,
    )

    terminalStoreIndex = source.index(
        'self.storeProtocol()',
        runIndex,
    )

    assert (
        markIndex
        < waitIndex
        < runIndex
        < captureIndex
        < finalizeIndex
        < terminalStoreIndex
    )


@pytest.mark.parametrize("previousHostname", [None, "previous-node-01"])
def test_RegisterCoordinatorProcessPersistsOwnerHostname(monkeypatch, previousHostname):
    import json
    import socket

    coordinatorPid = 23456
    coordinatorHostname = "coordinator-node-03"
    row = {
        "id": 50,
        "status": "scheduled",
        "params": {
            "inputImages": "preserved-input",
            "_scipionWebRuntime": {
                "executionId": "workflow-execution",
                "elapsedTimeSeconds": 18.5,
                "pid": None,
                "jobIds": [],
            },
        },
    }
    if previousHostname is not None:
        row["params"]["_scipionWebRuntime"]["hostname"] = previousHostname
    updates = []

    class CoordinatorProtocol:
        def __init__(self):
            self.pid = 0

        def setPid(self, pid):
            self.pid = pid

        def getPid(self):
            return self.pid

        def getJobIds(self):
            return []

    class CoordinatorMapper:
        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            assert projectId == 1
            assert str(protocolId) == "30"
            return dict(row)

        def updateProtocol(self, values):
            assert values["id"] == row["id"]
            updates.append(dict(values))
            row.update(values)

    monkeypatch.setattr(postgresqlProtocolWorkerModule.os, "getpid", lambda: coordinatorPid)
    monkeypatch.setattr(socket, "gethostname", lambda: coordinatorHostname)

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = CoordinatorMapper()
    worker.protocol = CoordinatorProtocol()

    worker.registerCoordinatorProcess()

    assert updates, "Coordinator registration must persist its process identity"
    params = json.loads(row["params"]) if isinstance(row["params"], str) else row["params"]
    metadata = params["_scipionWebRuntime"]
    assert worker.protocol.getPid() == coordinatorPid
    assert metadata["pid"] == coordinatorPid
    assert metadata["jobIds"] == []
    assert row["status"] == "scheduled"
    assert params["inputImages"] == "preserved-input"
    assert metadata["executionId"] == "workflow-execution"
    assert metadata["elapsedTimeSeconds"] == 18.5
    assert metadata.get("hostname") == coordinatorHostname


def test_StaleCoordinatorCannotOverwriteNewRunOwnership(monkeypatch):
    import socket
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

    oldRunId = "coordinator-run-old"
    currentRunId = "coordinator-run-new"
    currentHostname = "node-current"
    currentPid = 34567
    staleHostname = "node-stale"
    stalePid = 23456
    metadata = {
        "executionId": "shared-workflow-execution",
        "coordinatorRunId": currentRunId,
        "hostname": currentHostname,
        "pid": currentPid,
        "jobIds": [],
    }
    row = {
        "id": 50,
        "status": "scheduled",
        "params": {"_scipionWebRuntime": dict(metadata)},
    }
    updates = []

    class CoordinatorProtocol:
        def __init__(self):
            self.pid = 0

        def setPid(self, pid):
            self.pid = pid

        def getPid(self):
            return self.pid

        def getJobIds(self):
            return []

    class CoordinatorMapper:
        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            assert projectId == 1
            assert str(protocolId) == "30"
            return dict(row)

        def updateProtocol(self, values):
            updates.append(dict(values))
            row.update(values)

    monkeypatch.setattr(postgresqlProtocolWorkerModule.os, "getpid", lambda: stalePid)
    monkeypatch.setattr(socket, "gethostname", lambda: staleHostname)

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = CoordinatorMapper()
    worker.protocol = CoordinatorProtocol()
    worker.coordinatorRunId = oldRunId

    try:
        worker.registerCoordinatorProcess()
    except RuntimeError:
        pass

    storedParams = RuntimeProtocolStatusSyncService().normalizeParams(row["params"])
    assert updates == [], "An old coordinator must not overwrite the current run"
    assert storedParams["_scipionWebRuntime"] == metadata
    assert row["status"] == "scheduled"


def test_StaleCoordinatorFailureDoesNotMarkNewRunFailed():
    events = []
    row = {
        "id": 50,
        "status": "scheduled",
        "params": {"_scipionWebRuntime": {"coordinatorRunId": "new-run"}},
    }

    class Mapper:
        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            assert (projectId, protocolId) == (1, 30)
            return dict(row)

        def updateProjectProtocolStatus(self, **kwargs):
            events.append("fallback-failed")
            row["status"] = "failed"

    class Protocol:
        failed = False

        def setFailed(self, message):
            self.failed = True
            events.append("failed")

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = Mapper()
    worker.protocol = Protocol()
    worker.coordinatorRunId = "old-run"
    worker.rollbackPostgresqlTransaction = lambda: events.append("rollback")

    def storeProtocol():
        events.append("store")
        if worker.protocol.failed:
            row["status"] = "failed"

    worker.storeProtocol = storeProtocol
    worker.markFailed(RuntimeError("old coordinator failed"))

    assert "failed" not in events
    assert "store" not in events
    assert "fallback-failed" not in events
    assert row["status"] == "scheduled"


def test_CoordinatorHeartbeatTickWritesWhileStillOwner(monkeypatch):
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

    calls = []

    def fakeWrite(self, mapper, projectId, protocolId, coordinatorRunId):
        calls.append((mapper, projectId, protocolId, coordinatorRunId))
        return True

    monkeypatch.setattr(
        RuntimeProtocolStatusSyncService, "writeCoordinatorHeartbeat", fakeWrite,
    )

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = "run-1"

    assert worker._coordinatorHeartbeatTick() is True
    assert calls == [(worker.mapper, 1, 30, "run-1")]


def test_CoordinatorHeartbeatTickStopsLoopWhenSuperseded(monkeypatch):
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

    monkeypatch.setattr(
        RuntimeProtocolStatusSyncService,
        "writeCoordinatorHeartbeat",
        lambda self, **kwargs: False,
    )

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = "old-run"

    assert worker._coordinatorHeartbeatTick() is False


def test_CoordinatorHeartbeatTickKeepsGoingOnTransientError(monkeypatch):
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

    def boom(self, **kwargs):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(
        RuntimeProtocolStatusSyncService, "writeCoordinatorHeartbeat", boom,
    )

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = "run-1"

    # A transient write error must not end the heartbeat -- the next tick
    # gets another chance rather than presuming ourselves dead.
    assert worker._coordinatorHeartbeatTick() is True


def test_StartCoordinatorHeartbeatNoOpsWithoutCoordinatorRunId():
    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = None

    worker._startCoordinatorHeartbeat()

    assert worker._heartbeatThread is None


def test_StartCoordinatorHeartbeatNoOpsWithoutMapper():
    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = None
    worker.coordinatorRunId = "run-1"

    worker._startCoordinatorHeartbeat()

    assert worker._heartbeatThread is None


def test_CoordinatorHeartbeatThreadStopsPromptlyOnRequest(monkeypatch):
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

    # The stop event fires before the first interval elapses (the default
    # floor is 15s), so the loop body must never actually run here. This
    # only proves the thread lifecycle itself (start -> stop -> join)
    # works and doesn't hang -- tick behavior is covered above.
    monkeypatch.setattr(
        RuntimeProtocolStatusSyncService,
        "writeCoordinatorHeartbeat",
        lambda self, **kwargs: pytest.fail("must not run before the first interval elapses"),
    )

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = "run-1"

    worker._startCoordinatorHeartbeat()
    assert worker._heartbeatThread is not None
    thread = worker._heartbeatThread

    worker._stopCoordinatorHeartbeat()

    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert worker._heartbeatStopEvent is None
    assert worker._heartbeatThread is None

def test_FailedQueuedProtocolExecutionCancelsQueueJobAfterWorkerCleanup():
    events = []

    class QueueProtocolStub:
        def useQueueForProtocol(self):
            return True

        def getStatus(self):
            return "failed"

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
    )
    worker.protocol = QueueProtocolStub()
    worker.mapper = object()

    worker.cleanupStaleCompatibilitySqliteSnapshots = (
        lambda: events.append("cleanup-stale")
    )
    worker.load = lambda: events.append("load")
    worker.getStoredCoordinatorRunId = lambda: ""
    worker.waitUntilReady = lambda: events.append("wait")
    worker.execute = lambda: events.append("execute") or 1
    worker.close = lambda: events.append("close")
    worker.cleanupCompatibilitySqliteSnapshots = (
        lambda: events.append("cleanup")
    )

    # New lifecycle hook under test. It must run after the worker
    # has closed its normal resources because cancelling the scheduler
    # job may terminate the current queued worker immediately.
    worker.cancelFailedQueuedProtocolExecution = (
        lambda: events.append("cancel")
    )

    result = worker.run(execute=True)

    assert result == 1
    assert events == [
        "cleanup-stale",
        "load",
        "wait",
        "execute",
        "close",
        "cleanup",
        "cancel",
    ]

def test_FailedQueuedProtocolVerifiesOwnershipBeforeClosingDatabase(
        monkeypatch,
):
    from app.backend.runtime.protocol_status_sync_service import (
        RuntimeProtocolStatusSyncService,
    )
    from app.backend.runtime.protocol_stop_service import (
        RuntimeProtocolStopService,
    )

    events = []
    databaseState = {
        "closed": False,
    }

    class QueueProtocolStub:
        def useQueueForProtocol(self):
            return True

        def getStatus(self):
            return "failed"

    class MapperStub:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            if databaseState["closed"]:
                events.append(
                    "ownership-lookup-after-close"
                )
                raise RuntimeError(
                    "PostgreSQL database is closed"
                )

            events.append(
                "ownership-lookup-open"
            )

            return {
                "id": 71,
                "projectId": projectId,
                "protocolId": str(
                    protocolId
                ),
                "params": {
                    RuntimeProtocolStatusSyncService.RUNTIME_METADATA_KEY: {
                        "coordinatorRunId": "run-1",
                    },
                },
            }

    def cancelQueueJobs(
            self,
            protocol,
    ):
        events.append(
            "cancel"
        )
        return [{
            "jobId": "12345",
        }]

    monkeypatch.setattr(
        RuntimeProtocolStopService,
        "_cancelQueueJobs",
        cancelQueueJobs,
    )

    worker = RuntimePostgresqlProtocolWorker(
        projectId=1,
        protocolId=30,
        coordinatorRunId="run-1",
    )

    worker.protocol = QueueProtocolStub()
    worker.mapper = MapperStub()

    worker.cleanupStaleCompatibilitySqliteSnapshots = (
        lambda: events.append(
            "cleanup-stale"
        )
    )

    worker.load = lambda: events.append(
        "load"
    )

    worker.waitUntilReady = (
        lambda: events.append(
            "wait"
        )
    )

    worker.execute = (
        lambda:
        events.append(
            "execute"
        )
        or 1
    )

    def close():
        events.append(
            "close"
        )
        databaseState[
            "closed"
        ] = True

    worker.close = close

    worker.cleanupCompatibilitySqliteSnapshots = (
        lambda: events.append(
            "cleanup"
        )
    )

    result = worker.run(
        execute=True
    )

    assert result == 1

    ownershipLookupsBeforeClose = [
        index
        for index, event
        in enumerate(events)
        if event
        == "ownership-lookup-open"
    ]

    assert len(
        ownershipLookupsBeforeClose
    ) >= 2

    executeIndex = events.index(
        "execute"
    )

    closeIndex = events.index(
        "close"
    )

    cancellationOwnershipIndex = (
        ownershipLookupsBeforeClose[-1]
    )

    assert (
        executeIndex
        <
        cancellationOwnershipIndex
        <
        closeIndex
    )

    assert (
        "ownership-lookup-after-close"
        not in events
    )

    cleanupIndex = events.index(
        "cleanup"
    )

    cancelIndex = events.index(
        "cancel"
    )

    assert (
        closeIndex
        <
        cleanupIndex
        <
        cancelIndex
    )


def _slotWorker(monkeypatch, limit, slotUsages, worksInStreaming=False, parentStatuses=(), dataStreaming=None):
    """A worker whose user has `limit` run slots, and what it records while it waits."""
    recorded = []
    sleepCalls = []

    class MapperStub:
        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            return {"status": "launched",
                    "params": {"_scipionWebRuntime": {"launchedByUserId": 7, "executionId": "execution-9"}}}

        @contextmanager
        def protocolExecutionUserLock(self, userId):
            yield

        def getRunningExecutionSlotUsageForUser(self, userId, executionId):
            return next(slotUsages)

        def setProtocolRuntimeValue(self, projectId, protocolId, key, value):
            recorded.append((key, value))

    class BooleanStub:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class ProtocolStub:
        status = "launched"

        def getStatus(self):
            return self.status

        def setStatus(self, status):
            self.status = status

        def worksInStreaming(self):
            return worksInStreaming

    class SettingsServiceStub:
        def getRuntimeInstanceSettings(self, mapper, currentUser):
            return {"maxConcurrentRunsPerUser": limit}

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=31)
    worker.mapper = MapperStub()
    worker.protocol = ProtocolStub()
    if dataStreaming is not None:
        worker.protocol.dataStreaming = BooleanStub(dataStreaming)
    worker.storeProtocol = lambda: None
    worker.loadParentStatuses = lambda: [{"status": status} for status in parentStatuses]
    monkeypatch.setattr(postgresqlProtocolWorkerModule, "SettingsService", SettingsServiceStub)
    monkeypatch.setenv("SCIPION_POSTGRESQL_EXECUTION_SLOT_POLL_SECONDS", "0.1")
    monkeypatch.setattr(postgresqlProtocolWorkerModule.time, "sleep", sleepCalls.append)
    return worker, recorded, sleepCalls


def test_WithNoLimitAProtocolRunsAtOnceWithoutCountingTheOthers(monkeypatch):
    def noCount():
        raise AssertionError("the running protocols are not counted when there is no limit")
        yield

    worker, recorded, sleepCalls = _slotWorker(monkeypatch, 0, noCount())

    assert worker.waitForUserExecutionSlot() is True
    assert worker.protocol.getStatus() == "running" and sleepCalls == []
    assert recorded == [("slotExempt", True)]


def test_AStreamingRunFedByARunningParentNeverWaitsForASlot(monkeypatch):
    worker, recorded, sleepCalls = _slotWorker(
        monkeypatch, 4, iter([{"count": 4, "executionRunning": False}]),
        worksInStreaming=True, parentStatuses=("finished", "running"))

    assert worker.runsInStreaming()
    assert worker.waitForUserExecutionSlot() is True
    assert sleepCalls == [] and recorded == [("slotExempt", True)]


def test_AnImportWatchingItsFolderIsAStreamingRun(monkeypatch):
    worker, recorded, sleepCalls = _slotWorker(monkeypatch, 4, iter([]), worksInStreaming=True, dataStreaming=True)

    assert worker.runsInStreaming()


def test_AStreamingProtocolOnFinishedInputsTakesASlotAndSaysWhyItWaits(monkeypatch):
    # MotionCor on an import that already ended runs like any other protocol
    worker, recorded, sleepCalls = _slotWorker(
        monkeypatch, 4, iter([{"count": 4, "executionRunning": False}, {"count": 3, "executionRunning": False}]),
        worksInStreaming=True, parentStatuses=("finished",))

    assert not worker.runsInStreaming()
    assert worker.waitForUserExecutionSlot() is True
    assert sleepCalls == [0.1]
    assert recorded == [("slotExempt", False), ("waitingForSlot", {"inUse": 4, "limit": 4}),
                        ("waitingForSlot", None)]


def _snapshotWorker(parentStatus, outputExists=True):
    """A subset made from a viewer's selection (ProtUserSubSet) whose input's protocol is in parentStatus."""
    worker = buildWorker(streaming=False, parentStatus=parentStatus, outputExists=outputExists, validationErrors=[])
    stub = worker.protocol
    worker.protocol = type("ProtUserSubSet", (type(stub),), {})(streaming=False, inputConditions={"inputSet": True})
    return worker


def test_ASubsetRunsAtOnceWhileItsInputsProtocolStillRuns():
    readiness = _snapshotWorker("running").getReadinessState()

    assert readiness["pendingParents"] == [] and readiness["missingInputs"] == []


def test_ASubsetStillWaitsForItsInputToExistAndItsProtocolToStart():
    assert [item["reason"] for item in _snapshotWorker("scheduled").getReadinessState()["pendingParents"]] \
        == ["streaming_input_parent_not_started"]
    assert _snapshotWorker("running", outputExists=False).getReadinessState()["missingInputs"]


def test_OtherNonStreamingProtocolsStillWaitForTheirInputsProtocolToFinish():
    readiness = buildWorker(streaming=False, parentStatus="running", validationErrors=[]).getReadinessState()

    assert [item["reason"] for item in readiness["pendingParents"]] == ["input_parent_not_finished"]


def test_ARunRecordKeepsTheHeartbeatGoingWithoutACoordinator():
    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()
    worker.coordinatorRunId = None
    worker._runRecord = object()

    worker._startCoordinatorHeartbeat()
    thread = worker._heartbeatThread
    assert thread is not None

    worker._stopCoordinatorHeartbeat()
    thread.join(timeout=2.0)
    assert not thread.is_alive()


def test_TheRunRecordIsClosedWithTheProtocolsStatus():
    ended = []

    class Record:
        def end(self, status):
            ended.append(status)

    class ProtocolStub:
        def getStatus(self):
            return "finished"

    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.protocol = ProtocolStub()
    worker._runRecord = Record()

    worker._endRunRecord(raised=False)
    worker._endRunRecord(raised=False)

    assert ended == ["finished"] and worker._runRecord is None


def test_WithoutADatabaseNoRunIsRecorded():
    worker = RuntimePostgresqlProtocolWorker(projectId=1, protocolId=30)
    worker.mapper = object()

    worker._startRunRecord()

    assert worker._runRecord is None


def test_HiddenInputsAreAlwaysRestored():
    """Runs made by viewers may set inputs in hidden params (condition False): the worker restores them."""
    from pyworkflow.protocol import Protocol
    from pyworkflow.protocol.params import Form, PointerParam

    protocol = Protocol.__new__(Protocol)
    form = Form(protocol)
    form.addSection(label="Input")
    form.addHidden("inputObj", PointerParam, pointerClass="EMObject")
    form.addParam("shownInput", PointerParam, pointerClass="EMObject", condition="useIt")
    protocol.getParam = form.getParam
    protocol.evalParamCondition = lambda name: False

    worker = RuntimePostgresqlProtocolWorker(projectId=7, protocolId=31)
    worker.protocol = protocol
    active, inactive = worker.partitionInputRefsByCondition([{"inputName": "inputObj"}, {"inputName": "shownInput"}])
    assert [ref["inputName"] for ref in active] == ["inputObj"]
    assert [ref["inputName"] for ref in inactive] == ["shownInput"]
