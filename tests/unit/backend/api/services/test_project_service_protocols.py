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
import importlib
import inspect
import json

import pytest
from fastapi import HTTPException
from pyworkflow.object import Object as ScipionObject
from pyworkflow.protocol.params import (
    MultiPointerParam,
    PointerParam,
    RelationParam,
)
from pyworkflow.object import Integer, Object, Pointer
from app.backend.runtime.protocol_status_sync_service import (
    RuntimeProtocolStatusSyncService,
)
from app.backend.runtime.protocol_launch_service import (
    RuntimeProtocolLaunchService,
)
from app.backend.runtime.protocol_save_service import (
    RuntimeProtocolSaveService,
)


class FakeValueHolder:
    # fakeValueHolder
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeBaseParam:
    # fakeBaseParam
    def __init__(self, label="Param", choices=None, validationErrors=None, allowsNull=True, condition=None):
        self.label = FakeValueHolder(label)
        self.choices = choices or []
        self.validationErrors = validationErrors or []
        self.allowsNull = FakeValueHolder(allowsNull)
        self.condition = FakeValueHolder(condition)
        self.value = None

    def set(self, value):
        self.value = value

    def get(self):
        return self.value

    def validate(self, value):
        return list(self.validationErrors)


class FakeEnumParam(FakeBaseParam):
    pass


class FakeIntParam(FakeBaseParam):
    pass


class FakeFloatParam(FakeBaseParam):
    pass


class FakeBooleanParam(FakeBaseParam):
    pass


class FakeStringParam(FakeBaseParam):
    pass


class FakeCsvList(FakeBaseParam):
    pass


class FakePointerParam(FakeBaseParam):
    def __init__(self, label="Pointer", choices=None, validationErrors=None, allowsNull=True, condition=None):
        super().__init__(
            label=label,
            choices=choices,
            validationErrors=validationErrors,
            allowsNull=allowsNull,
            condition=condition,
        )
        self.default = FakeValueHolder(None)


class FakeMultiPointerParam(FakeBaseParam):
    pass


class FakeRelationParam(FakeBaseParam):
    pass


def fakeCastProtocolParamValue(param, value):
    if isinstance(param, FakeIntParam):
        return int(value)

    return value


def patchRuntimeParamCasting(monkeypatch):
    protocolSaveServiceModule = importlib.import_module(
        "app.backend.runtime.protocol_save_service"
    )
    monkeypatch.setattr(
        protocolSaveServiceModule,
        "castProtocolParamValue",
        fakeCastProtocolParamValue,
    )


def patchRuntimePointerTypes(monkeypatch):
    protocolSaveServiceModule = importlib.import_module(
        "app.backend.runtime.protocol_save_service"
    )

    monkeypatch.setattr(
        protocolSaveServiceModule,
        "PointerParam",
        FakePointerParam,
    )
    monkeypatch.setattr(
        protocolSaveServiceModule,
        "MultiPointerParam",
        FakeMultiPointerParam,
    )
    monkeypatch.setattr(
        protocolSaveServiceModule,
        "RelationParam",
        FakeRelationParam,
    )
    monkeypatch.setattr(
        protocolSaveServiceModule,
        "Pointer",
        FakePointer,
    )
    monkeypatch.setattr(
        protocolSaveServiceModule,
        "PointerList",
        FakePointerList,
    )


def patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
):
    syncCalls = []

    def fakeSyncPostgresqlRuntimeInputsAndDependencies(
            **kwargs,
    ):
        syncCalls.append(kwargs)

        protocol = kwargs["protocol"]

        return {
            "protocolId": str(
                protocol.getObjId()
            ),
            "inputs": 0,
            "dependencies": 0,
        }

    monkeypatch.setattr(
        service,
        "syncPostgresqlRuntimeProtocolInputsAndDependencies",
        fakeSyncPostgresqlRuntimeInputsAndDependencies,
    )

    return syncCalls


def patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
):
    patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
    )
    monkeypatch.setattr(
        service,
        "_preparePostgresqlRuntimePointerOutputsForLaunch",
        lambda **kwargs: {
            "prepared": 0,
            "items": [],
            "errors": [],
            "skipped": False,
        },
    )

    monkeypatch.setattr(
        service,
        "syncPostgresqlRuntimeProtocol",
        lambda **kwargs: {
            "protocols": 1,
            "dependencies": 0,
            "postgresqlRuntimeSync": True,
        },
    )

    monkeypatch.setattr(
        RuntimeProtocolStatusSyncService,
        "getStoredElapsedTimeSeconds",
        lambda self, **kwargs: 0.0,
    )

    monkeypatch.setattr(
        mapper,
        "getProjectProtocolByProtocolId",
        lambda projectId, protocolId: {
            "id": 500,
            "projectId": projectId,
            "protocolId": str(protocolId),
            "status": "scheduled",
            "params": {},
        },
        raising=False,
    )
    def fakeLaunchProtocol(protocol):
        if protocol not in service.currentProject.storedProtocols:
            service.currentProject.storedProtocols.append(protocol)

        service.currentProject.launchedProtocols.append(protocol)

    def fakeScheduleProtocol(protocol):
        if protocol not in service.currentProject.storedProtocols:
            service.currentProject.storedProtocols.append(protocol)

        service.currentProject.scheduledProtocols.append(protocol)

    monkeypatch.setattr(
        service.currentProject,
        "launchProtocol",
        fakeLaunchProtocol,
    )
    monkeypatch.setattr(
        service.currentProject,
        "scheduleProtocol",
        fakeScheduleProtocol,
    )


class FakePointerAttribute:
    def __init__(self):
        self.extended = None

    def setExtended(self, extended):
        self.extended = extended


class FakePointerList(list):
    def isEmpty(self):
        return len(self) == 0


class FakePointer:
    def __init__(self, protocol, extended=None):
        self.protocol = protocol
        self.extended = extended

class FakeProtocol:
    # fakeProtocol
    def __init__(self, objId=None, className="ProtClass", useQueueFlag=False, validateErrors=None):
        self._objId = objId
        self._className = className
        self._params = {}
        self._useQueueFlag = useQueueFlag
        self._validateErrors = validateErrors or []
        self._label = None
        self.attributeValues = {}
        self.queueParams = None

        self._objComment = FakeValueHolder("")
        self._useQueue = FakeValueHolder(False)
        self._prerequisites = FakeValueHolder([])
        self.gpuList = FakeValueHolder("")
        self.numberOfThreads = FakeValueHolder(1)
        self.runMode = FakeValueHolder(None)
        self.runName = FakeValueHolder("")

    def addParam(self, name, param):
        self._params[name] = param

    def getParam(self, name):
        return self._params.get(name)

    def getPlugin(self):
        return None

    def getClassName(self):
        return self._className

    def setAttributeValue(self, name, value):
        self.attributeValues[name] = value

    def setObjLabel(self, value):
        self._label = value

    def hasObjId(self):
        return self._objId is not None

    def getObjId(self):
        return self._objId

    def setObjId(self, value):
        self._objId = value

    def useQueue(self):
        return self._useQueueFlag

    def setQueueParams(self, queueParams):
        self.queueParams = queueParams

    def _validate(self):
        return list(self._validateErrors)


class FakeDomain:
    # fakeDomain
    def __init__(self, protocolsMap):
        self.protocolsMap = protocolsMap

    def getProtocols(self):
        return self.protocolsMap


class FakeCurrentProject:
    # fakeCurrentProject
    def __init__(self):
        self.protocols = {}
        self.protocolFactories = {}
        self.setupProtocols = []
        self.storedProtocols = []
        self.launchedProtocols = []
        self.scheduledProtocols = []

    def getDomain(self):
        return FakeDomain(self.protocolFactories)

    def newProtocol(self, protClass):
        protocol = protClass()
        return protocol

    def getProtocol(self, protocolId):
        return self.protocols[int(protocolId)]

    def _fixProtParamsConfiguration(self, protocol):
        self.fixedProtocolParams = getattr(self, "fixedProtocolParams", [])
        self.fixedProtocolParams.append(protocol)

    def _storeProtocol(self, protocol):
        self.storedProtocols.append(protocol)

    def _setupProtocol(self, protocol):
        if not protocol.hasObjId():
            protocol.setObjId(999)
        self.setupProtocols.append(protocol)

    def launchProtocol(self, protocol):
        self.launchedProtocols.append(protocol)

    def scheduleProtocol(self, protocol):
        self.scheduledProtocols.append(protocol)


class FakeDb:
    def __init__(self):
        self.runtimeProtocolIdByDbId = {}
        self.fetchOneCalls = []

    def fetchOne(self, query, params):
        self.fetchOneCalls.append({
            "query": query,
            "params": params,
        })

        if len(params) != 2:
            return None

        projectId, protocolIdCandidate = params
        queryText = " ".join(str(query).split())

        if "FROM protocols" not in queryText:
            return None

        if "AND id = %s" in queryText:
            try:
                protocolDbId = int(protocolIdCandidate)
            except (TypeError, ValueError):
                return None

            runtimeProtocolId = self.runtimeProtocolIdByDbId.get(
                protocolDbId
            )

            if runtimeProtocolId is None:
                return None

            return {
                "id": protocolDbId,
                "protocolId": str(runtimeProtocolId),
            }

        if 'AND "protocolId" = %s' in queryText:
            runtimeProtocolIdText = str(protocolIdCandidate)

            for protocolDbId, runtimeProtocolId in (
                    self.runtimeProtocolIdByDbId.items()
            ):
                if str(runtimeProtocolId) == runtimeProtocolIdText:
                    return {
                        "id": int(protocolDbId),
                        "protocolId": runtimeProtocolIdText,
                    }

        return None


class FakeMapper:
    # fakeMapper
    def __init__(self):
        self.db = FakeDb()
        self.dbProtocolsByProtocolId = {}
        self.savedProtocolContexts = []
        self.deleteProtocolCalls = []
        self.touchProjectCalls = []

    def getProtocolByProtocolId(self, protocolId, projectId):
        return self.dbProtocolsByProtocolId.get((protocolId, projectId))

    def saveProtocol(self, protocolContext):
        self.savedProtocolContexts.append(protocolContext)

    def deleteProtocol(self, projectId, protocolList):
        self.deleteProtocolCalls.append(
            {
                "projectId": projectId,
                "protocolList": protocolList,
            }
        )

    def touchProject(self, projectId):
        self.touchProjectCalls.append(
            int(projectId)
        )

        return True


@pytest.fixture
def projectServiceModule(authTestEnv):
    # projectServiceModule
    return importlib.import_module("app.backend.api.services.project_service")


@pytest.fixture
def service(projectServiceModule):
    # service
    instance = object.__new__(projectServiceModule.ProjectService)
    instance.currentProject = FakeCurrentProject()
    instance.tomoList = {}
    instance._buildProtocolContext = lambda projectId, protocol, mapper=None: {
        "projectId": projectId,
        "protocolId": protocol.getObjId(),
        "protocolClassName": getattr(protocol, "_className", "ProtClass"),
        "params": {},
    }
    instance._syncLegacyProjectGraphToPostgresql = (
        lambda mapper, projectId, refresh=False, checkPid=False: {
            "protocols": 0,
            "dependencies": 0,
        }
    )
    return instance


@pytest.fixture
def mapper():
    # mapper
    return FakeMapper()


def assertSuccessEnvelope(result):
    assert result["status"] == 0
    assert result["errors"] == []


def test_SyncPostgresqlRuntimeProtocolDoesNotReadLegacyRunDb(
        projectServiceModule,
        monkeypatch,
):
    class FakeProtocol:
        def getObjId(self):
            return 12

        def getStatus(self):
            return "finished"

    class FakeMapper:
        def __init__(self):
            self.savedContexts = []
            self.touchProjectCalls = []

        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            return {"id": 71, "status": "finished", "params": {}}

        def saveProtocol(self, protocolContext):
            self.savedContexts.append(protocolContext)
            return 71

        def touchProject(self, projectId):
            self.touchProjectCalls.append(
                int(projectId)
            )

            return True

    class FakeStepPersistenceService:
        def buildProtocolStepsForPostgresql(self, protocol):
            return []

    class FakeOutputPersistenceService:
        def shouldSyncProtocolOutputs(self, protocol):
            return False

        def countRuntimeOutputKinds(self, outputs):
            return {}

    def failLegacyLoad(*args, **kwargs):
        raise AssertionError("Regular PostgreSQL runtime sync must not read run.db")

    protocol = FakeProtocol()
    mapper = FakeMapper()
    service = object.__new__(projectServiceModule.ProjectService)
    service.currentProject = object()
    service._resolveScipionProtocolId = lambda mapper, projectId, protocolId: int(protocolId)
    service._getScipionProtocolByRuntimeId = lambda protocolId: protocol
    service._buildProtocolContext = (
        lambda projectId,
               protocol,
               mapper,
               protocolStatusOverride=None: {
            "projectId": projectId,
            "values": {},
            "info": {
                "protocolId": protocol.getObjId(),
                "status": (
                    protocolStatusOverride
                    if protocolStatusOverride not in (
                        None,
                        "",
                    )
                    else protocol.getStatus()
                ),
            },
        }
    )

    monkeypatch.setattr(projectServiceModule.LegacyRuntimeProtocolLoaderService, "loadProtocolFromRuntimeDb", failLegacyLoad)
    monkeypatch.setattr(projectServiceModule, "RuntimeProtocolStepPersistenceService", FakeStepPersistenceService)
    monkeypatch.setattr(projectServiceModule, "RuntimeProtocolOutputPersistenceService", FakeOutputPersistenceService)
    monkeypatch.setattr(projectServiceModule.logger, "isEnabledFor", lambda level: False)

    result = service.syncPostgresqlRuntimeProtocol(mapper=mapper, projectId=3, protocolId=12, protocol=protocol, registerOutputs=False, syncRelations=False)

    assert result["protocolId"] == "12"
    assert result["protocolStatus"] == "finished"
    assert len(mapper.savedContexts) == 1
    assert mapper.touchProjectCalls == []


def test_SyncPostgresqlRuntimeProtocolTouchesProjectWhenStatusChanges(
        projectServiceModule,
        monkeypatch,
):
    class FakeProtocol:
        def getObjId(self):
            return 12

        def getStatus(self):
            return "finished"

    class FakeMapper:
        def __init__(self):
            self.touchProjectCalls = []

        def getProjectProtocolByProtocolId(self, projectId, protocolId):
            return {
                "id": 71,
                "status": "running",
                "params": {},
            }

        def saveProtocol(self, protocolContext):
            return 71

        def touchProject(self, projectId):
            self.touchProjectCalls.append(
                int(projectId)
            )

            return True

    class FakeStepPersistenceService:
        def buildProtocolStepsForPostgresql(self, protocol):
            return []

    class FakeOutputPersistenceService:
        def shouldSyncProtocolOutputs(self, protocol):
            return False

        def countRuntimeOutputKinds(self, outputs):
            return {}

    protocol = FakeProtocol()
    mapper = FakeMapper()

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    service.currentProject = object()

    service._resolveScipionProtocolId = (
        lambda mapper, projectId, protocolId:
        int(protocolId)
    )

    service._getScipionProtocolByRuntimeId = (
        lambda protocolId:
        protocol
    )

    service._buildProtocolContext = (
        lambda projectId,
               protocol,
               mapper,
               protocolStatusOverride=None: {
            "projectId": projectId,
            "values": {},
            "info": {
                "protocolId": protocol.getObjId(),
                "status": protocolStatusOverride,
            },
        }
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolStepPersistenceService",
        FakeStepPersistenceService,
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolOutputPersistenceService",
        FakeOutputPersistenceService,
    )

    result = service.syncPostgresqlRuntimeProtocol(
        mapper=mapper,
        projectId=3,
        protocolId=12,
        protocol=protocol,
        registerOutputs=False,
        syncRelations=False,
    )

    assert result["protocolStatus"] == "finished"
    assert mapper.touchProjectCalls == [3]


def test_GetParentProtocolForPointerUsesPostgresqlRuntimeOnly(projectServiceModule):
    expectedParentProtocol = object()
    loadedProtocolIds = []

    service = object.__new__(projectServiceModule.ProjectService)
    service._resolveScipionProtocolId = lambda **kwargs: (_ for _ in ()).throw(
        AssertionError("Pointer IDs must not use the dual resolver")
    )
    service._getScipionProtocolByRuntimeId = lambda protocolId: loadedProtocolIds.append(int(protocolId)) or expectedParentProtocol

    parentProtocolId, parentProtocol = service._getParentProtocolForPointer(
        mapper=object(),
        projectId=344,
        parentId="40",
    )

    assert parentProtocolId == 40
    assert parentProtocol is expectedParentProtocol
    assert loadedProtocolIds == [40]


def test_ClearChildInputRefObjectIdsUsesStrictScipionProtocolIdentity(
        projectServiceModule,
        monkeypatch,
):
    class ProtocolStub:
        def getObjId(self):
            return 31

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

    clearCalls = []

    class GraphRepositoryStub:
        def clearInputRefObjectIdsForParentProtocolDbIds(self, **kwargs):
            clearCalls.append(kwargs)

            return {
                "updated": 0,
            }

    monkeypatch.setattr(
        projectServiceModule,
        "ProtocolGraphRepository",
        GraphRepositoryStub,
    )

    mapper = IdentityMapperStub()
    service = object.__new__(projectServiceModule.ProjectService)

    result = service._clearPostgresqlChildInputRefObjectIdsForOutputProtocols(
        mapper=mapper,
        projectId=7,
        protocols=[
            ProtocolStub(),
        ],
    )

    assert result == {
        "updated": 0,
    }

    assert mapper.scipionLookups == [{
        "projectId": 7,
        "protocolId": "31",
    }]

    assert mapper.dbLookups == []

    assert clearCalls == [{
        "mapper": mapper,
        "projectId": 7,
        "parentProtocolDbIds": [],
    }]


def test_ResolvePostgresqlRuntimeInputObjectCachesGenericDetachedInput(
        projectServiceModule,
):
    genericInput = ScipionObject()
    calls = []

    class RuntimeMapperStub:
        def selectRuntimeInputObjectById(
                self,
                runtimeObjectId,
                runtimeObjectResolver=None,
        ):
            calls.append({
                "runtimeObjectId": runtimeObjectId,
                "runtimeObjectResolver": runtimeObjectResolver,
            })

            genericInput._postgresqlRuntimeObjectResolver = runtimeObjectResolver

            return genericInput

    runtimeMapper = RuntimeMapperStub()

    class CurrentProjectStub:
        def getPostgresqlRuntimeMapper(self):
            return runtimeMapper

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    service.currentProject = CurrentProjectStub()
    service._postgresqlLaunchInputSetsByRuntimeObjectId = {}
    service._postgresqlLaunchInputObjectsByRuntimeObjectId = {}
    service._postgresqlLaunchInputObjectIdsResolving = set()

    firstResult = service._resolvePostgresqlRuntimeInputObject(
        700
    )

    secondResult = service._resolvePostgresqlRuntimeInputObject(
        700
    )

    assert firstResult is genericInput
    assert secondResult is genericInput

    assert len(calls) == 1
    assert calls[0]["runtimeObjectId"] == 700
    assert callable(
        calls[0]["runtimeObjectResolver"]
    )

    assert service._postgresqlLaunchInputObjectsByRuntimeObjectId == {
        700: genericInput,
    }
    assert genericInput._postgresqlRuntimeObjectResolver is calls[0]["runtimeObjectResolver"]

    service._releasePostgresqlRuntimeLaunchInputs()

    assert "_postgresqlRuntimeObjectResolver" not in genericInput.__dict__
    assert service._postgresqlLaunchInputObjectsByRuntimeObjectId == {}
    assert service._postgresqlLaunchInputSetsByRuntimeObjectId == {}
    assert service._postgresqlLaunchInputObjectIdsResolving == set()


def test_BuildMissingOutputSyncItemsClassifiesMissingOutputs(service):
    declaredOutputs = [
        {
            "outputName": "persistedOutput",
            "outputClassName": "SetOfParticles",
        },
        {
            "outputName": "skippedOutput",
            "outputClassName": "UnsupportedOutput",
        },
        {
            "outputName": "erroredOutput",
            "outputClassName": "SetOfBad",
        },
        {
            "outputName": "missingOutput",
            "outputClassName": "SetOfMissing",
        },
    ]
    persistedOutputs = [
        {
            "outputName": "persistedOutput",
            "outputClassName": "SetOfParticles",
        }
    ]
    skippedOutputs = [
        {
            "outputName": "skippedOutput",
            "outputClassName": "UnsupportedOutput",
            "reason": "unsupported_output_type",
        }
    ]
    outputErrors = [
        {
            "outputName": "erroredOutput",
            "outputClassName": "SetOfBad",
            "error": "broken output",
        }
    ]

    result = service._buildMissingOutputSyncItems(
        protocolId=10,
        declaredOutputs=declaredOutputs,
        persistedOutputs=persistedOutputs,
        skippedOutputs=skippedOutputs,
        outputErrors=outputErrors,
    )

    assert result == [
        {
            "protocolId": "10",
            "outputName": "skippedOutput",
            "outputClassName": "UnsupportedOutput",
            "reason": "unsupported_output_type",
        },
        {
            "protocolId": "10",
            "outputName": "erroredOutput",
            "outputClassName": "SetOfBad",
            "reason": "persistence_error",
            "error": "broken output",
        },
        {
            "protocolId": "10",
            "outputName": "missingOutput",
            "outputClassName": "SetOfMissing",
            "reason": "not_persisted",
        },
    ]


def test_RegisterOutputReturnsPersistenceReport(
    projectServiceModule,
    service,
    monkeypatch,
):
    class FakeDb:
        # fakeDb
        pass

    class FakeMapper:
        # fakeMapper
        def __init__(self):
            self.db = FakeDb()

    class FakeSetOutput(ScipionObject):
        # fakeSetOutput
        def getClassName(self):
            return "SetOfParticles"

    class FakeObjectOutput(ScipionObject):
        # fakeObjectOutput
        def getClassName(self):
            return "Volume"

    class FakeBadSetOutput:
        # fakeBadSetOutput
        def getClassName(self):
            return "SetOfBadThings"

    class FakeUnsupportedOutput:
        # fakeUnsupportedOutput
        pass

    class FakePluginObjectOutput(ScipionObject):
        def getClassName(self):
            return "CryoloModel"

        def __str__(self):
            return "CryoloModel(path=/tmp/model.h5)"

    class FakeProtocolWithOutputs:
        # fakeProtocolWithOutputs
        def getObjId(self):
            return 10

        def iterOutputAttributes(self):
            return [
                ("outputParticles", FakeSetOutput()),
                ("outputVolume", FakeObjectOutput()),
                ("badSet", FakeBadSetOutput()),
                ("emptyOutput", None),
                ("outputCryoloModel", FakePluginObjectOutput()),
                ("unsupportedOutput", FakeUnsupportedOutput()),
            ]

    class FakeScipionSetPostgresqlMapper:
        # fakeScipionSetPostgresqlMapper
        def __init__(self, db):
            self.db = db

        def storeSet(self, projectId, protocolDbId, outputName, scipionSet):
            if outputName == "badSet":
                raise RuntimeError("broken set output")

            return {
                "projectId": projectId,
                "protocolDbId": protocolDbId,
                "stored": True,
            }

    class FakeScipionObjectPostgresqlMapper:
        # fakeScipionObjectPostgresqlMapper
        def __init__(self, db):
            self.db = db

        def storeObjectTree(
            self,
            projectId,
            protocolDbId,
            outputName,
            scipionObj,
            registerType=True,
            includeNestedProperties=True,
            scipionObjectIdsByPath=None,
        ):
            assert registerType is True
            assert scipionObjectIdsByPath == {}

            return {
                "projectId": projectId,
                "protocolDbId": protocolDbId,
                "stored": True,
                "includeNestedProperties": includeNestedProperties,
            }

    mapperPackage = importlib.import_module("app.backend.mapper")

    monkeypatch.setattr(
        mapperPackage,
        "ScipionSetPostgresqlMapper",
        FakeScipionSetPostgresqlMapper,
    )
    monkeypatch.setattr(
        mapperPackage,
        "ScipionObjectPostgresqlMapper",
        FakeScipionObjectPostgresqlMapper,
    )
    outputPersistenceServiceClass = (
        projectServiceModule
        .RuntimeProtocolOutputPersistenceService
    )

    monkeypatch.setattr(
        outputPersistenceServiceClass,
        "resolveProtocolDbIdForOutputPersistence",
        lambda self, mapper, projectId, protocol: 500,
    )

    monkeypatch.setattr(
        outputPersistenceServiceClass,
        "_prepareOutputObjectIdsForPersistence",
        lambda self, **kwargs: {
            "_identitySnapshot": [],
        },
    )

    monkeypatch.setattr(
        outputPersistenceServiceClass,
        "_openRelativeSetMapperForPersistence",
        lambda self, **kwargs: False,
    )

    report = service.registerOutput(
        projectId=1,
        protocol=FakeProtocolWithOutputs(),
        mapper=FakeMapper(),
        returnReport=True,
    )

    assert report["declared"] == [
        {
            "outputName": "outputParticles",
            "outputClassName": "SetOfParticles",
        },
        {
            "outputName": "outputVolume",
            "outputClassName": "Volume",
        },
        {
            "outputName": "badSet",
            "outputClassName": "SetOfBadThings",
        },
        {
            "outputName": "emptyOutput",
            "outputClassName": "",
        },
        {
            "outputName": "outputCryoloModel",
            "outputClassName": "CryoloModel",
        },
        {
            "outputName": "unsupportedOutput",
            "outputClassName": "FakeUnsupportedOutput",
        },
    ]

    assert report["persisted"] == [
        {
            "projectId": 1,
            "protocolDbId": 500,
            "stored": True,
            "mapperKind": "flat_set",
            "outputName": "outputParticles",
            "outputClassName": "SetOfParticles",
        },
        {
            "projectId": 1,
            "protocolDbId": 500,
            "stored": True,
            "includeNestedProperties": True,
            "mapperKind": "tree",
            "outputName": "outputVolume",
            "outputClassName": "Volume",
        },
        {
            "projectId": 1,
            "protocolDbId": 500,
            "stored": True,
            "includeNestedProperties": True,
            "mapperKind": "tree",
            "outputName": "outputCryoloModel",
            "outputClassName": "CryoloModel",
        },
    ]

    assert report["skipped"] == [
        {
            "outputName": "emptyOutput",
            "outputClassName": "",
            "reason": "empty_output",
        },
        {
            "outputName": "unsupportedOutput",
            "outputClassName": "FakeUnsupportedOutput",
            "reason": "unsupported_output_type",
        },
    ]

    assert report["errors"] == [
        {
            "outputName": "badSet",
            "outputClassName": "SetOfBadThings",
            "error": "broken set output",
        }
    ]


def test_SyncLegacyProjectGraphToPostgresqlReportsOutputPersistence(
    projectServiceModule,
    service,
    monkeypatch,
):
    service._syncLegacyProjectGraphToPostgresql = (
        projectServiceModule.ProjectService._syncLegacyProjectGraphToPostgresql.__get__(
            service,
            projectServiceModule.ProjectService,
        )
    )

    class FakeProtocolNode:
        # fakeProtocolNode
        def __init__(self, protocol):
            self.run = protocol
            self._parents = []

    class FakeRunsGraph:
        # fakeRunsGraph
        def __init__(self, protocol):
            self._nodesDict = {
                "PROJECT": object(),
                "10": FakeProtocolNode(protocol),
            }

    class FakeCurrentProjectForSync:
        # fakeCurrentProjectForSync
        def __init__(self, protocol):
            self.protocol = protocol

        def getRunsGraph(self, refresh=False, checkPids=False):
            return FakeRunsGraph(self.protocol)

    class FakeProtocolForSync:
        # fakeProtocolForSync
        def getObjId(self):
            return 10

        def iterInputAttributes(self):
            return []

    class FakeSyncMapper:
        # fakeSyncMapper
        def __init__(self):
            self.savedProtocolContexts = []
            self.deletedProtocolIds = None
            self.savedEdges = None
            self.savedInputRefs = None

        def saveProtocol(self, protocolContext):
            self.savedProtocolContexts.append(protocolContext)
            return 500

        def deleteProjectProtocolsNotInProtocolIds(self, projectId, protocolIds):
            self.deletedProtocolIds = {
                "projectId": projectId,
                "protocolIds": protocolIds,
            }

        def replaceProjectProtocolDependencies(self, projectId, edges):
            self.savedEdges = {
                "projectId": projectId,
                "edges": edges,
            }
            return len(edges)

        def replaceProjectProtocolInputRefs(self, projectId, inputRefs):
            self.savedInputRefs = {
                "projectId": projectId,
                "inputRefs": inputRefs,
            }
            return len(inputRefs)

    protocol = FakeProtocolForSync()
    service.currentProject = FakeCurrentProjectForSync(protocol)

    monkeypatch.setattr(
        service,
        "_buildProtocolContext",
        lambda projectId, protocol, mapper=None: {
            "projectId": projectId,
            "protocolId": protocol.getObjId(),
        },
    )
    runtimeProjectGraphSyncServiceModule = (
        importlib.import_module(
            "app.backend.runtime.project_graph_sync_service"
        )
    )

    monkeypatch.setattr(
        runtimeProjectGraphSyncServiceModule
        .RuntimeProtocolOutputPersistenceService,
        "shouldSyncProtocolOutputs",
        lambda self, protocol: True,
    )

    monkeypatch.setattr(
        service,
        "registerOutput",
        lambda projectId, protocol, mapper, returnReport=False: {
            "declared": [
                {
                    "outputName": "outputParticles",
                    "outputClassName": "SetOfParticles",
                },
                {
                    "outputName": "outputVolume",
                    "outputClassName": "Volume",
                },
                {
                    "outputName": "unsupportedOutput",
                    "outputClassName": "UnsupportedOutput",
                },
                {
                    "outputName": "badOutput",
                    "outputClassName": "SetOfBad",
                },
                {
                    "outputName": "orphanOutput",
                    "outputClassName": "SetOfOrphan",
                },
            ],
            "persisted": [
                {
                    "mapperKind": "flat_set",
                    "outputName": "outputParticles",
                },
                {
                    "mapperKind": "tree",
                    "outputName": "outputVolume",
                },
            ],
            "skipped": [
                {
                    "outputName": "unsupportedOutput",
                    "outputClassName": "UnsupportedOutput",
                    "reason": "unsupported_output_type",
                }
            ],
            "errors": [
                {
                    "outputName": "badOutput",
                    "outputClassName": "SetOfBad",
                    "error": "boom",
                }
            ],
        },
    )

    mapper = FakeSyncMapper()

    result = service._syncLegacyProjectGraphToPostgresql(
        mapper=mapper,
        projectId=1,
        refresh=True,
        checkPid=True,
    )

    assert result["protocols"] == 1
    assert result["dependencies"] == 0
    assert result["inputRefs"] == 0

    assert result["steps"] == 0
    assert result["stepsProtocols"] == 0
    assert result["stepErrors"] == []

    assert result["outputsDeclared"] == 5
    assert result["outputs"] == 2
    assert result["outputsRemoved"] == 0
    assert result["removedOutputs"] == []
    assert result["outputsMissing"] == 3

    assert result["outputsByKind"] == {
        "flat_set": 1,
        "tree": 1,
    }

    assert result["objects"] == 2
    assert result["sets"] == 1
    assert result["setItems"] == 0

    assert result["outputMissing"] == [
        {
            "protocolId": "10",
            "outputName": "unsupportedOutput",
            "outputClassName": "UnsupportedOutput",
            "reason": "unsupported_output_type",
        },
        {
            "protocolId": "10",
            "outputName": "badOutput",
            "outputClassName": "SetOfBad",
            "reason": "persistence_error",
            "error": "boom",
        },
        {
            "protocolId": "10",
            "outputName": "orphanOutput",
            "outputClassName": "SetOfOrphan",
            "reason": "not_persisted",
        },
    ]

    assert result["outputErrors"] == [
        {
            "protocolId": "10",
            "outputName": "unsupportedOutput",
            "outputClassName": "UnsupportedOutput",
            "reason": "unsupported_output_type",
        },
        {
            "protocolId": "10",
            "outputName": "badOutput",
            "outputClassName": "SetOfBad",
            "error": "boom",
        },
    ]

    assert result["outputPreparationWarnings"] == []
    assert result["purgedProtocols"] == 0

    assert result["complete"] is False
    assert len(result["fatalErrors"]) == 5
    assert {
        error["kind"]
        for error in result["fatalErrors"]
    } == {
        "output",
    }

    assert result["relationsDeclared"] == 0
    assert result["relations"] == 0
    assert result["relationsStale"] == 0
    assert result["staleRelations"] == []
    assert result["relationMissing"] == []
    assert result["relationErrors"] == []

    assert mapper.savedProtocolContexts == [
        {
            "projectId": 1,
            "protocolId": 10,
        }
    ]


    assert mapper.deletedProtocolIds is None
    assert result["purgedProtocols"] == 0


def test_GetPostgresqlIntegratedAnalyzeContextUsesResolvedProtocolId(
    service,
    monkeypatch,
):
    readerCalls = []
    resolverCalls = []

    class FakeDb:
        pass

    class FakeMapper:
        def __init__(self):
            self.db = FakeDb()

    class FakePostgresqlIntegratedContextReader:
        def __init__(self, db, projectId, protocolId, outputName):
            readerCalls.append({
                "db": db,
                "projectId": projectId,
                "protocolId": protocolId,
                "outputName": outputName,
            })

        def getContext(self):
            return {
                "root": {
                    "projectId": 1,
                    "protocolId": 321,
                    "outputName": "outputTiltSeries",
                }
            }

    readerModule = importlib.import_module(
        "app.backend.viewers.postgresql_integrated_context_reader"
    )

    monkeypatch.setattr(
        readerModule,
        "PostgresqlIntegratedContextReader",
        FakePostgresqlIntegratedContextReader,
    )

    def fakeResolvePostgresqlReaderProtocolId(mapper, projectId, protocolId):
        resolverCalls.append({
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
        })
        return 321

    monkeypatch.setattr(
        service,
        "_resolvePostgresqlReaderProtocolId",
        fakeResolvePostgresqlReaderProtocolId,
    )

    mapper = FakeMapper()

    result = service._getPostgresqlIntegratedAnalyzeContextIfAvailable(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        outputName="outputTiltSeries",
    )

    assert result == {
        "root": {
            "projectId": 1,
            "protocolId": 321,
            "outputName": "outputTiltSeries",
        }
    }

    assert resolverCalls == [
        {
            "mapper": mapper,
            "projectId": 1,
            "protocolId": 10,
        }
    ]

    assert readerCalls == [
        {
            "db": mapper.db,
            "projectId": 1,
            "protocolId": 321,
            "outputName": "outputTiltSeries",
        }
    ]


def test_GetIntegratedAnalyzeContextRequiresPostgresqlWhenMapperIsPresent(
    service,
    monkeypatch,
):
    class FakeMapper:
        pass

    class RuntimeShouldNotBeUsed:
        def getProtocol(self, protocolId):
            raise AssertionError("Runtime fallback should not be used")

    service.currentProject = RuntimeShouldNotBeUsed()

    monkeypatch.setattr(
        service,
        "_getPostgresqlIntegratedAnalyzeContextIfAvailable",
        lambda mapper, projectId, protocolId, outputName: None,
    )

    with pytest.raises(HTTPException) as exc:
        service.getIntegratedAnalyzeContextService(
            mapper=FakeMapper(),
            projectId=1,
            protocolId=10,
            outputName="outputTiltSeries",
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == (
        "Integrated Analyze Context output is not available in PostgreSQL metadata: "
        "context_not_available"
    )


def test_GetIntegratedAnalyzeContextKeepsLegacyRuntimeFallbackWithoutMapper(
    service,
    monkeypatch,
):
    class FakeTiltSeriesOutput:
        def getClassName(self):
            return "SetOfTiltSeries"

        def getObjId(self):
            return 22

        def getSize(self):
            return 1

        def getTSIds(self):
            return ["TS_001"]

        def getSamplingRate(self):
            return 1.5

        def getDimensions(self):
            return (100, 100, 40)

        def iterItems(self):
            return iter([])

    class FakeProtocol:
        def __init__(self):
            self.outputTiltSeries = FakeTiltSeriesOutput()

        def iterInputAttributes(self):
            return []

        def iterOutputAttributes(self):
            return [("outputTiltSeries", self.outputTiltSeries)]

    class FakeCurrentProjectForIntegratedContext:
        def __init__(self):
            self.protocol = FakeProtocol()

        def getProtocol(self, protocolId):
            assert protocolId == 10
            return self.protocol

    service.currentProject = FakeCurrentProjectForIntegratedContext()

    monkeypatch.setattr(
        service,
        "_getPostgresqlIntegratedAnalyzeContextIfAvailable",
        lambda mapper, projectId, protocolId, outputName: None,
    )

    result = service.getIntegratedAnalyzeContextService(
        mapper=None,
        projectId=1,
        protocolId=10,
        outputName="outputTiltSeries",
    )

    assert result["root"] == {
        "projectId": 1,
        "protocolId": 10,
        "outputName": "outputTiltSeries",
        "outputClass": "SetOfTiltSeries",
    }

    assert result["links"]["tiltSeries"] == {
        "protocolId": 10,
        "outputName": "outputTiltSeries",
        "itemId": 22,
        "label": "outputTiltSeries",
        "status": "available",
    }

    assert result["summaries"]["tiltSeries"]["objectClass"] == "SetOfTiltSeries"
    assert result["summaries"]["tiltSeries"]["objectId"] == 22
    assert result["summaries"]["tiltSeries"]["size"] == 1


def test_CastParamValueSupportsEnumLookup(monkeypatch):
    protocolParamModule = importlib.import_module(
        "app.utils.protocol_param"
    )

    monkeypatch.setattr(
        protocolParamModule,
        "EnumParam",
        FakeEnumParam,
    )

    param = FakeEnumParam(
        choices=[
            "Continue",
            "Restart",
        ]
    )

    assert (
        protocolParamModule
        .castProtocolParamValue(
            param,
            "Restart",
        )
        == 1
    )
    assert (
        protocolParamModule
        .castProtocolParamValue(
            param,
            "restart",
        )
        == 1
    )
    assert (
        protocolParamModule
        .castProtocolParamValue(
            param,
            0,
        )
        == 0
    )


def test_CastParamValueSupportsPrimitiveTypes(monkeypatch):
    protocolParamModule = importlib.import_module(
        "app.utils.protocol_param"
    )

    paramTypes = {
        "IntParam": FakeIntParam,
        "FloatParam": FakeFloatParam,
        "BooleanParam": FakeBooleanParam,
        "StringParam": FakeStringParam,
        "EnumParam": FakeEnumParam,
        "CsvList": FakeCsvList,
    }

    for typeName, fakeType in paramTypes.items():
        monkeypatch.setattr(
            protocolParamModule,
            typeName,
            fakeType,
        )

    castValue = (
        protocolParamModule
        .castProtocolParamValue
    )

    assert castValue(FakeIntParam(), "7") == 7
    assert castValue(FakeFloatParam(), "3.5") == 3.5
    assert castValue(FakeBooleanParam(), "yes") is True
    assert castValue(FakeBooleanParam(), "no") is False
    assert castValue(FakeStringParam(), 123) == "123"
    assert castValue(FakeCsvList(), "item") == ["item"]


def test_SaveServiceHasNoLegacyRuntimePath():
    signature = inspect.signature(
        RuntimeProtocolSaveService.saveProtocol
    )
    classSource = inspect.getsource(
        RuntimeProtocolSaveService
    )

    assert "usesPostgresqlRuntimeCallback" not in signature.parameters
    assert "syncProjectProtocolsAndDependenciesCallback" not in signature.parameters
    assert "usingPostgresqlRuntime" not in classSource
    assert "_syncLegacyGraphAfterSaveIfNeeded" not in classSource
    assert "_persistProtocolInScipion" not in classSource
    assert "_persistProtocolInRuntime" in classSource


def test_FullProjectGraphSyncIsRestrictedToLegacyImport(
        projectServiceModule,
):
    projectServiceClass = projectServiceModule.ProjectService

    assert not hasattr(
        projectServiceClass,
        "syncProjectGraphAfterMutation",
    )
    assert not hasattr(
        projectServiceClass,
        "syncProjectProtocolsAndDependencies",
    )
    assert hasattr(
        projectServiceClass,
        "_syncLegacyProjectGraphToPostgresql",
    )

    legacySyncSource = inspect.getsource(
        projectServiceClass._syncLegacyProjectGraphToPostgresql
    )
    migrationSource = inspect.getsource(
        projectServiceClass._migrateImportedProjectToPostgresql
    )

    assert "syncLegacyProjectGraphToPostgresql" in legacySyncSource
    assert "_syncLegacyProjectGraphToPostgresql" in migrationSource
    assert "LegacyRuntimeProtocolLoaderService" in migrationSource
    assert "sqlite3.connect" in migrationSource


def test_SaveProtocolCreatesNewProtocolAndSyncsPostgresqlInputs(
        service,
        mapper,
        monkeypatch,
):
    patchRuntimeParamCasting(
        monkeypatch
    )

    syncCalls = patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
    )

    def failLegacyGraphSync(*args, **kwargs):
        raise AssertionError(
            "Save must not synchronize the legacy project graph"
        )

    monkeypatch.setattr(
        service,
       "_syncLegacyProjectGraphToPostgresql",
        failLegacyGraphSync,
    )

    def buildProtocol():
        protocol = FakeProtocol(
            objId=None,
            className="ProtClass",
        )
        protocol.addParam(
            "runName",
            FakeStringParam(
                label="Run name"
            ),
        )
        protocol.addParam(
            "iterations",
            FakeIntParam(
                label="Iterations"
            ),
        )

        return protocol

    service.currentProject.protocolFactories["ProtClass"] = buildProtocol

    params = {
        "runName": "My protocol",
        "iterations": "5",
        "_objComment": "comment",
    }

    protocol, errors = service.saveProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=None,
        protocolClassName="ProtClass",
        params=params,
    )

    assert errors == []
    assert protocol.getObjId() == 999
    assert protocol._label is None
    assert protocol.runName.get() == "My protocol"
    assert protocol.attributeValues["runName"] == "My protocol"
    assert protocol.attributeValues["iterations"] == 5
    assert protocol._objComment.get() == "comment"

    assert service.currentProject.setupProtocols == [
        protocol,
    ]

    assert len(syncCalls) == 1
    assert syncCalls[0]["mapper"] is mapper
    assert syncCalls[0]["projectId"] == 1
    assert syncCalls[0]["protocol"] is protocol
    assert syncCalls[0]["params"] is params


def test_SaveProtocolAggregatesValidationAndPointerErrors(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    patchRuntimeParamCasting(
        monkeypatch
    )

    syncCalls = patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
    )

    protocol = FakeProtocol(
        objId=10,
        className="ProtClass",
    )
    protocol.addParam(
        "iterations",
        FakeIntParam(
            label="Iterations",
            validationErrors=[
                "must be greater than zero",
            ],
        ),
    )

    service.currentProject.protocols[10] = protocol
    mapper.dbProtocolsByProtocolId[(10, 1)] = {
        "id": 500,
        "protocolId": 10,
    }

    monkeypatch.setattr(
        projectServiceModule.RuntimeProtocolSaveService,
        "applyPointerParamsToProtocol",
        lambda self, **kwargs: [
            "pointer error",
        ],
    )

    def failLegacyGraphSync(*args, **kwargs):
        raise AssertionError(
            "Save must not synchronize the legacy project graph"
        )

    monkeypatch.setattr(
        service,
       "_syncLegacyProjectGraphToPostgresql",
        failLegacyGraphSync,
    )

    params = {
        "iterations": "3",
    }

    savedProtocol, errors = service.saveProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        protocolClassName="ProtClass",
        params=params,
    )

    assert savedProtocol is protocol
    assert errors == [
        "**Iterations** must be greater than zero",
        "pointer error",
    ]

    assert service.currentProject.storedProtocols == [
        protocol,
    ]

    assert len(syncCalls) == 1
    assert syncCalls[0]["protocol"] is protocol
    assert syncCalls[0]["params"] is params


def test_SaveProtocolCanSkipParameterValidation(service, mapper, monkeypatch):
    patchRuntimeParamCasting(monkeypatch)
    syncCalls = patchPostgresqlSaveRuntime(monkeypatch, service)
    protocol = FakeProtocol(objId=10, className="ProtClass")
    protocol.addParam("iterations", FakeIntParam(label="Iterations", validationErrors=["must be greater than zero"]))
    service.currentProject.protocols[10] = protocol
    mapper.dbProtocolsByProtocolId[(10, 1)] = {"id": 500, "protocolId": 10}
    params = {"iterations": "3"}

    savedProtocol, errors = service.saveProtocol(mapper=mapper, projectId=1, protocolId=10, protocolClassName="ProtClass", params=params, validateParams=False)

    assert savedProtocol is protocol
    assert errors == []
    assert protocol.attributeValues["iterations"] == 3
    assert service.currentProject.storedProtocols == [protocol]
    assert len(syncCalls) == 1
    assert syncCalls[0]["protocol"] is protocol
    assert syncCalls[0]["params"] is params


def test_SaveProtocolUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    params = {
        "threshold": 0.5,
    }

    expectedProtocol = object()
    expectedResult = (
        expectedProtocol,
        [],
    )

    saveCalls = []

    class FakeSaveService:
        def saveProtocol(
                self,
                **kwargs,
        ):
            saveCalls.append(kwargs)
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolSaveService",
        FakeSaveService,
    )

    result = service.saveProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params=params,
        setToSave=True,
    )

    assert result is expectedResult
    assert mapper.touchProjectCalls == [1]
    assert len(saveCalls) == 1

    saveCall = saveCalls[0]

    assert saveCall["mapper"] is mapper
    assert saveCall["projectId"] == 1
    assert saveCall["protocolId"] == 500
    assert saveCall["protocolClassName"] == "ProtClass"
    assert saveCall["params"] is params
    assert saveCall["setToSave"] is True
    assert saveCall["validateParams"] is True
    assert saveCall["allowMissingParentOutputs"] is False
    assert saveCall["currentProject"] is service.currentProject

    assert set(saveCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "protocolClassName",
        "params",
        "setToSave",
        "validateParams",
        "allowMissingParentOutputs",
        "currentProject",
        "getScipionProtocolForRuntimeCallback",
        "resolvePointerParentProtocolCallback",
        "resolveParentOutputCallback",
        "syncPostgresqlRuntimeProtocolInputsAndDependenciesCallback",
    }


def test_LaunchProtocolRejectsUnknownExecuteMode(service, mapper):
    with pytest.raises(HTTPException) as exc:
        service.launchProtocol(
            mapper=mapper,
            projectId=1,
            protocolId="10",
            protocolClassName="ProtClass",
            params={},
            executeMode="invalid-mode",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Unknown executeMode: invalid-mode"


def test_LaunchServiceHasNoLegacyRuntimePath():
    signature = inspect.signature(
        RuntimeProtocolLaunchService.launchProtocol
    )
    classSource = inspect.getsource(
        RuntimeProtocolLaunchService
    )

    assert "usesPostgresqlRuntimeCallback" not in signature.parameters
    assert "syncProjectProtocolsAndDependenciesCallback" not in signature.parameters
    assert "usingPostgresqlRuntime" not in classSource
    assert "_syncBeforeLaunchIfNeeded" not in classSource
    assert "syncProjectProtocolsAndDependenciesCallback" not in classSource
    assert "preparePostgresqlRuntimePointerOutputsForLaunchCallback" in signature.parameters
    assert "syncPostgresqlRuntimeProtocolCallback" in signature.parameters


def test_LaunchProtocolPostgresqlResumeDoesNotUseLegacyRuntimeDb(
        service,
        mapper,
        monkeypatch,
):
    protocol = FakeProtocol(
        objId=10,
        validateErrors=[],
    )

    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )

    monkeypatch.setattr(
        service,
        "saveProtocol",
        lambda *args, **kwargs: (
            protocol,
            [],
        ),
    )

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId="10",
        protocolClassName="ProtClass",
        params={},
        executeMode="launch",
    )

    assert service.currentProject.launchedProtocols == [protocol]
    assert result["postgresqlRuntimeLaunch"] is True
    assert result["protocolStatus"] == "scheduled"


def test_LaunchProtocolStopReturnsPostgresqlStopResult(
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "status": 0,
        "errors": [],
        "postgresqlRuntimeStop": True,
    }

    calls = []

    def fakeStopProtocol(
            mapper,
            projectId,
            protocolIds,
    ):
        calls.append({
            "mapper": mapper,
            "projectId": projectId,
            "protocolIds": protocolIds,
        })

        return expectedResult

    def failLegacyGraphSync(*args, **kwargs):
        raise AssertionError(
            "Launch stop must not synchronize the legacy project graph"
        )

    monkeypatch.setattr(
        service,
        "stopProtocol",
        fakeStopProtocol,
    )
    monkeypatch.setattr(
        service,
       "_syncLegacyProjectGraphToPostgresql",
        failLegacyGraphSync,
    )

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId="10",
        protocolClassName="ProtClass",
        params={},
        executeMode="stop",
    )

    assert result is expectedResult
    assert calls == [{
        "mapper": mapper,
        "projectId": 1,
        "protocolIds": ["10"],
    }]


def test_LaunchProtocolRaises422WhenValidationFails(service, mapper, monkeypatch):
    protocol = FakeProtocol(objId=10, validateErrors=["protocol validation error"])
    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )
    monkeypatch.setattr(
        service,
        "saveProtocol",
        lambda *args, **kwargs: (
            protocol,
            [],
        ),
    )
    monkeypatch.setattr(
        service,
       "_syncLegacyProjectGraphToPostgresql",
        lambda *args, **kwargs: (
            pytest.fail(
                "Validation failure must not synchronize the legacy project graph"
            )
        ),
    )

    with pytest.raises(HTTPException) as exc:
        service.launchProtocol(
            mapper=mapper,
            projectId=1,
            protocolId="10",
            protocolClassName="ProtClass",
            params={},
            executeMode="launch",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == [
        "protocol validation error",
    ]


@pytest.mark.parametrize(
    "executeMode, expectedRunMode",
    [
        (
            None,
            "restart-mode",
        ),
        (
            "launch",
            "restart-mode",
        ),
        (
            "resume",
            "resume-mode",
        ),
        (
            "restart",
            "restart-mode",
        ),
        (
            "continue",
            "resume-mode",
        ),
    ],
)

def test_LaunchProtocolRunsProtocolWithExpectedRunMode(
    service,
    mapper,
    monkeypatch,
    executeMode,
    expectedRunMode,
):
    runtimeProtocolLaunchServiceModule = (
        importlib.import_module(
            "app.backend.runtime.protocol_launch_service"
        )
    )

    monkeypatch.setattr(
        runtimeProtocolLaunchServiceModule,
        "MODE_RESUME",
        "resume-mode",
    )
    monkeypatch.setattr(
        runtimeProtocolLaunchServiceModule,
        "MODE_RESTART",
        "restart-mode",
    )

    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )

    protocol = FakeProtocol(objId=10, useQueueFlag=True, validateErrors=[])
    monkeypatch.setattr(service, "saveProtocol", lambda *args, **kwargs: (protocol, []))

    monkeypatch.setattr(
        service,
        "_deletePersistedProtocolOutputsForRuntimeProtocolsFromPostgresql",
        lambda **kwargs: {
            "protocolsCount": len(
                kwargs.get("protocols") or []
            ),
            "setsDeleted": 0,
            "objectsDeleted": 0,
            "items": [],
            "errors": [],
        },
    )

    service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId="10",
        protocolClassName="ProtClass",
        params={
            "_queueName": "gpu",
            "_queueParams": {"threads": 4},
        },
        executeMode=executeMode,
    )

    assert protocol.queueParams == ["gpu", {"threads": 4}]
    assert protocol.runMode.get() == expectedRunMode
    assert service.currentProject.launchedProtocols == [protocol]


def test_LaunchProtocolSchedulesProtocol(service, mapper, monkeypatch):
    protocol = FakeProtocol(objId=10, validateErrors=[])
    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )
    monkeypatch.setattr(service, "saveProtocol", lambda *args, **kwargs: (protocol, []))

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId="10",
        protocolClassName="ProtClass",
        params={},
        executeMode="schedule",
    )

    assert service.currentProject.scheduledProtocols == [protocol]
    assert service.currentProject.launchedProtocols == []
    assert result["postgresqlRuntimeLaunch"] is True
    assert result["postgresqlRuntimeSync"] is True


def test_LaunchProtocolUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    params = {
        "threshold": 0.5,
    }

    expectedResult = {
        "protocols": 1,
        "dependencies": 0,
        "postgresqlRuntimeLaunch": True,
    }

    launchCalls = []

    class FakeLaunchService:
        def launchProtocol(
                self,
                **kwargs,
        ):
            launchCalls.append(kwargs)
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolLaunchService",
        FakeLaunchService,
    )

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params=params,
        executeMode="launch",
    )

    assert result is expectedResult
    assert mapper.touchProjectCalls == [1]
    assert len(launchCalls) == 1

    launchCall = launchCalls[0]

    assert launchCall["mapper"] is mapper
    assert launchCall["projectId"] == 1
    assert launchCall["protocolId"] == 500
    assert launchCall["protocolClassName"] == "ProtClass"
    assert launchCall["params"] is params
    assert launchCall["executeMode"] == "launch"
    assert launchCall["currentProject"] is service.currentProject
    assert launchCall["currentUserId"] is None
    assert launchCall["executionId"] is None

    assert set(launchCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "protocolClassName",
        "params",
        "executeMode",
        "currentProject",
        "saveProtocolCallback",
        "stopProtocolCallback",
        "preparePostgresqlRuntimePointerOutputsForLaunchCallback",
        "deletePersistedProtocolOutputsForRuntimeProtocolsCallback",
        "syncPostgresqlRuntimeProtocolCallback",
        "currentUserId",
        "executionId",
    }


def test_LaunchProtocolDefersUserConcurrencyLimitToRuntimeWorker(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "protocols": 1,
        "dependencies": 0,
        "postgresqlRuntimeLaunch": True,
    }

    class FailSettingsService:
        def __init__(self):
            raise AssertionError(
                "Protocol launch must not enforce "
                "the runtime user concurrency limit."
            )

    class FakeLaunchService:
        def launchProtocol(
                self,
                **kwargs,
        ):
            assert (
                kwargs["currentUserId"]
                == 7
            )

            assert isinstance(
                kwargs["executionId"],
                str,
            )

            assert (
                    len(
                        kwargs["executionId"]
                    )
                    == 32
            )

            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "SettingsService",
        FailSettingsService,
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolLaunchService",
        FakeLaunchService,
    )

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params={},
        executeMode="launch",
        currentUserId=7,
    )

    assert result is expectedResult


def test_StopProtocolBypassesUserConcurrencyLimit(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "protocols": 1,
        "dependencies": 0,
    }

    class FailSettingsService:
        def __init__(self):
            raise AssertionError(
                "STOP must not read the "
                "concurrency setting."
            )

    class FakeLaunchService:
        def launchProtocol(
                self,
                **kwargs,
        ):
            assert (
                kwargs["executeMode"]
                == "stop"
            )

            assert (
                kwargs["currentUserId"]
                == 7
            )

            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "SettingsService",
        FailSettingsService,
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolLaunchService",
        FakeLaunchService,
    )

    result = service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params={},
        executeMode="stop",
        currentUserId=7,
    )

    assert result is expectedResult


def test_RenameProtocolStoresAnnotation(service):
    protocol = FakeProtocol(objId=10)
    service.currentProject.protocols[10] = protocol

    result = service.renameProtocol(
        mapper=None,
        projectId=None,
        protocolId=10,
        newName="Renamed protocol",
        newComment="Updated comment",
    )

    assertSuccessEnvelope(result)
    assert protocol._label is None
    assert protocol.runName.get() == "Renamed protocol"
    assert protocol._objComment == "Updated comment"
    assert service.currentProject.storedProtocols == [protocol]


def test_DuplicateProtocolUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    duplicateItems = [
        object(),
        object(),
    ]

    expectedResult = {
        "status": 0,
        "errors": [],
        "duplicated": [],
    }

    duplicateCalls = []

    class FakeDuplicateService:
        def duplicatePostgresqlRuntimeProtocols(
                self,
                **kwargs,
        ):
            duplicateCalls.append(
                kwargs
            )
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolDuplicateService",
        FakeDuplicateService,
    )

    result = service.duplicateProtocol(
        mapper=mapper,
        projectId=1,
        protocols=duplicateItems,
    )

    assert result is expectedResult
    assert len(duplicateCalls) == 1

    duplicateCall = duplicateCalls[0]

    assert duplicateCall["mapper"] is mapper
    assert duplicateCall["projectId"] == 1
    assert duplicateCall["protocols"] is duplicateItems

    assert set(duplicateCall) == {
        "mapper",
        "projectId",
        "protocols",
        "getScipionProtocolForRuntimeCallback",
        "getScipionProtocolByRuntimeIdCallback",
        "getScipionObjectIdCallback",
        "saveProtocolCallback",
        "syncPostgresqlRuntimeProtocolCallback",
        "storeProtocolCallback",
        "buildProtocolMutationResultCallback",
        "resolveRuntimeInputObjectCallback",
        "discardDuplicatedProtocolsCallback",
    }


def test_RenameProtocolResolvesPostgresqlProtocolId(service, mapper):
    protocol = FakeProtocol(objId=10)
    service.currentProject.protocols[10] = protocol
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    result = service.renameProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        newName="Renamed protocol",
        newComment="Updated comment",
    )

    assertSuccessEnvelope(result)
    assert mapper.touchProjectCalls == [1]
    assert protocol.runName.get() == "Renamed protocol"
    assert protocol._objComment == "Updated comment"
    assert service.currentProject.storedProtocols == [protocol]
    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)


def test_StopProtocolUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    protocolIds = [
        "500",
        "501",
    ]

    expectedResult = {
        "status": 0,
        "errors": [],
        "postgresqlRuntimeStop": True,
    }

    stopCalls = []

    class FakeStopService:
        def stopProtocols(
                self,
                **kwargs,
        ):
            stopCalls.append(kwargs)
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolStopService",
        FakeStopService,
    )

    result = service.stopProtocol(
        mapper=mapper,
        projectId=1,
        protocolIds=protocolIds,
    )

    assert result is expectedResult
    assert len(stopCalls) == 1

    stopCall = stopCalls[0]

    assert stopCall["mapper"] is mapper
    assert stopCall["projectId"] == 1
    assert stopCall["protocolIds"] is protocolIds
    assert stopCall["currentProject"] is service.currentProject

    assert set(stopCall) == {
        "mapper",
        "projectId",
        "protocolIds",
        "currentProject",
        "getScipionProtocolForRuntimeCallback",
        "buildProtocolMutationResultCallback",
    }


def test_RestartProtocolAllUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "status": 0,
        "errors": [],
        "postgresqlRuntimeRestart": True,
    }

    restartCalls = []

    class FakeRestartService:
        def restartProtocolSubworkflow(
                self,
                **kwargs,
        ):
            restartCalls.append(
                kwargs
            )
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolRestartService",
        FakeRestartService,
    )

    result = service.restartProtocolAll(
        mapper=mapper,
        projectId=1,
        protocolId=500,
    )

    assert result is expectedResult
    assert len(restartCalls) == 1

    restartCall = restartCalls[0]

    assert restartCall["mapper"] is mapper
    assert restartCall["projectId"] == 1
    assert restartCall["protocolId"] == 500
    assert restartCall["stopPostgresqlProtocolsCallback"] == service.stopProtocol

    assert set(restartCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "getPostgresqlRuntimeSubworkflowCallback",
        "deletePersistedProtocolOutputsForRuntimeProtocolsCallback",
        "clearPostgresqlChildInputRefObjectIdsForOutputProtocolsCallback",
        "validatePostgresqlRestartSubworkflowCallback",
        "launchPostgresqlRestartSubworkflowCallback",
        "buildProtocolMutationResultCallback",
        "stopPostgresqlProtocolsCallback",
    }


def test_ContinueProtocolAllUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "status": 0,
        "errors": [],
        "postgresqlRuntimeContinue": True,
    }

    continueCalls = []

    class FakeContinueService:
        def continueProtocolSubworkflow(
                self,
                **kwargs,
        ):
            continueCalls.append(
                kwargs
            )
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolContinueService",
        FakeContinueService,
    )

    result = service.continueProtocolAll(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        currentUserId=1,
        executionId=(
            "workflow-execution-123"
        ),
    )

    assert result is expectedResult
    assert len(continueCalls) == 1

    continueCall = continueCalls[0]

    assert continueCall["mapper"] is mapper
    assert continueCall["projectId"] == 1
    assert continueCall["protocolId"] == 500
    assert continueCall["stopPostgresqlProtocolsCallback"] == service.stopProtocol


    assert set(continueCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "getPostgresqlRuntimeSubworkflowCallback",
        "buildPostgresqlContinuePlanCallback",
        "launchPostgresqlContinueSubworkflowCallback",
        "deletePersistedProtocolOutputsForRuntimeProtocolsCallback",
        "clearPostgresqlChildInputRefObjectIdsForOutputProtocolsCallback",
        "buildProtocolMutationResultCallback",
        "stopPostgresqlProtocolsCallback",
    }


def test_ResetProtocolFromUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedResult = {
        "status": 0,
        "errors": [],
        "postgresqlRuntimeReset": True,
    }

    resetCalls = []

    class FakeResetService:
        def resetProtocolSubworkflow(
                self,
                **kwargs,
        ):
            resetCalls.append(kwargs)
            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolResetService",
        FakeResetService,
    )

    result = service.resetProtocolFrom(
        mapper=mapper,
        projectId=1,
        protocolId=500,
    )

    assert result is expectedResult
    assert len(resetCalls) == 1

    resetCall = resetCalls[0]

    assert resetCall["mapper"] is mapper
    assert resetCall["projectId"] == 1
    assert resetCall["protocolId"] == 500
    assert resetCall["currentProject"] is service.currentProject
    assert resetCall["includeRoot"] is True

    assert set(resetCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "currentProject",
        "getPostgresqlRuntimeSubworkflowCallback",
        "stopPostgresqlProtocolsCallback",
        "deletePersistedProtocolOutputsForRuntimeProtocolsCallback",
        "clearPostgresqlChildInputRefObjectIdsForOutputProtocolsCallback",
        "buildProtocolMutationResultCallback",
        "includeRoot",
    }


def test_GetNextProtocolSuggestionsResolvesPostgresqlProtocolId(
    projectServiceModule,
    service,
    mapper,
    monkeypatch,
):
    protocol = FakeProtocol(objId=10, className="ProtImportMovies")
    service.currentProject.protocols[10] = protocol
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    calledUrls = []

    class FakeResponse:
        def read(self):
            return json.dumps([
                [
                    "ProtLowerScore",
                    3,
                    "Lower score protocol",
                    "scipion-em-lower",
                    "Lower score help",
                ],
                [
                    "ProtHigherScore",
                    9,
                    "Higher score protocol",
                    "scipion-em-higher",
                    "Higher score help",
                ],
            ]).encode("utf-8")

    def fakeUrlopen(url):
        calledUrls.append(url)
        return FakeResponse()

    class FakeConfig:
        SCIPION_STATS_SUGGESTION = "https://example.test/suggestions/%s"

        @staticmethod
        def getDomain():
            return FakeDomain({})

    protocolSuggestionsServiceModule = importlib.import_module(
        "app.backend.api.services.protocol_suggestions_service"
    )
    monkeypatch.setattr(
        protocolSuggestionsServiceModule,
        "Config",
        FakeConfig,
    )
    monkeypatch.setattr(
        protocolSuggestionsServiceModule,
        "urlopen",
        fakeUrlopen,
    )

    result = service.getNextProtocolSuggestions(
        mapper=mapper,
        projectId=1,
        protocolId=500,
    )

    assert calledUrls == [
        "https://example.test/suggestions/ProtImportMovies",
    ]

    assert result == [
        {
            "protocolName": "Higher score protocol",
            "protocolClass": "ProtHigherScore",
            "help": "Higher score help",
            "installed": "Missing. Available in scipion-em-higher plugin.",
        },
        {
            "protocolName": "Lower score protocol",
            "protocolClass": "ProtLowerScore",
            "help": "Lower score help",
            "installed": "Missing. Available in scipion-em-lower plugin.",
        },
    ]

    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)


def test_GetProtocolParamsUsesPostgresqlRuntimeService(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    expectedContext = {
        "info": {
            "projectId": 1,
            "protocolId": 10,
            "protocolClassName": "ProtClass",
        },
        "form": {
            "sections": [],
        },
        "values": {},
    }

    protocolServiceCalls = []

    class FakeProtocolService:
        def getProtocolParams(
                self,
                **kwargs,
        ):
            protocolServiceCalls.append(kwargs)
            return expectedContext

    monkeypatch.setattr(
        projectServiceModule,
        "ProtocolService",
        FakeProtocolService,
    )

    result = service.getProtocolParams(
        mapper=mapper,
        projectId=1,
        protocolId=500,
    )

    assert result is expectedContext
    assert len(protocolServiceCalls) == 1

    protocolServiceCall = protocolServiceCalls[0]

    assert protocolServiceCall["mapper"] is mapper
    assert protocolServiceCall["projectId"] == 1
    assert protocolServiceCall["protocolId"] == 500

    assert set(protocolServiceCall) == {
        "mapper",
        "projectId",
        "protocolId",
        "syncPostgresqlRuntimeProtocolCallback",
    }


def test_SaveProtocolResolvesPostgresqlProtocolIdAndDefersPersistenceForLaunch(
        service,
        mapper,
        monkeypatch,
):
    patchRuntimeParamCasting(
        monkeypatch
    )

    syncCalls = patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
    )

    protocol = FakeProtocol(
        objId=10,
        className="ProtClass",
    )
    protocol.addParam(
        "runName",
        FakeStringParam(
            label="Run name"
        ),
    )
    protocol.addParam(
        "iterations",
        FakeIntParam(
            label="Iterations"
        ),
    )

    service.currentProject.protocols[10] = protocol
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    params = {
        "runName": "Edited protocol",
        "iterations": "7",
    }

    savedProtocol, errors = service.saveProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params=params,
        setToSave=False,
    )

    assert errors == []
    assert savedProtocol is protocol
    assert protocol.runName.get() == "Edited protocol"
    assert protocol.attributeValues["iterations"] == 7

    assert service.currentProject.storedProtocols == []
    assert mapper.touchProjectCalls == []

    assert len(syncCalls) == 1
    assert syncCalls[0]["protocol"] is protocol
    assert syncCalls[0]["params"] is params

    assert mapper.db.fetchOneCalls[0]["params"] == (
        1,
        500,
    )


def test_LaunchProtocolLaunchResolvesPostgresqlProtocolId(
    projectServiceModule,
    service,
    mapper,
    monkeypatch,
):
    patchRuntimeParamCasting(monkeypatch)
    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )

    runtimeProtocolLaunchServiceModule = importlib.import_module(
        "app.backend.runtime.protocol_launch_service"
    )
    monkeypatch.setattr(
        runtimeProtocolLaunchServiceModule,
        "MODE_RESTART",
        "restart-mode",
    )
    protocol = FakeProtocol(objId=10, className="ProtClass", validateErrors=[])
    protocol.addParam("runName", FakeStringParam(label="Run name"))
    protocol.addParam("iterations", FakeIntParam(label="Iterations"))

    service.currentProject.protocols[10] = protocol
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params={
            "runName": "Launch protocol",
            "iterations": "7",
        },
        executeMode="launch",
    )

    assert protocol.runName.get() == "Launch protocol"
    assert protocol.attributeValues["iterations"] == 7
    assert protocol.runMode.get() == "restart-mode"
    assert service.currentProject.storedProtocols == [protocol]
    assert service.currentProject.launchedProtocols == [protocol]
    assert service.currentProject.scheduledProtocols == []
    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)


def test_LaunchProtocolRestartResolvesPostgresqlProtocolId(
            projectServiceModule,
            service,
            mapper,
            monkeypatch,
    ):
        patchRuntimeParamCasting(monkeypatch)
        patchPostgresqlLaunchRuntime(
            monkeypatch,
            service,
            mapper,
        )

        runtimeProtocolLaunchServiceModule = importlib.import_module(
            "app.backend.runtime.protocol_launch_service"
        )
        monkeypatch.setattr(
            runtimeProtocolLaunchServiceModule,
            "MODE_RESTART",
            "restart-mode",
        )

        protocol = FakeProtocol(objId=10, className="ProtClass", validateErrors=[])
        protocol.addParam("runName", FakeStringParam(label="Run name"))
        protocol.addParam("iterations", FakeIntParam(label="Iterations"))

        service.currentProject.protocols[10] = protocol
        mapper.db.runtimeProtocolIdByDbId[500] = 10
        cleanupCalls = []

        def fakeDeletePersistedProtocolOutputs(
                mapper,
                projectId,
                protocols,
        ):
            cleanupCalls.append({
                "mapper": mapper,
                "projectId": projectId,
                "protocols": list(protocols),
            })

            return {
                "protocolsCount": len(protocols),
                "setsDeleted": 0,
                "objectsDeleted": 0,
                "items": [],
                "errors": [],
            }

        monkeypatch.setattr(
            service,
            "_deletePersistedProtocolOutputsForRuntimeProtocolsFromPostgresql",
            fakeDeletePersistedProtocolOutputs,
        )
        service.launchProtocol(
            mapper=mapper,
            projectId=1,
            protocolId=500,
            protocolClassName="ProtClass",
            params={
                "runName": "Restart protocol",
                "iterations": "9",
            },
            executeMode="restart",
        )

        assert protocol.runName.get() == "Restart protocol"
        assert protocol.attributeValues["iterations"] == 9
        assert protocol.runMode.get() == "restart-mode"
        assert service.currentProject.storedProtocols == [protocol]
        assert service.currentProject.launchedProtocols == [protocol]
        assert service.currentProject.scheduledProtocols == []
        assert cleanupCalls == [
            {
                "mapper": mapper,
                "projectId": 1,
                "protocols": [protocol],
            }
        ]
        assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)


def test_LaunchProtocolScheduleResolvesPostgresqlProtocolId(
    projectServiceModule,
    service,
    mapper,
    monkeypatch,
):
    patchRuntimeParamCasting(monkeypatch)
    patchPostgresqlLaunchRuntime(
        monkeypatch,
        service,
        mapper,
    )

    protocol = FakeProtocol(objId=10, className="ProtClass", validateErrors=[])
    protocol.addParam("runName", FakeStringParam(label="Run name"))
    protocol.addParam("iterations", FakeIntParam(label="Iterations"))

    service.currentProject.protocols[10] = protocol
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    service.launchProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=500,
        protocolClassName="ProtClass",
        params={
            "runName": "Schedule protocol",
            "iterations": "11",
        },
        executeMode="schedule",
    )

    assert protocol.runName.get() == "Schedule protocol"
    assert protocol.attributeValues["iterations"] == 11
    assert protocol.runMode.get() is None
    assert service.currentProject.storedProtocols == [protocol]
    assert service.currentProject.scheduledProtocols == [protocol]
    assert service.currentProject.launchedProtocols == []
    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)


def test_ExportWorkflowProtocolsResolvesPostgresqlProtocolIds(
        service,
        mapper,
        monkeypatch,
):
    protocolA = FakeProtocol(objId=10, className="ProtA")
    protocolB = FakeProtocol(objId=11, className="ProtB")

    service.currentProject.protocols[10] = protocolA
    service.currentProject.protocols[11] = protocolB

    mapper.db.runtimeProtocolIdByDbId[500] = 10
    mapper.db.runtimeProtocolIdByDbId[501] = 11

    exportedProtocolLists = []
    restoreCalls = []

    def fakeGetProtocolsJson(protocolList):
        exportedProtocolLists.append(protocolList)

        return [
            {
                "protocol": "exported-a",
            },
            {
                "protocol": "exported-b",
            },
        ]

    def fakeRestorePostgresqlRuntimePointersForProtocols(**kwargs):
        restoreCalls.append(kwargs)

        return {
            "reports": [],
            "errors": [],
        }

    service.currentProject.getProtocolsJson = fakeGetProtocolsJson

    monkeypatch.setattr(
        service,
        "_restorePostgresqlRuntimePointersForProtocols",
        fakeRestorePostgresqlRuntimePointersForProtocols,
    )

    class FakeExportPayload:
        includeUpstream = False
        protocolIds = ["500", "501"]

    result = service.exportWorkflowProtocolsService(
        mapper=mapper,
        projectId=1,
        currentUser={"id": 1},
        payload=FakeExportPayload(),
    )

    assert exportedProtocolLists == [[protocolA, protocolB]]

    assert restoreCalls == [{
        "mapper": mapper,
        "projectId": 1,
        "protocols": [
            protocolA,
            protocolB,
        ],
        "prepareOutputsForLaunch": False,
        "allowMissingParentOutputs": True,
        "parentProtocolsById": {
            "10": protocolA,
            "11": protocolB,
        },
    }]

    assert result["sourceProjectId"] == 1
    assert result["protocolIds"] == ["500", "501"]
    assert result["workflow"] == [
        {
            "protocol": "exported-a",
        },
        {
            "protocol": "exported-b",
        },
    ]

    assert result["scipionWeb"]["sourceProjectId"] == 1
    assert result["scipionWeb"]["sourceProtocolIds"] == ["500", "501"]
    assert result["scipionWeb"]["protocolPlugins"][0]["protocolId"] == "10"
    assert result["scipionWeb"]["protocolPlugins"][1]["protocolId"] == "11"

    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)
    assert mapper.db.fetchOneCalls[1]["params"] == (1, 501)


def test_ExportWorkflowProtocolsRaisesWhenPostgresqlProtocolIdCannotBeResolved(service, mapper):
    protocol = FakeProtocol(objId=10, className="ProtA")
    service.currentProject.protocols[10] = protocol

    mapper.db.runtimeProtocolIdByDbId[500] = 10

    class FakeExportPayload:
        includeUpstream = False
        protocolIds = ["500", "999"]

    with pytest.raises(HTTPException) as exc:
        service.exportWorkflowProtocolsService(
            mapper=mapper,
            projectId=1,
            currentUser={"id": 1},
            payload=FakeExportPayload(),
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Protocol(s) not found: 999"
    assert mapper.db.fetchOneCalls[0]["params"] == (1, 500)
    assert mapper.db.fetchOneCalls[1]["params"] == (1, 999)
    assert mapper.db.fetchOneCalls[2]["params"] == (1, "999")


def test_ImportWorkflowProtocolsSanitizesExternalReferences(
    service,
    mapper,
    monkeypatch,
):
    # Every protocol of these workflows can be made here
    monkeypatch.setattr(service, "_knownProtocolClassNames", lambda: None)
    loadedJsonPayloads = []
    importedProtocolA = FakeProtocol(
        objId=20,
    )
    importedProtocolB = FakeProtocol(
        objId=21,
    )

    def fakeLoadProtocols(jsonStr):
        loadedJsonPayloads.append(
            json.loads(jsonStr)
        )

        return {
            "1": importedProtocolA,
            "2": importedProtocolB,
        }

    service.currentProject.loadProtocols = (
        fakeLoadProtocols
    )

    syncCalls = []

    def fakeSyncImportedProtocols(
            mapper,
            projectId,
            protocols,
            pointerParamsByProtocolId,
    ):
        syncCalls.append({
            "mapper": mapper,
            "projectId": projectId,
            "protocols": list(protocols),
            "pointerParamsByProtocolId": (
                pointerParamsByProtocolId
            ),
        })

        return {
            "protocols": 2,
            "dependencies": 1,
            "inputRefs": 1,
            "reports": [],
        }

    monkeypatch.setattr(
        service,
        "_syncImportedPostgresqlRuntimeProtocols",
        fakeSyncImportedProtocols,
    )

    class FakeImportPayload:
        mode = "append"
        sourceProjectId = 999
        workflow = [
            {
                "object.id": "1",
                "inputFromCopiedProtocol": (
                    "1.outputParticles"
                ),
                "inputFromExternalProtocol": (
                    "99.outputParticles"
                ),
                "params": {
                    "validPointer": (
                        "2.outputVolume"
                    ),
                    "invalidPointer": (
                        "100.outputCoordinates"
                    ),
                },
            },
            {
                "object.id": "2",
                "inputFromFirstProtocol": (
                    "1.outputParticles"
                ),
            },
        ]

    result = (
        service
        .importWorkflowProtocolsService(
            mapper=mapper,
            projectId=1,
            currentUser={
                "id": 1,
            },
            payload=FakeImportPayload(),
        )
    )

    assert result == {
        "status": 0,
        "errors": [],
        "leftOutWarning": "",
        "workflow": [],
        "created": [
            {
                "sourceId": "1",
                "newId": "20",
            },
            {
                "sourceId": "2",
                "newId": "21",
            },
        ],
        "protocolsCount": 2,
        "dependenciesCount": 1,
        "inputRefsCount": 1,
        "syncReports": [],
    }

    assert loadedJsonPayloads == [
        [
            {
                "object.id": "1",
                "inputFromCopiedProtocol": (
                    "1.outputParticles"
                ),
                "params": {
                    "validPointer": (
                        "2.outputVolume"
                    ),
                },
            },
            {
                "object.id": "2",
                "inputFromFirstProtocol": (
                    "1.outputParticles"
                ),
            },
        ]
    ]

    assert syncCalls == [
        {
            "mapper": mapper,
            "projectId": 1,
            "protocols": [
                importedProtocolA,
                importedProtocolB,
            ],
            "pointerParamsByProtocolId": {},
        }
    ]


def test_ImportWorkflowProtocolsKeepsReferencesForSameProject(
    service,
    mapper,
    monkeypatch,
):
    # Every protocol of these workflows can be made here
    monkeypatch.setattr(service, "_knownProtocolClassNames", lambda: None)
    loadedJsonPayloads = []
    importedProtocol = FakeProtocol(
        objId=20,
    )

    def fakeLoadProtocols(jsonStr):
        loadedJsonPayloads.append(
            json.loads(jsonStr)
        )

        return {
            "1": importedProtocol,
        }

    service.currentProject.loadProtocols = (
        fakeLoadProtocols
    )

    syncCalls = []

    def fakeSyncImportedProtocols(
            mapper,
            projectId,
            protocols,
            pointerParamsByProtocolId,
    ):
        syncCalls.append({
            "mapper": mapper,
            "projectId": projectId,
            "protocols": list(protocols),
            "pointerParamsByProtocolId": (
                pointerParamsByProtocolId
            ),
        })

        return {
            "protocols": 1,
            "dependencies": 1,
            "inputRefs": 1,
            "reports": [],
        }

    monkeypatch.setattr(
        service,
        "_syncImportedPostgresqlRuntimeProtocols",
        fakeSyncImportedProtocols,
    )

    class FakeImportPayload:
        mode = "append"
        sourceProjectId = 1
        workflow = [
            {
                "object.id": "1",
                "inputFromExistingSameProjectProtocol": (
                    "99.outputParticles"
                ),
                "inputFromCopiedProtocol": (
                    "1.outputParticles"
                ),
            },
        ]

    result = (
        service
        .importWorkflowProtocolsService(
            mapper=mapper,
            projectId=1,
            currentUser={
                "id": 1,
            },
            payload=FakeImportPayload(),
        )
    )

    assert result == {
        "status": 0,
        "errors": [],
        "leftOutWarning": "",
        "workflow": [],
        "created": [
            {
                "sourceId": "1",
                "newId": "20",
            },
        ],
        "protocolsCount": 1,
        "dependenciesCount": 1,
        "inputRefsCount": 1,
        "syncReports": [],
    }

    assert loadedJsonPayloads == [
        [
            {
                "object.id": "1",
                "inputFromExistingSameProjectProtocol": (
                    "99.outputParticles"
                ),
                "inputFromCopiedProtocol": (
                    "1.outputParticles"
                ),
            },
        ]
    ]

    assert syncCalls == [
        {
            "mapper": mapper,
            "projectId": 1,
            "protocols": [
                importedProtocol,
            ],
            "pointerParamsByProtocolId": {},
        }
    ]


def test_ApplyParamsToProtocolResolvesPostgresqlPointerParentId(
    service,
    mapper,
    monkeypatch,
):
    patchRuntimePointerTypes(
        monkeypatch
    )

    monkeypatch.setattr(
        service,
        "_resolveParentOutputForRuntimePointer",
        lambda **kwargs: {
            "exists": True,
            "source": "scipion_runtime",
            "hasRuntimeAttribute": True,
            "parentProtocolReadOnly": True,
        },
    )

    parentProtocol = FakeProtocol(
        objId=10,
        className="ParentProtocol",
    )
    parentProtocol.outputParticles = object()

    protocol = FakeProtocol(
        objId=20,
        className="ChildProtocol",
    )

    pointerParam = FakePointerParam(
        label="Input particles"
    )
    protocol.addParam(
        "inputParticles",
        pointerParam,
    )

    service.currentProject.protocols[10] = (
        parentProtocol
    )
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    errors = service.applyParamsToProtocol(
        mapper=mapper,
        projectId=1,
        protocol=protocol,
        params={
            "inputParticles": (
                "500.outputParticles"
            ),
        },
    )

    assert errors == []
    assert (
        pointerParam.default.get()
        == "10.outputParticles"
    )
    assert (
        protocol.inputParticles.protocol
        is parentProtocol
    )
    assert (
        protocol.inputParticles.extended
        == "outputParticles"
    )

    fetchParams = [
        call["params"]
        for call in mapper.db.fetchOneCalls
    ]

    assert (1, 500) in fetchParams


def test_ProjectServiceDoesNotExposeLegacySetPointerParam(
    service,
):
    assert not hasattr(
        service,
        "setPointerParam",
    )


def test_ApplyParamsToProtocolResolvesPostgresqlMultiPointerParentIds(
    service,
    mapper,
    monkeypatch,
):
    patchRuntimePointerTypes(
        monkeypatch
    )

    monkeypatch.setattr(
        service,
        "_resolveParentOutputForRuntimePointer",
        lambda **kwargs: {
            "exists": True,
            "source": "scipion_runtime",
            "hasRuntimeAttribute": True,
            "parentProtocolReadOnly": True,
        },
    )

    parentProtocolA = FakeProtocol(
        objId=10,
        className="ParentProtocolA",
    )
    parentProtocolA.outputParticles = object()

    parentProtocolB = FakeProtocol(
        objId=11,
        className="ParentProtocolB",
    )
    parentProtocolB.outputClasses = object()

    protocol = FakeProtocol(
        objId=20,
        className="ChildProtocol",
    )

    multiPointerParam = FakeMultiPointerParam(
        label="Input sets"
    )
    protocol.addParam(
        "inputSets",
        multiPointerParam,
    )

    service.currentProject.protocols[10] = (
        parentProtocolA
    )
    service.currentProject.protocols[11] = (
        parentProtocolB
    )

    mapper.db.runtimeProtocolIdByDbId[500] = 10
    mapper.db.runtimeProtocolIdByDbId[501] = 11

    errors = service.applyParamsToProtocol(
        mapper=mapper,
        projectId=1,
        protocol=protocol,
        params={
            "inputSets": [
                "500.outputParticles",
                "501.outputClasses",
            ],
        },
    )

    assert errors == []
    assert len(protocol.inputSets) == 2
    assert (
        protocol.inputSets[0].protocol
        is parentProtocolA
    )
    assert (
        protocol.inputSets[0].extended
        == "outputParticles"
    )
    assert (
        protocol.inputSets[1].protocol
        is parentProtocolB
    )
    assert (
        protocol.inputSets[1].extended
        == "outputClasses"
    )

    fetchParams = [
        call["params"]
        for call in mapper.db.fetchOneCalls
    ]

    assert (1, 500) in fetchParams
    assert (1, 501) in fetchParams


def test_GetNewProtocolParamsCacheIsScopedByProject(
    service,
    monkeypatch,
):
    protocolServiceModule = importlib.import_module(
        "app.backend.api.services.protocol_service"
    )

    protocolServiceModule._newProtocolCache.clear()

    monkeypatch.setattr(
        protocolServiceModule,
        "getPluginsRevision",
        lambda: 1,
    )
    monkeypatch.setattr(
        protocolServiceModule,
        "_lastNewProtocolRevision",
        1,
    )

    class FakeProtocolClass:
        pass

    service.currentProject.protocolFactories = {
        "ProtClass": FakeProtocolClass,
    }

    buildCalls = []

    def fakeBuildProtocolContext(projectId, protocol):
        buildCalls.append(projectId)
        return {
            "info": {
                "projectId": projectId,
                "protocolClassName": "ProtClass",
            },
            "form": {},
            "values": {},
        }

    monkeypatch.setattr(
        service,
        "_buildProtocolContext",
        fakeBuildProtocolContext,
    )

    first = service.getNewProtocolParams(1, "ProtClass")
    second = service.getNewProtocolParams(2, "ProtClass")

    assert first["info"]["projectId"] == 1
    assert second["info"]["projectId"] == 2
    assert buildCalls == [1, 2]


def test_PreserveStoredProtocolParamsInRuntimeContext(
        service,
):
    runtimeMetadataKey = (
        RuntimeProtocolStatusSyncService
        .RUNTIME_METADATA_KEY
    )

    protocolContext = {
        "info": {
            "protocolId": 9,
            "runName": "Old runtime name",
        },
        "values": {
            "threshold": 1.0,
            "numberOfThreads": 4,
            runtimeMetadataKey: {
                "status": "finished",
            },
        },
    }

    storedRow = {
        "params": {
            "threshold": 2.5,
            "numberOfThreads": 12,
            "runName": "Edited protocol",
        },
    }

    result = (
        service
        ._preserveStoredProtocolParamsInRuntimeContext(
            protocolContext=protocolContext,
            storedRow=storedRow,
        )
    )

    assert result["values"]["threshold"] == 2.5
    assert (
        result["values"]["numberOfThreads"]
        == 12
    )
    assert (
        result["values"][runtimeMetadataKey]
        == {
            "status": "finished",
        }
    )
    assert (
        result["info"]["runName"]
        == "Edited protocol"
    )


def test_PreserveStoredProtocolParamsKeepsNormalizedQueueContext(
        service,
):
    protocolContext = {
        "info": {
            "protocolId": 10,
        },
        "values": {
            "iterations": 99,
            "_queueName": "gpu",
            "_queueParams": {
                "JOB_GPU": "2",
                "JOB_TIME": "08:00:00",
            },
        },
    }

    storedRow = {
        "params": {
            "iterations": 4,
            "_queueParams": (
                '["gpu", '
                '{"JOB_GPU": "2", '
                '"JOB_TIME": "08:00:00"}]'
            ),
        },
    }

    result = (
        service
        ._preserveStoredProtocolParamsInRuntimeContext(
            protocolContext=protocolContext,
            storedRow=storedRow,
            protocol=None,
        )
    )

    assert result["values"]["iterations"] == 4

    assert (
        result["values"]["_queueName"]
        == "gpu"
    )

    assert (
        result["values"]["_queueParams"]
        == {
            "JOB_GPU": "2",
            "JOB_TIME": "08:00:00",
        }
    )


def test_PreserveRuntimePointerParamsInProtocolContext(
        service,
):
    class FakeProtocol:
        def __init__(self):
            self.params = {
                "inputParticles": object.__new__(PointerParam),
                "inputVolumes": object.__new__(MultiPointerParam),
            }

        def getParam(self, paramName):
            return self.params.get(paramName)

    protocolContext = {
        "info": {
            "protocolId": 9,
        },
        "values": {
            "threshold": 1.0,
            "inputParticles": "300001.outputParticles",
            "inputVolumes": [
                "300002.outputVolume",
                "300003.outputVolume",
            ],
        },
    }

    storedRow = {
        "params": {
            "threshold": 2.5,
            "inputParticles": None,
            "inputVolumes": [],
        },
    }

    result = service._preserveStoredProtocolParamsInRuntimeContext(
        protocolContext=protocolContext,
        storedRow=storedRow,
        protocol=FakeProtocol(),
    )

    assert result["values"]["threshold"] == 2.5
    assert result["values"]["inputParticles"] == "300001.outputParticles"
    assert result["values"]["inputVolumes"] == [
        "300002.outputVolume",
        "300003.outputVolume",
    ]


def test_PreserveRuntimeRelationParamInProtocolContext(
        service,
):
    class FakeProtocol:
        def __init__(self):
            self.params = {
                "ctfRelations":
                    object.__new__(
                        RelationParam
                    ),
            }

        def getParam(
                self,
                paramName,
        ):
            return self.params.get(
                paramName
            )

    protocolContext = {
        "info": {
            "protocolId": 3171,
        },
        "values": {
            "ctfRelations":
                "2640.outputCTF",
        },
    }

    storedRow = {
        "params": {
            "ctfRelations":
                "1000001",
        },
    }

    result = (
        service
        ._preserveStoredProtocolParamsInRuntimeContext(
            protocolContext=protocolContext,
            storedRow=storedRow,
            protocol=FakeProtocol(),
        )
    )

    assert (
        result["values"][
            "ctfRelations"
        ]
        == "2640.outputCTF"
    )


def test_SyncPostgresqlRuntimeProtocolReadOnlyPreservesStoredStatus(
        projectServiceModule,
        monkeypatch,
):
    class FakeProtocol:
        def getObjId(self):
            return 12

        def getStatus(self):
            return "running"

    class FakeMapper:
        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            return {
                "id": 71,
                "projectId": projectId,
                "protocolId": str(protocolId),
                "status": "finished",
                "params": {},
            }

        def saveProtocol(self, protocolContext):
            raise AssertionError(
                "Read-only protocol context must not persist protocol state"
            )

        def replaceProtocolSteps(self, **kwargs):
            raise AssertionError(
                "Read-only protocol context must not persist protocol steps"
            )

    class FakeStepPersistenceService:
        def buildProtocolStepsForPostgresql(
                self,
                protocol,
        ):
            return []

    class FakeOutputPersistenceService:
        def shouldSyncProtocolOutputs(
                self,
                protocol,
        ):
            return False

        def countRuntimeOutputKinds(
                self,
                outputs,
        ):
            return {}

    def buildProtocolContext(
            projectId,
            protocol,
            mapper,
            protocolStatusOverride=None,
    ):
        status = (
            protocolStatusOverride
            if protocolStatusOverride not in (
                None,
                "",
            )
            else protocol.getStatus()
        )

        return {
            "projectId": projectId,
            "values": {},
            "info": {
                "protocolId": protocol.getObjId(),
                "status": status,
                "color": (
                    "finished-color"
                    if status == "finished"
                    else "running-color"
                ),
                "executeMode": (
                    {
                        "restart": {
                            "label": "Restart",
                        },
                    }
                    if status == "finished"
                    else {
                        "stop": {
                            "label": "Stop",
                        },
                    }
                ),
            },
        }

    protocol = FakeProtocol()
    mapper = FakeMapper()

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    service.currentProject = object()

    service._resolveScipionProtocolId = (
        lambda mapper, projectId, protocolId:
        int(protocolId)
    )

    service._getScipionProtocolByRuntimeId = (
        lambda protocolId:
        protocol
    )

    service._buildProtocolContext = (
        buildProtocolContext
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolStepPersistenceService",
        FakeStepPersistenceService,
    )

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolOutputPersistenceService",
        FakeOutputPersistenceService,
    )

    monkeypatch.setattr(
        projectServiceModule.logger,
        "isEnabledFor",
        lambda level: False,
    )

    result = (
        service
        .syncPostgresqlRuntimeProtocol(
            mapper=mapper,
            projectId=3,
            protocolId=12,
            protocol=protocol,
            registerOutputs=False,
            syncRelations=False,
            returnProtocolContext=True,
            persistRuntimeState=False,
        )
    )

    assert result["readOnly"] is True
    assert result["protocolStatus"] == "finished"

    info = (
        result[
            "protocolContext"
        ][
            "info"
        ]
    )

    assert info["status"] == "finished"
    assert info["color"] == "finished-color"
    assert list(
        info["executeMode"]
    ) == [
        "restart"
    ]

    assert protocol.getStatus() == "running"


def test_ExecuteProtocolWorkflowAllUsesSingleUserExecutionId(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    executionIdCalls = []
    workflowAllCalls = []

    expectedResult = {
        "postgresqlRuntimeRestart": True,
    }

    def resolveProtocolExecutionId(
            currentUserId,
            executionId=None,
    ):
        executionIdCalls.append({
            "currentUserId": currentUserId,
            "executionId": executionId,
        })

        return "workflow-execution-123"

    def executeWorkflowAll(
            **kwargs,
    ):
        workflowAllCalls.append(
            kwargs
        )

        return expectedResult

    class FakeWorkflowExecutionService:
        def executeWorkflow(
                self,
                **kwargs,
        ):
            return (
                kwargs[
                    "executeAllCallback"
                ](
                    mapper=(
                        kwargs["mapper"]
                    ),
                    projectId=(
                        kwargs["projectId"]
                    ),
                    protocolId=(
                        kwargs["protocolId"]
                    ),
                    mode=(
                        kwargs["mode"]
                    ),
                )
            )

    monkeypatch.setattr(
        service,
        "_resolveProtocolExecutionId",
        resolveProtocolExecutionId,
    )

    monkeypatch.setattr(
        service,
        "_executeProtocolWorkflowAll",
        executeWorkflowAll,
    )

    monkeypatch.setattr(
        projectServiceModule,
        (
            "RuntimeProtocol"
            "WorkflowExecutionService"
        ),
        FakeWorkflowExecutionService,
    )

    result = (
        service
        .executeProtocolWorkflow(
            mapper=mapper,
            projectId=1,
            protocolId=500,
            protocolClassName=(
                "ProtClass"
            ),
            params={
                "threshold": 0.5,
            },
            mode="restart",
            scope="all",
            currentUserId=7,
        )
    )

    assert result is expectedResult

    assert executionIdCalls == [{
        "currentUserId": 7,
        "executionId": None,
    }]

    assert len(
        workflowAllCalls
    ) == 1

    workflowAllCall = (
        workflowAllCalls[0]
    )

    assert (
        workflowAllCall["mapper"]
        is mapper
    )

    assert (
        workflowAllCall["projectId"]
        == 1
    )

    assert (
        workflowAllCall["protocolId"]
        == 500
    )

    assert (
        workflowAllCall["mode"]
        == "restart"
    )

    assert (
        workflowAllCall[
            "currentUserId"
        ]
        == 7
    )

    assert (
        workflowAllCall[
            "executionId"
        ]
        == "workflow-execution-123"
    )


def test_LaunchPostgresqlContinueSubworkflowForwardsExecutionMetadata(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    launchCalls = []

    expectedResult = {
        "postgresqlRuntimeContinue": True,
    }

    class FakeContinueLauncherService:
        def launchContinueSubworkflow(
                self,
                **kwargs,
        ):
            launchCalls.append(
                kwargs
            )

            return expectedResult

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimePostgresqlContinueLauncherService",
        FakeContinueLauncherService,
    )

    result = (
        service
        ._launchPostgresqlContinueSubworkflow(
            mapper=mapper,
            projectId=1,
            plan={
                "errors": [],
                "entries": [],
            },
            deletePersistedProtocolOutputsForRuntimeProtocolsCallback=(
                lambda **kwargs: {}
            ),
            clearPostgresqlChildInputRefObjectIdsForOutputProtocolsCallback=(
                lambda **kwargs: {}
            ),
            currentUserId=7,
            executionId=(
                "workflow-execution-123"
            ),
        )
    )

    assert result is expectedResult

    assert len(
        launchCalls
    ) == 1

    launchCall = launchCalls[0]

    assert (
        launchCall["mapper"]
        is mapper
    )

    assert (
        launchCall["projectId"]
        == 1
    )

    assert (
        launchCall["currentProject"]
        is service.currentProject
    )

    assert (
        launchCall["currentUserId"]
        == 7
    )

    assert (
        launchCall["executionId"]
        == "workflow-execution-123"
    )


def test_PreserveStoredProtocolParamsKeepsScalarPointerRuntimeValue(
        projectServiceModule,
):
    class ScalarPointerParam:
        allowsPointers = True

    class ProtocolStub:
        def getParam(self, name):
            if name == "boxSize":
                return ScalarPointerParam()

            return None

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    context = {
        "values": {
            "boxSize": "421.boxsize",
            "threshold": 0.5,
        },
        "info": {},
    }

    storedRow = {
        "params": {
            "boxSize": 1000005,
            "threshold": 0.8,
        },
    }

    result = (
        service
        ._preserveStoredProtocolParamsInRuntimeContext(
            protocolContext=context,
            storedRow=storedRow,
            protocol=ProtocolStub(),
        )
    )

    assert result["values"]["boxSize"] == "421.boxsize"
    assert result["values"]["threshold"] == 0.8


def test_PrepareProtocolContextForPersistenceStoresScalarValue(
        projectServiceModule,
):
    class ScalarPointerParam:
        allowsPointers = True

    pointedValue = Integer(
        256
    )

    boxSize = Integer(
        64
    )

    boxSize.setPointer(
        Pointer(
            pointedValue
        )
    )

    class ProtocolStub:
        def __init__(self):
            self.boxSize = boxSize

        def getParam(self, name):
            if name == "boxSize":
                return ScalarPointerParam()

            return None

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    uiContext = {
        "values": {
            "boxSize": "421.boxsize",
        },
        "info": {},
    }

    persistenceContext = (
        service
        ._prepareProtocolContextForPersistence(
            protocolContext=uiContext,
            protocol=ProtocolStub(),
        )
    )

    assert (
        uiContext["values"]["boxSize"]
        == "421.boxsize"
    )

    assert (
        persistenceContext[
            "values"
        ][
            "boxSize"
        ]
        == 256
    )



def test_BuildExternalViewerDescriptorMarksMissingChimeraUnavailable(
        service,
        monkeypatch,
        tmp_path,
):
    chimeraModule = importlib.import_module(
        "pwem.viewers.viewer_chimera"
    )
    missingProgram = tmp_path / "missing" / "ChimeraX"

    monkeypatch.setattr(
        chimeraModule.Chimera,
        "getProgram",
        classmethod(
            lambda cls: str(missingProgram)
        ),
    )

    descriptor = service._buildExternalViewerDescriptor(
        chimeraModule.ChimeraViewer
    )

    assert descriptor["available"] is False
    assert "ChimeraX executable not found" in descriptor["reason"]


def test_BuildExternalViewerDescriptorMarksExecutableChimeraAvailable(
        service,
        monkeypatch,
        tmp_path,
):
    chimeraModule = importlib.import_module(
        "pwem.viewers.viewer_chimera"
    )
    program = tmp_path / "ChimeraX"
    program.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    program.chmod(0o755)

    monkeypatch.setattr(
        chimeraModule.Chimera,
        "getProgram",
        classmethod(
            lambda cls: str(program)
        ),
    )

    descriptor = service._buildExternalViewerDescriptor(
        chimeraModule.ChimeraViewer
    )

    assert descriptor["available"] is True
    assert descriptor["reason"] is None


def test_BuildExternalViewerDescriptorMarksInvalidPluginViewerUnavailable(
        service,
):
    class FakePlugin:
        def validateInstallation(self):
            return ["External program is not installed"]

    class FakePluginViewer:
        _label = "Plugin viewer"
        _plugin = FakePlugin()

    FakePluginViewer.__module__ = "fakeplugin.viewers"

    descriptor = service._buildExternalViewerDescriptor(
        FakePluginViewer
    )

    assert descriptor["available"] is False
    assert descriptor["reason"] == (
        "fakeplugin is not available: "
        "External program is not installed"
    )


def test_BuildExternalViewerDescriptorMarksValidPluginViewerAvailable(
        service,
):
    class FakePlugin:
        def validateInstallation(self):
            return []

    class FakePluginViewer:
        _label = "Plugin viewer"
        _plugin = FakePlugin()

    FakePluginViewer.__module__ = "fakeplugin.viewers"

    descriptor = service._buildExternalViewerDescriptor(
        FakePluginViewer
    )

    assert descriptor["available"] is True
    assert descriptor["reason"] is None


def test_ListExternalViewersOmitsUnavailableViewers(
        service,
        monkeypatch,
):
    class AvailableViewer:
        _label = "Available"

    class UnavailableViewer:
        _label = "Unavailable"

    monkeypatch.setattr(
        service,
        "_getProtocolOutputObject",
        lambda **kwargs: (
            object(),
            object(),
        ),
    )
    monkeypatch.setattr(
        service,
        "_resolveExternalViewerTargetObject",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr(
        service,
        "_findExternalViewerClasses",
        lambda targetObj: [
            UnavailableViewer,
            AvailableViewer,
        ],
    )
    monkeypatch.setattr(
        service,
        "_getExternalViewerAvailability",
        lambda viewerClass: (
            (False, "Program not installed")
            if viewerClass is UnavailableViewer
            else (True, None)
        ),
    )

    viewers = service.listExternalViewers(
        protocolId=1,
        outputName="outputVolumes",
    )

    assert [
        viewer["className"]
        for viewer in viewers
    ] == [
        "AvailableViewer",
    ]


def test_LaunchExternalViewerRejectsUnavailableViewer(
        service,
        monkeypatch,
):
    class UnavailableViewer:
        _label = "Unavailable"

    monkeypatch.setattr(
        service,
        "_getProtocolOutputObject",
        lambda **kwargs: (
            object(),
            object(),
        ),
    )
    monkeypatch.setattr(
        service,
        "_resolveExternalViewerTargetObject",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr(
        service,
        "_findExternalViewerClasses",
        lambda targetObj: [
            UnavailableViewer,
        ],
    )
    monkeypatch.setattr(
        service,
        "_getExternalViewerAvailability",
        lambda viewerClass: (
            False,
            "Program not installed",
        ),
    )

    with pytest.raises(HTTPException) as error:
        service.launchExternalViewer(
            protocolId=1,
            outputName="outputVolumes",
            viewerId="unavailable",
        )

    assert error.value.status_code == 409
    assert error.value.detail == "Program not installed"

def test_ApplyParamsToProtocolUsesDetachedPostgresqlOutputForFormPointers(
        monkeypatch,
):
    import importlib
    from types import SimpleNamespace

    projectServiceModule = importlib.import_module(
        "app.backend.api.services.project_service"
    )

    saveServiceModule = importlib.import_module(
        "app.backend.runtime.protocol_save_service"
    )

    class FakePointerParam:
        def __init__(self):
            self.label = SimpleNamespace(
                get=lambda: "Input coordinates"
            )
            self.default = SimpleNamespace(
                set=lambda value: None
            )

    class FakeMultiPointerParam:
        pass

    class FakeRelationParam:
        pass

    class FakePointer:
        def __init__(
                self,
                value=None,
                extended=None,
        ):
            self.value = value
            self.extended = extended

        def set(self, value):
            self.value = value

        def setExtended(self, value):
            self.extended = value

        def getExtended(self):
            return self.extended

        def getObjValue(self):
            return self.value

        def get(self):
            if not self.extended:
                return self.value

            return getattr(
                self.value,
                self.extended,
                None,
            )

    monkeypatch.setattr(
        saveServiceModule,
        "PointerParam",
        FakePointerParam,
    )

    monkeypatch.setattr(
        saveServiceModule,
        "MultiPointerParam",
        FakeMultiPointerParam,
    )

    monkeypatch.setattr(
        saveServiceModule,
        "RelationParam",
        FakeRelationParam,
    )

    monkeypatch.setattr(
        saveServiceModule,
        "Pointer",
        FakePointer,
    )

    inputCoordinatesParam = FakePointerParam()

    class ProtocolStub:
        def getParam(self, name):
            if name == "inputCoordinates":
                return inputCoordinatesParam

            return None

    protocol = ProtocolStub()

    parentProtocol = SimpleNamespace(
        getObjId=lambda: 3170,
    )

    runtimeCoordinates = object()

    service = object.__new__(
        projectServiceModule.ProjectService
    )

    service._getParentProtocolForPointer = (
        lambda **kwargs: (
            3170,
            parentProtocol,
        )
    )

    service._resolveParentOutputForRuntimePointer = (
        lambda **kwargs: {
            "exists": True,
            "source": "postgresql",
            "hasRuntimeAttribute": False,
            "parentProtocolReadOnly": True,
            "outputInfo": {
                "exists": True,
                "kind": "set",
                "setId": 81,
                "runtimeObjectId": 901,
                "outputName": "outputCoordinates_Full",
                "className": "SetOfCoordinates",
            },
        }
    )

    resolvedRuntimeIds = []

    def resolveRuntimeInputObject(runtimeObjectId):
        resolvedRuntimeIds.append(
            runtimeObjectId
        )
        return runtimeCoordinates

    service._resolvePostgresqlRuntimeInputObject = (
        resolveRuntimeInputObject
    )

    class MapperStub:
        db = object()

        def getProjectProtocolByProtocolId(
                self,
                projectId,
                protocolId,
        ):
            assert projectId == 12
            assert str(protocolId) == "3170"

            return {
                "id": 77,
                "protocolId": "3170",
            }

    errors = service.applyParamsToProtocol(
        mapper=MapperStub(),
        projectId=12,
        protocol=protocol,
        params={
            "inputCoordinates":
                "3170.outputCoordinates_Full",
        },
    )

    assert errors == []

    assert resolvedRuntimeIds == [
        901,
    ]

    assert hasattr(
        protocol,
        "inputCoordinates",
    )

    assert (
        protocol.inputCoordinates.get()
        is runtimeCoordinates
    )

    assert (
        protocol.inputCoordinates.getExtended()
        in (
            None,
            "",
        )
    )

def _configureNumericProtocolIdCollision(service, mapper):
    selectedProtocol = FakeProtocol(
        objId=10,
        className="ProtClass",
    )
    collidingProtocol = FakeProtocol(
        objId=99,
        className="ProtClass",
    )

    selectedProtocol.addParam(
        "iterations",
        FakeIntParam(
            label="Iterations",
        ),
    )
    collidingProtocol.addParam(
        "iterations",
        FakeIntParam(
            label="Iterations",
        ),
    )

    service.currentProject.protocols[10] = selectedProtocol
    service.currentProject.protocols[99] = collidingProtocol

    # Numeric collision:
    # - PostgreSQL row id=10 belongs to Scipion protocolId=99.
    # - The graph/UI protocolId=10 belongs to PostgreSQL row id=500.
    mapper.db.runtimeProtocolIdByDbId[10] = 99
    mapper.db.runtimeProtocolIdByDbId[500] = 10

    return selectedProtocol, collidingProtocol


def _patchCollisionSubworkflowRepository(
        projectServiceModule,
        monkeypatch,
        expectedRootProtocolDbId=500,
):
    calls = []

    class CollisionProtocolGraphRepository:
        def loadSubworkflowRows(
                self,
                mapper,
                projectId,
                rootProtocolDbId,
        ):
            calls.append({
                "mapper": mapper,
                "projectId": projectId,
                "rootProtocolDbId": rootProtocolDbId,
            })

            assert rootProtocolDbId == expectedRootProtocolDbId

            return [
                {
                    "protocolId": "10",
                    "level": 0,
                },
            ]

    monkeypatch.setattr(
        projectServiceModule,
        "ProtocolGraphRepository",
        CollisionProtocolGraphRepository,
    )

    return calls


def test_SaveProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        service,
        mapper,
        monkeypatch,
):
    patchRuntimeParamCasting(
        monkeypatch
    )

    patchPostgresqlSaveRuntime(
        monkeypatch,
        service,
    )

    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    savedProtocol, errors = service.saveProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        protocolClassName="ProtClass",
        params={
            "iterations": "7",
        },
        setToSave=False,
        validateParams=False,
        protocolIdIsScipionId=True,
    )

    assert errors == []
    assert savedProtocol is selectedProtocol
    assert selectedProtocol.attributeValues["iterations"] == 7
    assert "iterations" not in collidingProtocol.attributeValues


def test_RenameProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        service,
        mapper,
):
    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    service.renameProtocol(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        newName="Selected protocol",
        newComment="selected",
        protocolIdIsScipionId=True,
    )

    assert selectedProtocol.runName.get() == "Selected protocol"
    assert selectedProtocol._objComment == "selected"
    assert collidingProtocol.runName.get() == ""
    assert collidingProtocol._objComment.get() == ""


def test_DuplicateProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    class CollisionDuplicateService:
        def duplicatePostgresqlRuntimeProtocols(
                self,
                **kwargs,
        ):
            resolved = kwargs[
                "getScipionProtocolForRuntimeCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=10,
            )

            assert resolved is selectedProtocol

            return {
                "status": 0,
                "errors": [],
                "duplicated": [],
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolDuplicateService",
        CollisionDuplicateService,
    )

    result = service.duplicateProtocol(
        mapper=mapper,
        projectId=1,
        protocols=[
            type(
                "DuplicateItem",
                (),
                {
                    "id": 10,
                },
            )(),
        ],
        protocolIdIsScipionId=True,
    )

    assert result["status"] == 0
    assert result["errors"] == []


def test_DeleteProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    class CollisionDeleteService:
        def deleteProtocols(
                self,
                **kwargs,
        ):
            resolved = kwargs[
                "getScipionProtocolForRuntimeCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=10,
            )

            assert resolved is selectedProtocol

            return {
                "status": 0,
                "errors": [],
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolDeleteService",
        CollisionDeleteService,
    )

    result = service.deleteProtocol(
        mapper=mapper,
        projectId=1,
        protocols=[
            10,
        ],
        protocolIdIsScipionId=True,
    )

    assert result["status"] == 0
    assert result["errors"] == []


def test_StopProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    class CollisionStopService:
        def stopProtocols(
                self,
                **kwargs,
        ):
            resolved = kwargs[
                "getScipionProtocolForRuntimeCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=10,
            )

            assert resolved is selectedProtocol

            return {
                "status": 0,
                "errors": [],
                "postgresqlRuntimeStop": True,
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolStopService",
        CollisionStopService,
    )

    result = service.stopProtocol(
        mapper=mapper,
        projectId=1,
        protocolIds=[
            10,
        ],
        protocolIdIsScipionId=True,
    )

    assert result["status"] == 0
    assert result["errors"] == []


def test_RestartProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    repositoryCalls = (
        _patchCollisionSubworkflowRepository(
            projectServiceModule,
            monkeypatch,
        )
    )

    class CollisionRestartService:
        def restartProtocolSubworkflow(
                self,
                **kwargs,
        ):
            workflow = kwargs[
                "getPostgresqlRuntimeSubworkflowCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=kwargs["protocolId"],
            )

            assert workflow["10"][0] is selectedProtocol

            return {
                "status": 0,
                "errors": [],
                "postgresqlRuntimeRestart": True,
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolRestartService",
        CollisionRestartService,
    )

    result = service.restartProtocolAll(
        mapper=mapper,
        projectId=1,
        protocolId=10,
    )

    assert result["status"] == 0
    assert repositoryCalls[0]["rootProtocolDbId"] == 500


def test_ContinueProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    repositoryCalls = (
        _patchCollisionSubworkflowRepository(
            projectServiceModule,
            monkeypatch,
        )
    )

    class CollisionContinueService:
        def continueProtocolSubworkflow(
                self,
                **kwargs,
        ):
            workflow = kwargs[
                "getPostgresqlRuntimeSubworkflowCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=kwargs["protocolId"],
            )

            assert workflow["10"][0] is selectedProtocol

            return {
                "status": 0,
                "errors": [],
                "postgresqlRuntimeContinue": True,
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolContinueService",
        CollisionContinueService,
    )

    result = service.continueProtocolAll(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        currentUserId=1,
    )

    assert result["status"] == 0
    assert repositoryCalls[0]["rootProtocolDbId"] == 500


def test_ResetProtocolUsesSelectedScipionIdUnderNumericIdCollision(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, _ = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    repositoryCalls = (
        _patchCollisionSubworkflowRepository(
            projectServiceModule,
            monkeypatch,
        )
    )

    class CollisionResetService:
        def resetProtocolSubworkflow(
                self,
                **kwargs,
        ):
            workflow = kwargs[
                "getPostgresqlRuntimeSubworkflowCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=kwargs["protocolId"],
            )

            assert workflow["10"][0] is selectedProtocol

            return {
                "status": 0,
                "errors": [],
                "postgresqlRuntimeReset": True,
            }

    monkeypatch.setattr(
        projectServiceModule,
        "RuntimeProtocolResetService",
        CollisionResetService,
    )

    result = service.resetProtocolFrom(
        mapper=mapper,
        projectId=1,
        protocolId=10,
    )

    assert result["status"] == 0
    assert repositoryCalls[0]["rootProtocolDbId"] == 500

def test_GetScipionProtocolForRuntimeKeepsDbIdCompatibilityUnderNumericIdCollision(
        service,
        mapper,
):
    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    resolved = (
        service
        ._getScipionProtocolForRuntime(
            mapper=mapper,
            projectId=1,
            protocolId=10,
        )
    )

    assert resolved is collidingProtocol
    assert resolved is not selectedProtocol


def test_GetScipionProtocolByScipionIdUsesSelectedProtocolUnderNumericIdCollision(
        service,
        mapper,
):
    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    resolved = (
        service
        ._getScipionProtocolByScipionId(
            protocolId=10,
        )
    )

    assert resolved is selectedProtocol
    assert resolved is not collidingProtocol


def test_GetNextProtocolSuggestionsUsesScipionIdWhenRouteIdentityIsExplicit(
        projectServiceModule,
        service,
        mapper,
        monkeypatch,
):
    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    class CollisionSuggestionsService:
        def getNextProtocolSuggestions(
                self,
                **kwargs,
        ):
            return kwargs[
                "getScipionProtocolForRuntimeCallback"
            ](
                mapper=kwargs["mapper"],
                projectId=kwargs["projectId"],
                protocolId=kwargs["protocolId"],
            )

    monkeypatch.setattr(
        projectServiceModule,
        "ProtocolSuggestionsService",
        CollisionSuggestionsService,
    )

    resolved = service.getNextProtocolSuggestions(
        mapper=mapper,
        projectId=1,
        protocolId=10,
        protocolIdIsScipionId=True,
    )

    assert resolved is selectedProtocol
    assert resolved is not collidingProtocol


def test_ResolveRuntimeProtocolsForExportUsesScipionIdWhenRouteIdentityIsExplicit(
        service,
        mapper,
):
    selectedProtocol, collidingProtocol = (
        _configureNumericProtocolIdCollision(
            service,
            mapper,
        )
    )

    resolved = service._resolveRuntimeProtocolsForExport(
        mapper=mapper,
        projectId=1,
        protocolIds=[10],
        protocolIdIsScipionId=True,
    )

    assert resolved == [selectedProtocol]
    assert resolved != [collidingProtocol]

def test_PostgresqlReaderStrictScipionIdDoesNotFallbackToDatabaseId(
        service,
        monkeypatch,
):
    monkeypatch.setattr(
        service,
        "_resolvePostgresqlProtocolDbIdFromScipionProtocolId",
        lambda **kwargs: None,
    )

    with pytest.raises(HTTPException) as error:
        service._resolvePostgresqlReaderProtocolId(
            mapper=object(),
            projectId=1,
            protocolId=10,
            protocolIdIsScipionId=True,
        )

    assert error.value.status_code == 404


def test_PostgresqlExternalViewerBackgroundPreservesScipionIdentity(
        projectServiceModule,
        service,
        monkeypatch,
):
    databaseModule = importlib.import_module(
        "app.backend.database"
    )

    calls = []

    class FakeDb:
        def close(self):
            pass

    class FakeMapper:
        db = FakeDb()

    class FakeProject:
        def closeMapper(self):
            pass

    class FakeBackgroundService:
        def __init__(self):
            self.currentProject = FakeProject()

        def _loadPostgresqlRuntimeProject(
                self,
                **kwargs,
        ):
            calls.append({
                "load": dict(kwargs),
            })

        def _getProtocolOutputObject(
                self,
                **kwargs,
        ):
            calls.append({
                "output": dict(kwargs),
            })
            return object(), object()

        def _resolveExternalViewerTargetObject(
                self,
                **kwargs,
        ):
            return object()

        def _runExternalViewer(
                self,
                **kwargs,
        ):
            calls.append({
                "run": dict(kwargs),
            })

    monkeypatch.setattr(
        databaseModule,
        "getMapper",
        lambda: FakeMapper(),
    )
    monkeypatch.setattr(
        projectServiceModule,
        "ProjectService",
        FakeBackgroundService,
    )

    service._safeRunPostgresqlExternalViewer(
        viewerClass=object(),
        protocolId=10,
        outputName="outputVolumes",
        objectId=None,
        objectKind=None,
        projectId=1,
        projectPath="/tmp/project",
        descriptor={
            "id": "viewer",
            "className": "Viewer",
        },
        protocolIdIsScipionId=True,
    )

    outputCall = next(
        item["output"]
        for item in calls
        if "output" in item
    )

    assert outputCall["protocolId"] == 10
    assert outputCall["protocolIdIsScipionId"] is True


def test_RelaunchingASubworkflowWithoutAQueueKeepsTheStoredQueue(projectServiceModule):
    """The assistant relaunches from a protocol sending no queue: the protocol must keep the one it has."""
    class QueuedProtocol:
        queueParams = ["debug", {"GPU_COUNT": "1"}]

        def useQueue(self):
            return True

        def setQueueParams(self, value):
            self.queueParams = value

        def getObjId(self):
            return 25

    protocol = QueuedProtocol()
    service = object.__new__(projectServiceModule.ProjectService)
    service.saveProtocol = lambda *args, **kwargs: (protocol, [])

    result = service._prepareProtocolWorkflowRoot(object(), 7, "25", "ProtMotionCorr", {})

    assert result == {"protocolId": "25", "persisted": False}
    assert protocol.queueParams == ["debug", {"GPU_COUNT": "1"}]


class _FakeAtomStruct:
    def __init__(self, objId, fileName):
        self._objId = objId
        self._fileName = fileName

    def getObjId(self):
        return self._objId

    def getFileName(self):
        return self._fileName


class _FakeSetOfAtomStructs:
    def __init__(self, items):
        self._items = items

    def __iter__(self):
        return iter(self._items)

    def getItem(self, *args):
        return None


def test_ExternalViewersOpenTheAtomicModelChosenInItsViewer(service):
    """The atomic model viewer sends the Scipion id of the model it shows, or none for a single model."""
    single = _FakeAtomStruct(1, "model.pdb")
    assert service._resolveExternalViewerTargetObject(outputObj=single, objectId=None, objectKind="atomstruct") is single

    first, second = _FakeAtomStruct(4, "a.cif"), _FakeAtomStruct(7, "b.cif")
    models = _FakeSetOfAtomStructs([first, second])
    assert service._resolveExternalViewerTargetObject(outputObj=models, objectId="7", objectKind="atomstruct") is second
