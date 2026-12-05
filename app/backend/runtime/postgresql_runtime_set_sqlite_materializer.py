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
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import traceback
import uuid
import weakref
from datetime import datetime, timedelta
from collections.abc import Mapping
from typing import Any, Dict, Optional, Type

from pyworkflow.object import Set as ScipionSet

logger = logging.getLogger(__name__)


class PostgresqlRuntimeSetSqliteMaterializer:
    """
    Create worker-local SQLite compatibility snapshots from PostgreSQL
    runtime Sets.

    PostgreSQL remains the only authoritative persistence. These files are
    disposable, isolated per consumer worker and refreshed at a stable path
    for legacy streaming protocols that cache Set.getFileName().

    See .ai/postgresql-runtime-compatibility.md before changing this class.
    """

    DIRECTORY_NAME = "postgresql-runtime-sets"
    COMPATIBILITY_BUILD_ATTRIBUTE = "_postgresqlCompatibilityBuild"

    _managedPathsLock = threading.RLock()
    _managedRuntimeSets = weakref.WeakValueDictionary()
    STREAMING_CURSOR_EPOCH = datetime(
        2000,
        1,
        1,
    )

    def __init__(self):
        # RLock allows a recursive call to reach our
        # explicit recursion guard instead of hanging
        # forever while waiting for the same thread.
        self._lock = threading.RLock()

        self._materializingSetIdentities = set()

    @classmethod
    def refreshManagedPath(
            cls,
            path: str,
    ) -> bool:
        if not path:
            return False

        managedPath = os.path.realpath(str(path))

        with cls._managedPathsLock:
            runtimeSet = cls._managedRuntimeSets.get(managedPath)

        if runtimeSet is None:
            return False

        materializer = getattr(
            runtimeSet,
            "_postgresqlSqliteMaterializer",
            None,
        )

        if materializer is None:
            with cls._managedPathsLock:
                cls._managedRuntimeSets.pop(managedPath, None)

            return False

        refreshedPath = materializer.materialize(runtimeSet)
        refreshedPath = os.path.realpath(str(refreshedPath))

        if refreshedPath != managedPath:
            raise RuntimeError(
                "PostgreSQL SQLite compatibility refresh "
                "changed its managed path. expected=%s actual=%s"
                % (
                    managedPath,
                    refreshedPath,
                )
            )

        return True

    def _registerManagedPath(
            self,
            runtimeSet: ScipionSet,
            materializedPath: str,
    ) -> None:
        managedPath = os.path.realpath(str(materializedPath))

        runtimeSet._postgresqlSqliteMaterializer = self

        with self._managedPathsLock:
            self._managedRuntimeSets[managedPath] = runtimeSet

    @classmethod
    def _getManagedRootDirectory(cls) -> str:
        return os.path.realpath(os.path.join(tempfile.gettempdir(), cls.DIRECTORY_NAME))

    @classmethod
    def _getCurrentWorkerDirectory(cls) -> str:
        return os.path.abspath(
            os.path.join(
                cls._getManagedRootDirectory(),
                "worker-%s" % os.getpid(),
            )
        )

    @classmethod
    def cleanupCurrentWorkerDirectory(cls) -> Dict[str, Any]:
        managedRoot = cls._getManagedRootDirectory()
        workerDirectory = cls._getCurrentWorkerDirectory()
        expectedDirectoryName = "worker-%s" % os.getpid()

        try:
            commonPath = os.path.commonpath(
                (
                    managedRoot,
                    workerDirectory,
                )
            )
        except ValueError as error:
            raise RuntimeError(
                "Could not validate PostgreSQL SQLite worker directory: %s"
                % workerDirectory
            ) from error

        if (
                commonPath != managedRoot
                or os.path.basename(workerDirectory) != expectedDirectoryName
        ):
            raise RuntimeError(
                "Refusing to clean an unexpected PostgreSQL SQLite "
                "worker directory: %s"
                % workerDirectory
            )

        with cls._managedPathsLock:
            managedPaths = []

            for managedPath in list(cls._managedRuntimeSets.keys()):
                try:
                    belongsToWorker = (
                        os.path.commonpath(
                            (
                                workerDirectory,
                                os.path.realpath(managedPath),
                            )
                        )
                        == workerDirectory
                    )
                except ValueError:
                    belongsToWorker = False

                if belongsToWorker:
                    managedPaths.append(managedPath)

        if not os.path.lexists(workerDirectory):
            with cls._managedPathsLock:
                for managedPath in managedPaths:
                    cls._managedRuntimeSets.pop(managedPath, None)

            return {
                "workerDirectory": workerDirectory,
                "removed": False,
                "deleted": [],
                "deletedCount": 0,
                "registryEntriesRemoved": len(managedPaths),
            }

        if os.path.islink(workerDirectory):
            raise RuntimeError(
                "Refusing to clean a symbolic PostgreSQL SQLite "
                "worker directory: %s"
                % workerDirectory
            )

        if not os.path.isdir(workerDirectory):
            raise RuntimeError(
                "PostgreSQL SQLite worker path is not a directory: %s"
                % workerDirectory
            )

        deletedPaths = sorted(
            os.path.join(rootPath, fileName)
            for rootPath, _, fileNames in os.walk(workerDirectory)
            for fileName in fileNames
        )

        shutil.rmtree(workerDirectory)

        with cls._managedPathsLock:
            for managedPath in managedPaths:
                cls._managedRuntimeSets.pop(managedPath, None)

        return {
            "workerDirectory": workerDirectory,
            "removed": True,
            "deleted": deletedPaths,
            "deletedCount": len(deletedPaths),
            "registryEntriesRemoved": len(managedPaths),
        }

    @classmethod
    def cleanupStaleWorkerDirectories(
            cls,
    ) -> Dict[str, Any]:
        managedRoot = (
            cls._getManagedRootDirectory()
        )

        if not os.path.isdir(
                managedRoot
        ):
            return {
                "managedRoot": managedRoot,
                "removedDirectories": [],
                "removedCount": 0,
            }

        currentPid = os.getpid()
        workerPattern = re.compile(
            r"^worker-(\d+)$"
        )

        removedDirectories = []

        for entryName in sorted(
                os.listdir(
                    managedRoot
                )
        ):
            match = workerPattern.match(
                entryName
            )

            if match is None:
                continue

            workerPid = int(
                match.group(1)
            )

            if workerPid == currentPid:
                continue

            workerDirectory = os.path.join(
                managedRoot,
                entryName,
            )

            if os.path.islink(
                    workerDirectory
            ):
                continue

            if not os.path.isdir(
                    workerDirectory
            ):
                continue

            processIsAlive = True

            try:
                os.kill(
                    workerPid,
                    0,
                )

            except ProcessLookupError:
                processIsAlive = False

            except PermissionError:
                processIsAlive = True

            except OSError:
                processIsAlive = True

            if processIsAlive:
                continue

            shutil.rmtree(
                workerDirectory
            )

            removedDirectories.append(
                workerDirectory
            )

        return {
            "managedRoot": managedRoot,
            "removedDirectories": (
                removedDirectories
            ),
            "removedCount": len(
                removedDirectories
            ),
        }

    def releaseRuntimeSet(
            self,
            runtimeSet: ScipionSet,
    ) -> Dict[str, Any]:
        materializedPath = getattr(
            runtimeSet,
            "_postgresqlMaterializedFileName",
            None,
        )

        runtimeSet._postgresqlMaterializedFileName = None
        runtimeSet._postgresqlMaterializedRevision = None

        if not materializedPath:
            return {
                "removed": False,
                "path": None,
                "reason": "not_materialized",
            }

        managedPath = os.path.realpath(
            str(materializedPath)
        )

        workerDirectory = self._getCurrentWorkerDirectory()

        try:
            belongsToCurrentWorker = (
                os.path.commonpath(
                    (
                        workerDirectory,
                        managedPath,
                    )
                )
                == workerDirectory
            )
        except ValueError:
            belongsToCurrentWorker = False

        if not belongsToCurrentWorker:
            return {
                "removed": False,
                "path": managedPath,
                "reason": "outside_current_worker",
            }

        with self._lock:
            with self._managedPathsLock:
                registeredRuntimeSet = self._managedRuntimeSets.get(
                    managedPath
                )

                if registeredRuntimeSet is not runtimeSet:
                    return {
                        "removed": False,
                        "path": managedPath,
                        "reason": "not_owned",
                    }

                self._managedRuntimeSets.pop(
                    managedPath,
                    None,
                )

            self._removeSqliteFiles(
                managedPath
            )

        return {
            "removed": True,
            "path": managedPath,
            "reason": None,
        }

    def materialize(
            self,
            runtimeSet: ScipionSet,
    ) -> str:
        runtimeSetIdentity = id(
            runtimeSet
        )

        with self._lock:
            if runtimeSetIdentity in self._materializingSetIdentities:
                runtimeInfo = self._getRuntimeInfo(runtimeSet)

                raise RuntimeError(
                    "Recursive PostgreSQL SQLite "
                    "materialization detected. "
                    "className=%s setId=%s tableId=%s"
                    % (
                        runtimeSet.getClassName(),
                        runtimeInfo.get("setId"),
                        runtimeInfo.get("tableId"),
                    )
                )

            self._refreshRuntimeSetState(runtimeSet)

            cachedPath = self._getCachedPath(runtimeSet)
            sourceRevision = self._getSourceRevision(runtimeSet)

            cachedRevision = getattr(
                runtimeSet,
                "_postgresqlMaterializedRevision",
                None,
            )

            if (
                    cachedPath is not None
                    and (
                        sourceRevision is None
                        or cachedRevision == sourceRevision
                    )
            ):
                return cachedPath

            self._materializingSetIdentities.add(runtimeSetIdentity)

            materializedPath = None
            targetSet = None
            startedAt = time.perf_counter()

            try:
                # Rebuild stale snapshots at the same worker-local
                # path. This avoids accumulating obsolete SQLite files
                # and preserves the filename expected by streaming code.
                materializedPath = (
                        cachedPath
                        or self._buildMaterializedPath(
                    runtimeSet
                )
                )

                os.makedirs(
                    os.path.dirname(
                        materializedPath
                    ),
                    exist_ok=True,
                )

                self._removeSqliteFiles(
                    materializedPath
                )

                classes = self._getRuntimeClasses(
                    runtimeSet
                )

                nativeSetClass = (
                    self._getNativeSetClass(
                        runtimeSet
                    )
                )

                targetSet = self._openSet(
                    setClass=nativeSetClass,
                    fileName=materializedPath,
                    classes=classes,
                )

                self._copySetMetadata(
                    runtimeSet,
                    targetSet,
                )

                self._copySetItems(
                    runtimeSet,
                    targetSet,
                    classes,
                )

                targetSet.write()
                targetSet.close()
                targetSet = None

                self._rememberMaterializedPath(
                    runtimeSet,
                    materializedPath,
                    sourceRevision=(
                        sourceRevision
                    ),
                )

                self._logMaterialization(
                    runtimeSet,
                    seconds=time.perf_counter() - startedAt,
                    refreshed=cachedPath is not None,
                )

                return materializedPath

            except Exception:
                if targetSet is not None:
                    try:
                        targetSet.close()
                    except Exception:
                        pass

                self._removeSqliteFiles(
                    materializedPath
                )

                raise

            finally:
                self._materializingSetIdentities.discard(
                    runtimeSetIdentity
                )

    def _getSourceRevision(
            self,
            runtimeSet: ScipionSet,
    ):
        runtimeChecker = getattr(
            runtimeSet,
            "isPostgresqlRuntimeOutput",
            None,
        )

        if (
                not callable(
                    runtimeChecker
                )
                or not runtimeChecker()
        ):
            return None

        mapper = runtimeSet._getMapper()

        revisionGetter = getattr(
            mapper,
            "getRevisionToken",
            None,
        )

        if callable(
                revisionGetter
        ):
            return revisionGetter()

        # Safe fallback while loading an object created by
        # older runtime mapper code.
        return (
            "fallback",
            int(
                mapper.count()
            ),
            int(
                mapper.maxId()
            ),
        )

    @staticmethod
    def _refreshRuntimeSetState(
            runtimeSet: ScipionSet,
    ) -> None:
        refresher = getattr(
            runtimeSet,
            "refreshPostgresqlRuntimeState",
            None,
        )

        if callable(
                refresher
        ):
            refresher()

    def _getCachedPath(
            self,
            runtimeSet: ScipionSet,
    ) -> Optional[str]:
        cachedPath = getattr(
            runtimeSet,
            "_postgresqlMaterializedFileName",
            None,
        )

        if not cachedPath:
            return None

        cachedPath = os.path.realpath(
            str(cachedPath)
        )

        # Never accept a cached path located in Runs/,
        # project root, extra/, or any other persistent
        # project directory.
        if not self._isManagedTemporaryPath(
                cachedPath
        ):
            logger.warning(
                "Ignoring persistent SQLite compatibility "
                "path for PostgreSQL runtime Set. "
                "className=%s path=%s",
                runtimeSet.getClassName(),
                cachedPath,
            )

            return None

        if not os.path.isfile(
                cachedPath
        ):
            return None

        return cachedPath

    def _isManagedTemporaryPath(
            self,
            path: str,
    ) -> bool:
        if not path:
            return False

        managedRoot = self._getManagedRootDirectory()

        candidatePath = os.path.realpath(
            str(path)
        )

        try:
            return (
                    os.path.commonpath(
                        (
                            managedRoot,
                            candidatePath,
                        )
                    )
                    == managedRoot
            )

        except ValueError:
            # Different drives or incompatible paths.
            return False

    def _rememberMaterializedPath(
            self,
            runtimeSet: ScipionSet,
            materializedPath: str,
            sourceRevision=None,
    ) -> None:
        materializedPath = str(
            materializedPath
        )

        runtimeSet._postgresqlMaterializedFileName = (
            materializedPath
        )

        runtimeSet._postgresqlMaterializedRevision = (
            sourceRevision
        )

        self._registerManagedPath(
            runtimeSet=runtimeSet,
            materializedPath=materializedPath,
        )

    def _openSet(
            self,
            setClass: Type,
            fileName: str,
            classes: Dict[str, Type],
            prefix: str = "",
    ) -> ScipionSet:
        targetSet = setClass()
        self._setClassesDict(targetSet, classes)

        mapperPath = getattr(targetSet, "_mapperPath", None)
        if mapperPath is None:
            raise RuntimeError(
                "Scipion Set %s does not expose _mapperPath"
                % setClass.__name__
            )

        mapperPath.set("%s, %s" % (fileName, prefix))

        setattr(
            targetSet,
            self.COMPATIBILITY_BUILD_ATTRIBUTE,
            True,
        )

        try:
            targetSet.load()
        finally:
            targetSet.__dict__.pop(
                self.COMPATIBILITY_BUILD_ATTRIBUTE,
                None,
            )

        return targetSet

    # Frames of the Set machinery itself; the requester is the first other one.
    _REQUESTER_SKIPPED_FILES = (
        "/app/backend/runtime/postgresql_runtime_set_sqlite_materializer.py",
        "/app/backend/runtime/postgresql_runtime_set_factory.py",
        "/app/backend/runtime/postgresql_output_set_adapter.py",
        "/app/backend/runtime/set_file_references.py",
        "/pyworkflow/object.py",
        "/pyworkflow/mapper/",
        "/contextlib.py",
    )

    @classmethod
    def _describeRequester(cls) -> str:
        """Nearest calling code outside the Set machinery, e.g. a protocol line."""
        for frame in reversed(traceback.extract_stack()[:-2]):
            fileName = frame.filename.replace(os.sep, "/")
            if not any(part in fileName for part in cls._REQUESTER_SKIPPED_FILES):
                shortName = "/".join(fileName.split("/")[-2:])
                return "%s:%s in %s" % (shortName, frame.lineno, frame.name)
        return "unknown code"

    def _logMaterialization(self, runtimeSet: ScipionSet, seconds: float, refreshed: bool) -> None:
        """One line per file actually written, so remaining requesters show up in run logs."""
        runtimeInfo = self._getRuntimeInfo(runtimeSet)
        try:
            itemsCount = runtimeSet.getSize()
        except Exception:
            itemsCount = None
        getObjName = getattr(runtimeSet, "getObjName", None)
        logger.info(
            "%s a file copy of %s '%s' (setId=%s tableId=%s, %s items) in %.2fs, requested by %s",
            "Refreshed" if refreshed else "Wrote",
            runtimeSet.getClassName(),
            (getObjName() if callable(getObjName) else "") or "",
            runtimeInfo.get("setId"),
            runtimeInfo.get("tableId"),
            itemsCount,
            seconds,
            self._describeRequester(),
        )

    def _copySetMetadata(
            self,
            sourceSet: ScipionSet,
            targetSet: ScipionSet,
    ) -> None:
        targetSet.copy(
            sourceSet,
            copyId=True,
            ignoreAttrs=[
                "_mapperPath",
                "_size",
                "_objParent",
            ],
        )
        self._copyEnabled(sourceSet, targetSet)

        getObjName = getattr(sourceSet, "getObjName", None)
        setName = getattr(targetSet, "setName", None)
        if callable(getObjName) and callable(setName):
            objName = getObjName()
            if objName:
                setName(str(objName))

    def _copySetItems(
            self,
            sourceSet: ScipionSet,
            targetSet: ScipionSet,
            classes: Dict[str, Type],
    ) -> None:
        sourceClasses = self._getRuntimeClasses(sourceSet) or classes
        itemSchema = self._getPersistedItemSchema(sourceSet, targetSet, sourceClasses)
        # The persisted schema item is never appended, so its attribute tree
        # can be planned once instead of walked again for every item.
        persistedSchema = itemSchema is not None
        schemaPlan = None
        deferredCreations = 0
        if itemSchema is not None:
            # SQLite fixes its columns at the first insert. Seed all persisted
            # paths before copying a first item that may omit optional fields.
            mapper = targetSet._getMapper()
            if getattr(mapper, "doCreateTables", False):
                itemSchema.setObjId(1)
                mapper.insert(itemSchema)
                mapper.delete(itemSchema)

        for sourceItem in self._iterSourceItems(sourceSet):
            targetItem = self._cloneItem(
                sourceItem,
                sourceClasses,
            )

            nestedSetItem = isinstance(
                sourceItem,
                ScipionSet,
            )

            if nestedSetItem:
                setattr(targetItem, self.COMPATIBILITY_BUILD_ATTRIBUTE, True)

            try:
                if not nestedSetItem:
                    if itemSchema is None:
                        itemSchema = targetItem
                    elif persistedSchema:
                        if schemaPlan is None:
                            schemaPlan = self._planMissingItemAttributes(itemSchema)
                        self._completeMissingItemAttributesFromPlan(targetItem, schemaPlan)
                    else:
                        self._completeMissingItemAttributes(
                            targetItem,
                            itemSchema,
                        )

                targetSet.append(targetItem)

                if not nestedSetItem and self._canDeferStableStreamingCreation(targetItem):
                    # Written for the whole table once all items are in.
                    deferredCreations += 1
                    continue

                self._setStableStreamingCreation(
                    targetItem=targetItem,
                    targetSet=targetSet,
                )

                if not nestedSetItem:
                    continue

                self._ensureNestedMapper(
                    targetParentSet=targetSet,
                    targetNestedSet=targetItem,
                    classes=sourceClasses,
                )

                self._copySetItems(
                    sourceSet=sourceItem,
                    targetSet=targetItem,
                    classes=sourceClasses,
                )

                targetItem.write(properties=False)
                targetSet.update(targetItem)

            finally:
                if nestedSetItem:
                    # Native tomography Sets may call load() from append().
                    # Keep that internal load outside the managed-path
                    # refresh mechanism while this snapshot is constructed.
                    targetItem._mapper = None
                    targetItem.__dict__.pop(
                        self.COMPATIBILITY_BUILD_ATTRIBUTE,
                        None,
                    )

        if deferredCreations:
            self._setTableStableStreamingCreations(targetSet)

        self._ensureSetSchema(
            sourceSet=sourceSet,
            targetSet=targetSet,
            classes=sourceClasses,
        )

    def _getPersistedItemSchema(self, sourceSet, targetSet, classes):
        sourceMapper = sourceSet._getMapper()
        getColumns = getattr(sourceMapper, "getItemSchemaColumns", None)
        if not callable(getColumns):
            return None
        columns = list(getColumns())
        if not columns:
            return None
        itemClass = self._resolveSetItemClass(sourceSet, targetSet, classes)
        if issubclass(itemClass, ScipionSet):
            # Nested Sets retain their existing mapper/append lifecycle.
            return None
        schemaItem = itemClass()
        for column in sorted(columns, key=lambda entry: entry["labelProperty"].count(".")):
            path = column["labelProperty"]
            current = schemaItem
            parts = path.split(".")
            for part in parts[:-1]:
                current = getattr(current, part, None)
                if current is None:
                    raise RuntimeError("Missing parent in PostgreSQL item schema: %s" % path)
            name = parts[-1]
            existingAttribute = getattr(current, name, None)
            attributeClass = classes.get(column["className"])
            if (existingAttribute is None or
                    (attributeClass is not None and not isinstance(existingAttribute, attributeClass))):
                if attributeClass is None:
                    raise RuntimeError("Unknown PostgreSQL item schema class: %s" % column["className"])
                setattr(current, name, attributeClass())
        return schemaItem

    def _completeMissingItemAttributes(
            self,
            targetItem,
            schemaItem,
    ) -> None:
        for attributeName, schemaAttribute in schemaItem.getAttributesToStore():
            targetAttribute = getattr(
                targetItem,
                attributeName,
                None,
            )

            if targetAttribute is None:
                targetAttribute = schemaAttribute.getClass()()
                setattr(
                    targetItem,
                    attributeName,
                    targetAttribute,
                )

            if schemaAttribute.isPointer():
                continue

            self._completeMissingItemAttributes(
                targetAttribute,
                schemaAttribute,
            )

    def _planMissingItemAttributes(self, schemaItem):
        """Attribute tree walked by _completeMissingItemAttributes."""
        return [
            (attributeName, schemaAttribute,
             None if schemaAttribute.isPointer()
             else self._planMissingItemAttributes(schemaAttribute))
            for attributeName, schemaAttribute in schemaItem.getAttributesToStore()
        ]

    def _completeMissingItemAttributesFromPlan(self, targetItem, plan) -> None:
        for attributeName, schemaAttribute, children in plan:
            targetAttribute = getattr(targetItem, attributeName, None)
            if targetAttribute is None:
                targetAttribute = schemaAttribute.getClass()()
                setattr(targetItem, attributeName, targetAttribute)
            if children is not None:
                self._completeMissingItemAttributesFromPlan(targetAttribute, children)

    @classmethod
    def _buildStableStreamingCreation(
            cls,
            itemId: int,
    ) -> str:
        itemId = int(itemId)

        if itemId < 0:
            raise ValueError(
                "Streaming item id cannot be negative."
            )

        try:
            creation = (
                cls.STREAMING_CURSOR_EPOCH
                + timedelta(
                    microseconds=itemId
                )
            )

        except OverflowError as error:
            raise ValueError(
                "Streaming item id is too large: %s"
                % itemId
            ) from error

        return creation.strftime(
            "%Y-%m-%d %H:%M:%S.%f"
        )

    # Largest id whose stable creation SQLite and Python format identically.
    MAX_TABLE_CREATION_ITEM_ID = 10 ** 15

    def _canDeferStableStreamingCreation(self, targetItem) -> bool:
        itemId = targetItem.getObjId()
        return (type(itemId) is int
                and 0 <= itemId <= self.MAX_TABLE_CREATION_ITEM_ID)

    def _setTableStableStreamingCreations(
            self,
            targetSet: ScipionSet,
    ) -> None:
        """Write every row's stable creation with one statement.

        The value depends only on the row id, so rows already written one by
        one keep the same text.
        """
        epochSeconds = int(
            (self.STREAMING_CURSOR_EPOCH - datetime(1970, 1, 1)).total_seconds()
        )
        sqliteDb = getattr(targetSet._getMapper(), "db", None)
        executeCommand = getattr(sqliteDb, "executeCommand", None)
        if not callable(executeCommand):
            raise RuntimeError(
                "SQLite compatibility mapper does not "
                "provide executeCommand()."
            )
        tablePrefix = str(getattr(sqliteDb, "tablePrefix", "") or "")
        executeCommand(
            "UPDATE %sObjects "
            "SET creation=strftime('%%Y-%%m-%%d %%H:%%M:%%S', %d + id / 1000000, 'unixepoch')"
            " || '.' || printf('%%06d', id %% 1000000)"
            % (tablePrefix, epochSeconds)
        )

    def _setStableStreamingCreation(
            self,
            targetItem,
            targetSet: ScipionSet,
    ) -> None:
        itemId = targetItem.getObjId()

        if itemId in (None, ""):
            raise RuntimeError(
                "Cannot create a stable SQLite "
                "streaming cursor without an object id."
            )

        creationText = (
            self
            ._buildStableStreamingCreation(
                int(itemId)
            )
        )

        mapper = targetSet._getMapper()
        sqliteDb = getattr(
            mapper,
            "db",
            None,
        )

        executeCommand = getattr(
            sqliteDb,
            "executeCommand",
            None,
        )

        if not callable(executeCommand):
            raise RuntimeError(
                "SQLite compatibility mapper does not "
                "provide executeCommand()."
            )

        tablePrefix = str(
            getattr(
                sqliteDb,
                "tablePrefix",
                "",
            )
            or ""
        )

        executeCommand(
            "UPDATE %sObjects "
            "SET creation=? "
            "WHERE id=?"
            % tablePrefix,
            (
                creationText,
                int(itemId),
            ),
        )

        targetItem.setObjCreation(
            creationText
        )

    def _iterSourceItems(
            self,
            sourceSet: ScipionSet,
    ):
        """
        Iterate PostgreSQL runtime Sets directly through their
        PostgreSQL mapper.

        Tomography Sets may override iterItems() and use
        getFileName() internally to resolve nested SQLite tables.
        Calling that method while materializing the same Set
        produces recursive materialization.
        """
        runtimeChecker = getattr(
            sourceSet,
            "isPostgresqlRuntimeOutput",
            None,
        )

        isPostgresqlRuntimeSet = (
            bool(
                runtimeChecker()
            )
            if callable(
                runtimeChecker
            )
            else False
        )

        if not isPostgresqlRuntimeSet:
            return sourceSet.iterItems()

        getMapper = getattr(
            sourceSet,
            "_getMapper",
            None,
        )

        if not callable(
                getMapper
        ):
            raise RuntimeError(
                "PostgreSQL runtime Set does not "
                "provide _getMapper(). "
                "className=%s objectId=%s"
                % (
                    sourceSet.getClassName(),
                    sourceSet.getObjId(),
                )
            )

        try:
            # Nested PostgreSQL Sets deliberately keep
            # _mapper=None until the first read.
            #
            # _getMapper() invokes the runtime load()
            # method and constructs the logical-table
            # mapper through _postgresqlMapperFactory.
            mapper = getMapper()

        except Exception as error:
            runtimeInfo = self._getRuntimeInfo(
                sourceSet
            )

            raise RuntimeError(
                "Could not lazily load PostgreSQL "
                "runtime Set mapper during SQLite "
                "compatibility materialization. "
                "className=%s objectId=%s "
                "setId=%s tableId=%s"
                % (
                    sourceSet.getClassName(),
                    sourceSet.getObjId(),
                    runtimeInfo.get(
                        "setId"
                    ),
                    runtimeInfo.get(
                        "tableId"
                    ),
                )
            ) from error

        if mapper is None:
            raise RuntimeError(
                "PostgreSQL runtime Set _getMapper() "
                "returned None during SQLite "
                "compatibility materialization. "
                "className=%s objectId=%s"
                % (
                    sourceSet.getClassName(),
                    sourceSet.getObjId(),
                )
            )

        selectAll = getattr(
            mapper,
            "selectAll",
            None,
        )

        if not callable(
                selectAll
        ):
            raise RuntimeError(
                "PostgreSQL runtime Set mapper does not "
                "provide selectAll(). "
                "className=%s mapperClass=%s"
                % (
                    sourceSet.getClassName(),
                    mapper.__class__.__name__,
                )
            )

        return selectAll(
            orderBy="id",
            direction="ASC",
            iterate=True,
        )

    def _ensureSetSchema(
            self,
            sourceSet: ScipionSet,
            targetSet: ScipionSet,
            classes: Dict[str, Type],
    ) -> None:
        mapper = targetSet._getMapper()

        if not getattr(
                mapper,
                "doCreateTables",
                False,
        ):
            return

        itemClass = self._resolveSetItemClass(
            sourceSet=sourceSet,
            targetSet=targetSet,
            classes=classes,
        )

        schemaItem = itemClass()

        schemaItem.setObjId(
            1
        )

        mapper.insert(
            schemaItem
        )

        mapper.delete(
            schemaItem
        )

    def _resolveSetItemClass(
            self,
            sourceSet: ScipionSet,
            targetSet: ScipionSet,
            classes: Dict[str, Type],
    ) -> Type:
        itemType = getattr(
            targetSet,
            "ITEM_TYPE",
            None,
        )

        if isinstance(
                itemType,
                type,
        ):
            return itemType

        if isinstance(
                itemType,
                str,
        ):
            itemClass = classes.get(
                itemType
            )

            if isinstance(
                    itemClass,
                    type,
            ):
                return itemClass

        itemClassName = self._getRuntimeInfo(
            sourceSet
        ).get(
            "itemClassName"
        )

        itemClass = classes.get(
            str(itemClassName)
        )

        if isinstance(
                itemClass,
                type,
        ):
            return itemClass

        raise RuntimeError(
            "Cannot resolve the item class required to create "
            "the compatibility SQLite schema for %s"
            % targetSet.getClassName()
        )

    def _cloneItem(
            self,
            sourceItem,
            classes: Dict[str, Type],
    ):
        if isinstance(sourceItem, ScipionSet):
            nativeItemClass = self._getNativeSetClass(sourceItem)
            targetItem = nativeItemClass()
            self._setClassesDict(targetItem, classes)
            targetItem.copy(
                sourceItem,
                copyId=True,
                ignoreAttrs=[
                    "_mapperPath",
                    "_size",
                    "_objParent",
                ],
            )
        else:
            itemClass = self._getObjectClass(sourceItem)
            targetItem = itemClass()
            try:
                targetItem.copy(
                    sourceItem,
                    copyId=True,
                    ignoreAttrs=[
                        "_objParent",
                    ],
                    copyEnable=True,
                )
            except TypeError:
                targetItem.copy(
                    sourceItem,
                    copyId=True,
                    ignoreAttrs=[
                        "_objParent",
                    ],
                )

        self._copyEnabled(sourceItem, targetItem)
        return targetItem

    def _ensureNestedMapper(
            self,
            targetParentSet: ScipionSet,
            targetNestedSet: ScipionSet,
            classes: Dict[str, Type],
    ) -> None:
        self._setClassesDict(targetNestedSet, classes)

        if getattr(targetNestedSet, "_mapper", None) is not None:
            return

        mapperPath = getattr(targetNestedSet, "_mapperPath", None)
        if mapperPath is None:
            raise RuntimeError(
                "Nested Scipion Set does not expose _mapperPath"
            )

        if mapperPath.isEmpty():
            mapperPath.set(
                "%s, %s"
                % (
                    targetParentSet.getFileName(),
                    self._buildNestedPrefix(targetNestedSet),
                )
            )

        targetNestedSet.load()

    def _setClassesDict(
            self,
            scipionSet: ScipionSet,
            classes: Dict[str, Type],
    ) -> None:
        if not classes:
            return

        classes = dict(classes)
        setter = getattr(scipionSet, "setClassesDict", None)
        if callable(setter):
            setter(classes)
        else:
            scipionSet._classesDict = classes

    def _buildMaterializedPath(
            self,
            runtimeSet: ScipionSet,
    ) -> str:
        info = self._getRuntimeInfo(
            runtimeSet
        )

        setId = info.get(
            "setId"
        )

        tableId = info.get(
            "tableId"
        )

        if tableId is not None:
            identity = (
                    "table-%s"
                    % tableId
            )
        elif setId is not None:
            identity = (
                    "set-%s"
                    % setId
            )
        else:
            identity = "set"

        className = self._sanitizePathPart(
            runtimeSet.getClassName()
        )

        fileName = "%s-%s-%s.sqlite" % (
            className or "ScipionSet",
            identity,
            uuid.uuid4().hex[:12],
        )

        return os.path.join(
            self._getCurrentWorkerDirectory(),
            fileName,
        )

    def _getRuntimeInfo(
            self,
            runtimeSet: ScipionSet,
    ) -> Dict[str, Any]:
        info = getattr(runtimeSet, "_postgresqlRuntimeInfo", {})
        return dict(info) if isinstance(info, Mapping) else {}

    def _getRuntimeProperties(
            self,
            runtimeSet: ScipionSet,
    ) -> Dict[str, Any]:
        properties = getattr(
            runtimeSet,
            "_postgresqlRuntimeProperties",
            {},
        )
        return (
            dict(properties)
            if isinstance(properties, Mapping)
            else {}
        )

    def _getRuntimeClasses(
            self,
            runtimeSet: ScipionSet,
    ) -> Dict[str, Type]:
        classes = getattr(runtimeSet, "_postgresqlRuntimeClasses", {})
        if isinstance(classes, Mapping) and classes:
            return dict(classes)

        loader = getattr(runtimeSet, "_loadClassesDict", None)
        if callable(loader):
            try:
                loadedClasses = loader()
                if isinstance(loadedClasses, Mapping):
                    return dict(loadedClasses)
            except Exception:
                pass

        return {}

    def _getNativeSetClass(self, runtimeSet: ScipionSet) -> Type:
        nativeSetClass = getattr(
            runtimeSet,
            "_postgresqlNativeSetClass",
            None,
        )
        if self._isSetClass(nativeSetClass):
            return nativeSetClass

        runtimeClass = runtimeSet.__class__
        for baseClass in runtimeClass.__mro__[1:]:
            if baseClass is ScipionSet:
                continue
            if self._isSetClass(baseClass):
                return baseClass

        if self._isSetClass(runtimeClass):
            return runtimeClass

        raise RuntimeError(
            "Native Scipion Set class could not be resolved for %s"
            % runtimeClass.__name__
        )

    def _getObjectClass(self, sourceObject: Any) -> Type:
        getClass = getattr(sourceObject, "getClass", None)
        if callable(getClass):
            objectClass = getClass()
            if isinstance(objectClass, type):
                return objectClass
        return sourceObject.__class__

    def _copyEnabled(self, source, target) -> None:
        isEnabled = getattr(source, "isEnabled", None)
        setEnabled = getattr(target, "setEnabled", None)
        if not callable(isEnabled) or not callable(setEnabled):
            return

        try:
            setEnabled(bool(isEnabled()))
        except Exception:
            pass

    def _buildNestedPrefix(self, nestedSet: ScipionSet) -> str:
        tableId = self._getRuntimeInfo(nestedSet).get("tableId")
        if tableId is not None:
            return "Table%s" % tableId

        getObjId = getattr(nestedSet, "getObjId", None)
        objId = getObjId() if callable(getObjId) else None
        className = self._sanitizePathPart(nestedSet.getClassName())
        suffix = str(objId) if objId is not None else uuid.uuid4().hex[:8]
        return "%s%s" % (className or "NestedSet", suffix)

    @staticmethod
    def _isSetClass(objectClass) -> bool:
        if not isinstance(objectClass, type):
            return False
        try:
            return issubclass(objectClass, ScipionSet)
        except TypeError:
            return False

    @staticmethod
    def _sanitizePathPart(value) -> str:
        return re.sub(
            r"[^A-Za-z0-9_.-]+",
            "_",
            str(value or "").strip(),
        ).strip("_")

    @staticmethod
    def _removeSqliteFiles(path: Optional[str]) -> None:
        if not path:
            return

        for candidate in (
                str(path),
                "%s-journal" % path,
                "%s-wal" % path,
                "%s-shm" % path,
        ):
            try:
                if os.path.exists(candidate):
                    os.remove(candidate)
            except Exception:
                pass
