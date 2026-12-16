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
import json
import logging
import os
from types import SimpleNamespace
from typing import Any, Dict, Optional, Type

from pyworkflow import Config as ScipionConfig
from pyworkflow.object import (
    Object as ScipionObject,
    Pointer,
    PointerList,
    Set as ScipionSet,
)

from app.backend.runtime.set_file_references import referenceFor
from app.backend.mapper.postgresql_scipion_item_hydrator import (
    PostgresqlScipionItemHydrator,
    getPostgresqlRuntimeParent,
    setPostgresqlRuntimeParentReference,
)
from app.backend.mapper.postgresql_set_runtime_mapper import (
    PostgresqlSetRuntimeMapper,
)
from app.backend.mapper.scipion_set_mapper import (
    ScipionSetPostgresqlMapper,
)
from app.backend.runtime.postgresql_runtime_set_sqlite_materializer import (
    PostgresqlRuntimeSetSqliteMaterializer,
)
from app.backend.runtime.protocol_graph_repository import (
    ProtocolGraphRepository,
)

logger = logging.getLogger(__name__)


def _getExistingSetAttribute(
        runtimeSet,
        path: str,
):
    parts = [
        part
        for part in path.split(".")
        if part
    ]

    if not parts:
        return None

    current = runtimeSet

    for part in parts:
        # This is the same nested-attribute-hydration gap fixed in
        # _refreshPostgresqlRuntimeProperties below - this function is
        # the one exercised during a Set's INITIAL construction
        # (build() -> _hydrateSetProperties()), a separate, duplicate
        # navigation implementation that had the identical bug: an
        # intermediate object (e.g. Acquisition) not yet initialized
        # on this particular instance silently dropped the whole
        # property instead of being hydrated.
        current = _resolveOrInitializeNestedAttribute(
            current,
            part,
        )

        if current is None:
            return None

    return current


SKIPPED_PROPERTY_PATHS = {
    "_mapperPath",
    "_size",
}


def _resolvePersistedSetPropertyPath(
        runtimeSet,
        path: str,
) -> Optional[str]:
    """
    Resolve the runtimeSet attribute path to hydrate for a persisted
    property key.

    Some bookkeeping keys (for example "streamState", written by
    ScipionSetPostgresqlMapper._getSetProperties) are persisted
    without the leading underscore that the corresponding pyworkflow
    Object attribute actually uses ("_streamState"). Recognize that
    alias instead of silently discarding the value, which otherwise
    leaves _streamState frozen at its class default
    (Set.STREAM_CLOSED) forever.
    """
    if path.startswith("_"):
        return path

    aliasPath = "_" + path

    if _getExistingSetAttribute(
            runtimeSet=runtimeSet,
            path=aliasPath,
    ) is not None:
        return aliasPath

    # A plugin's own Set attribute named without the underscore (e.g.
    # "proteinFile" of the small molecules): it is stored under its name.
    if isinstance(
            _getExistingSetAttribute(
                runtimeSet=runtimeSet,
                path=path,
            ),
            ScipionObject,
    ):
        return path

    return None


def _resolveOrInitializeNestedAttribute(
        currentAttribute,
        attributeName: str,
):
    """
    Get attributeName off currentAttribute, initializing the attribute
    first (by borrowing a freshly __init__-ed default from
    currentAttribute's own class) if it is still None on this
    particular instance.

    A persisted Set-level property whose path crosses a nested/typed
    sub-object (for example "_acquisition._dosePerFrame") must not be
    silently dropped just because that intermediate object (here,
    _acquisition) was not yet constructed on this specific
    reconstructed runtime instance - a freshly __init__-ed instance of
    currentAttribute's own class produces exactly the same default
    sub-object pyworkflow's own __init__ would have built, so
    borrowing that default and attaching it in place is safe. This is
    deliberately general (it needs no per-property special-casing like
    the existing _samplingRate-only fallback below), so it also covers
    CTF, FramesRange, or any other typed nested attribute affected the
    same way, at any depth.
    """
    nextAttribute = getattr(
        currentAttribute,
        attributeName,
        None,
    )

    if nextAttribute is not None:
        return nextAttribute

    try:
        template = type(currentAttribute)()
    except Exception:
        return None

    defaultValue = getattr(
        template,
        attributeName,
        None,
    )

    if defaultValue is None:
        return None

    try:
        setattr(
            currentAttribute,
            attributeName,
            defaultValue,
        )
    except Exception:
        return None

    return defaultValue


def _integerPaths(schema, paths):
    """Paths stored by Integer attributes according to a serialized schema."""
    result = []
    for path, description in (schema or {}).items():
        if isinstance(description, (tuple, list)):
            className = description[0] if description else None
        elif isinstance(description, dict):
            className = description.get("className")
        else:
            className = None
        if className == "Integer" and str(path) in paths:
            result.append(str(path))
    return sorted(result)


def _isSameDatabase(firstDb, secondDb) -> bool:
    if firstDb is None or secondDb is None:
        return False
    if firstDb is secondDb:
        return True
    keys = ("dbname", "host", "port")
    first = getattr(firstDb, "_connectionParams", None) or {}
    second = getattr(secondDb, "_connectionParams", None) or {}
    return all(first.get(key) is not None and str(first.get(key)) == str(second.get(key))
               for key in keys)


# Shared microscope fields a Set takes from its first item when missing.
ACQUISITION_REPAIR_FIELDS = ("Voltage", "SphericalAberration", "AmplitudeContrast")


class PostgresqlRuntimeSetMixin:
    """
    Runtime behavior added to native Scipion SetOf... classes.

    The original Scipion API is preserved, but load() reconstructs the
    PostgreSQL mapper instead of opening the legacy SQLite file.
    """

    def getClass(self):
        nativeSetClass = getattr(self, "_postgresqlNativeSetClass", None)

        if isinstance(nativeSetClass, type):
            return nativeSetClass

        return super().getClass()

    @classmethod
    def create(
            cls,
            outputPath,
            prefix=None,
            suffix=None,
            ext=None,
            **kwargs,
    ):
        nativeSetClass = getattr(
            cls,
            "_postgresqlNativeSetClass",
            None,
        )

        if not isinstance(nativeSetClass, type):
            raise RuntimeError(
                "PostgreSQL runtime Set does not have a native Set class."
            )

        return nativeSetClass.create(
            outputPath,
            prefix=prefix,
            suffix=suffix,
            ext=ext,
            **kwargs,
        )

    def load(self):
        self._openPostgresqlMapper()
        return self

    def _getMapper(self):
        # Parallel steps share one input Set: another thread may close it (``_mapper`` becomes None) between
        # opening it here and returning it. Hand over the mapper this call opened, never the attribute again.
        mapper = self._mapper
        if mapper is None:
            mapper = self._openPostgresqlMapper()
        return mapper

    def _openPostgresqlMapper(self):
        """Open a mapper for this Set, refresh its size and properties with it, and return it."""
        mapperFactory = getattr(
            self,
            "_postgresqlMapperFactory",
            None,
        )

        if not callable(
                mapperFactory
        ):
            raise RuntimeError(
                "PostgreSQL runtime set does not "
                "have a mapper factory."
            )

        writable = bool(
            getattr(
                self,
                "_postgresqlWritable",
                False,
            )
        )

        # Scipion streaming closes output Sets after every
        # _updateOutputSet(). Preserve the previous access
        # mode when the same object is opened again.
        if writable:
            mapper = mapperFactory(
                writable=True
            )

        else:
            # Do not pass writable=False here. Clone mapper
            # factories preserve the original no-argument
            # callable contract.
            mapper = mapperFactory()

        self._mapper = mapper

        self._size.set(
            mapper.count()
        )

        self._idCount = (
            mapper.maxId()
        )

        self._refreshPostgresqlRuntimeProperties(
            mapper
        )

        return mapper

    def refreshPostgresqlRuntimeState(self):
        mapper = self._getMapper()

        refreshProperties = getattr(mapper, "refreshProperties", None)

        if callable(refreshProperties):
            refreshProperties()

        self._size.set(mapper.count())
        self._idCount = mapper.maxId()
        self._refreshPostgresqlRuntimeProperties(mapper)

        return self

    def _loadPersistedSetProperties(
            self,
            mapper,
    ) -> Dict[str, Any]:
        # Best-effort read of the authoritative scipion_sets.properties
        # JSON blob (written by ScipionSetPostgresqlMapper.storeSet()/
        # _getSetProperties()) for this set. This is a separate, older
        # storage mechanism from mapper.getPropertyKeys()/getProperty()
        # below (backed by the scipion_set_properties key/value table),
        # which is not populated for root-level sets.
        db = getattr(mapper, "db", None)
        setId = getattr(mapper, "setId", None)

        if db is None or setId is None:
            return {}

        try:
            row = db.fetchOne(
                'SELECT "properties" FROM scipion_sets WHERE id = %s',
                (setId,),
            )
        except Exception:
            return {}

        if not row:
            return {}

        properties = row.get("properties")

        return properties if isinstance(properties, dict) else {}

    def _refreshPostgresqlRuntimeProperties(
            self,
            mapper,
    ):
        runtimeProperties = (
            self.getPostgresqlRuntimeProperties()
        )

        for path, value in self._loadPersistedSetProperties(mapper).items():
            resolvedPath = _resolvePersistedSetPropertyPath(
                runtimeSet=self,
                path=str(path),
            )

            if (
                    resolvedPath is None
                    or resolvedPath in SKIPPED_PROPERTY_PATHS
            ):
                continue

            runtimeProperties[resolvedPath] = value

        getPropertyKeys = getattr(
            mapper,
            "getPropertyKeys",
            None,
        )

        getProperty = getattr(
            mapper,
            "getProperty",
            None,
        )

        getProperties = getattr(
            mapper,
            "getProperties",
            None,
        )

        if callable(getProperties):
            # One scope check (and at most one query) for all properties.
            for propertyName, value in getProperties().items():
                propertyName = str(
                    propertyName
                )

                if propertyName == "self":
                    continue

                runtimeProperties[propertyName] = value

        elif (
                callable(getPropertyKeys)
                and callable(getProperty)
        ):
            for propertyName in getPropertyKeys():
                propertyName = str(
                    propertyName
                )

                if propertyName == "self":
                    continue

                runtimeProperties[propertyName] = (
                    getProperty(
                        propertyName
                    )
                )

        if runtimeProperties.get("_samplingRate") is None:
            getSamplingRate = getattr(self, "getSamplingRate", None)
            selectFirst = getattr(mapper, "selectFirst", None)

            if callable(getSamplingRate) and callable(selectFirst):
                try:
                    firstItem = selectFirst()
                except Exception:
                    firstItem = None

                getFirstItemSamplingRate = getattr(firstItem, "getSamplingRate", None)

                if callable(getFirstItemSamplingRate):
                    try:
                        firstItemSamplingRate = getFirstItemSamplingRate()
                    except Exception:
                        firstItemSamplingRate = None

                    if firstItemSamplingRate is not None:
                        runtimeProperties["_samplingRate"] = firstItemSamplingRate

        unresolvedPointerProperties = {}

        for propertyName, propertyValue in runtimeProperties.items():
            propertyName = str(
                propertyName
            )

            if propertyName == "self":
                continue

            if self._isPostgresqlRuntimePointerProperty(
                    propertyName
            ):
                if self._isPostgresqlRuntimePointerUnresolved(
                        propertyName
                ):
                    unresolvedPointerProperties[propertyName] = propertyValue

                continue

            currentAttribute = self

            for attributeName in propertyName.split("."):
                currentAttribute = _resolveOrInitializeNestedAttribute(
                    currentAttribute,
                    attributeName,
                )

                if currentAttribute is None:
                    break

            setter = getattr(
                currentAttribute,
                "set",
                None,
            )

            if not callable(setter):
                continue

            try:
                setter(
                    propertyValue
                )

            except Exception:
                logger.warning(
                    "Could not refresh PostgreSQL runtime "
                    "Set property. "
                    "className=%s objectId=%s property=%s",
                    self.getClassName(),
                    self.getObjId(),
                    propertyName,
                    exc_info=True,
                )

        if unresolvedPointerProperties:
            propertyHydrator = getattr(
                self,
                "_postgresqlRuntimePropertyHydrator",
                None,
            )

            if callable(propertyHydrator):
                propertyHydrator(
                    unresolvedPointerProperties
                )

        self._fillMissingAcquisitionFromFirstItem(
            mapper
        )

        self._postgresqlRuntimeProperties = (
            runtimeProperties
        )

    def _fillMissingAcquisitionFromFirstItem(
            self,
            mapper,
    ) -> None:
        """Fill missing shared microscope metadata from the first item.

        PostgreSQL item hydration can preserve Acquisition on each image/movie
        even when the same shared Acquisition values are absent from the Set
        properties. Native Scipion consumers expect these common values on
        the Set itself, so repair only missing fields without overwriting
        authoritative Set-level metadata.
        """
        getAcquisition = getattr(
            self,
            "getAcquisition",
            None,
        )

        selectFirst = getattr(
            mapper,
            "selectFirst",
            None,
        )

        if (
                not callable(getAcquisition)
                or not callable(selectFirst)
        ):
            return

        try:
            setAcquisition = getAcquisition()
        except Exception:
            return

        if setAcquisition is None:
            return

        # Reading the first item only pays off when a field is missing.
        try:
            nothingMissing = all(
                not callable(getattr(setAcquisition, "get%s" % fieldName, None))
                or getattr(setAcquisition, "get%s" % fieldName)() is not None
                for fieldName in ACQUISITION_REPAIR_FIELDS
            )
        except Exception:
            nothingMissing = False

        if nothingMissing:
            return

        try:
            firstItem = selectFirst()
        except Exception:
            return

        if firstItem is None:
            return

        hasAcquisition = getattr(
            firstItem,
            "hasAcquisition",
            None,
        )

        if callable(hasAcquisition):
            try:
                if not hasAcquisition():
                    return
            except Exception:
                return

        getItemAcquisition = getattr(
            firstItem,
            "getAcquisition",
            None,
        )

        if not callable(getItemAcquisition):
            return

        try:
            itemAcquisition = getItemAcquisition()
        except Exception:
            return

        if itemAcquisition is None:
            return

        for fieldName in ACQUISITION_REPAIR_FIELDS:
            setGetter = getattr(
                setAcquisition,
                "get%s" % fieldName,
                None,
            )

            setSetter = getattr(
                setAcquisition,
                "set%s" % fieldName,
                None,
            )

            itemGetter = getattr(
                itemAcquisition,
                "get%s" % fieldName,
                None,
            )

            if (
                    not callable(setGetter)
                    or not callable(setSetter)
                    or not callable(itemGetter)
            ):
                continue

            try:
                if setGetter() is not None:
                    continue

                itemValue = itemGetter()
            except Exception:
                continue

            if itemValue is None:
                continue

            try:
                setSetter(itemValue)
            except Exception:
                logger.debug(
                    "Could not repair PostgreSQL runtime Set "
                    "acquisition metadata from first item. "
                    "className=%s objectId=%s field=%s",
                    self.getClassName(),
                    self.getObjId(),
                    fieldName,
                    exc_info=True,
                )

    def _getPostgresqlRuntimePropertyAttribute(
            self,
            propertyName,
    ):
        current = self

        for attributeName in str(propertyName).split("."):
            current = getattr(
                current,
                attributeName,
                None,
            )

            if current is None:
                return None

        return current

    def _isPostgresqlRuntimePointerUnresolved(
            self,
            propertyName,
    ):
        current = self._getPostgresqlRuntimePropertyAttribute(
            propertyName
        )

        if isinstance(current, Pointer):
            try:
                return current.getObjValue() is None
            except Exception:
                return True

        if isinstance(current, PointerList):
            for pointer in current:
                if not isinstance(pointer, Pointer):
                    continue

                try:
                    if pointer.getObjValue() is None:
                        return True
                except Exception:
                    return True

        return False

    def _isPostgresqlRuntimePointerProperty(self, propertyName):
        current = self

        for attributeName in str(propertyName).split("."):
            if isinstance(current, (Pointer, PointerList)):
                return True

            current = getattr(current, attributeName, None)

            if current is None:
                return False

        return isinstance(current, (Pointer, PointerList))

    def _getDetachedPostgresqlPointerSet(self, sourceSet):
        detachedRuntimeSets = getattr(
            self,
            "_postgresqlDetachedRuntimeSets",
            None,
        )

        if not isinstance(detachedRuntimeSets, dict):
            return sourceSet

        checker = getattr(
            sourceSet,
            "isPostgresqlRuntimeOutput",
            None,
        )

        if not callable(checker) or not checker():
            return sourceSet

        sourceIdentity = id(sourceSet)

        detachedSet = detachedRuntimeSets.get(
            sourceIdentity
        )

        if detachedSet is not None:
            return detachedSet

        if not isinstance(
                sourceSet,
                PostgresqlRuntimeSetMixin,
        ):
            return sourceSet

        return sourceSet.clone(
            _postgresqlDetachedConsumer=True,
            _postgresqlDetachedRuntimeSets=detachedRuntimeSets,
        )

    def _configurePostgresqlDetachedConsumer(
            self,
            detachedRuntimeSets,
            ownsDetachedRuntimeSets=False,
    ) -> None:
        if not isinstance(detachedRuntimeSets, dict):
            raise TypeError(
                "Detached PostgreSQL consumer Set registry must be a dictionary."
            )

        self._postgresqlDetachedConsumer = True
        self._postgresqlDetachedRuntimeSets = detachedRuntimeSets
        self._postgresqlOwnsDetachedRuntimeSets = bool(
            ownsDetachedRuntimeSets
        )
        self._postgresqlSupportsNativeWrite = False
        self._postgresqlWritable = False

        if bool(
                getattr(
                    self,
                    "_postgresqlDetachedMapperFactoryWrapped",
                    False,
                )
        ):
            self._detachPostgresqlRuntimePointers(self)
            return

        sourceMapperFactory = getattr(
            self,
            "_postgresqlMapperFactory",
            None,
        )

        if not callable(sourceMapperFactory):
            raise RuntimeError(
                "Detached PostgreSQL consumer Set does not have a mapper factory. "
                "className=%s objectId=%s"
                % (
                    self.getClassName(),
                    self.getObjId(),
                )
            )

        def detachedMapperFactory(writable=False):
            if writable:
                raise RuntimeError(
                    "Detached PostgreSQL consumer Set is read-only."
                )

            mapper = sourceMapperFactory()

            sourceItemBuilder = getattr(
                mapper,
                "itemBuilder",
                None,
            )

            if not callable(sourceItemBuilder):
                return mapper

            def buildDetachedItem(row):
                item = sourceItemBuilder(row)

                if item is None:
                    return None

                setPostgresqlRuntimeParentReference(
                    runtimeObject=item,
                    parent=self,
                )

                try:
                    item._objParentId = self.getObjId()
                except Exception:
                    pass

                if isinstance(
                        item,
                        PostgresqlRuntimeSetMixin,
                ):
                    item._configurePostgresqlDetachedConsumer(
                        detachedRuntimeSets=detachedRuntimeSets,
                        ownsDetachedRuntimeSets=False,
                    )

                self._detachPostgresqlRuntimePointers(
                    item
                )

                return item

            mapper.itemBuilder = buildDetachedItem

            return mapper

        self._postgresqlMapperFactory = detachedMapperFactory
        self._postgresqlDetachedMapperFactoryWrapped = True

        self._detachPostgresqlRuntimePointers(
            self
        )

    @staticmethod
    def _getDetachedScipionChildren(candidate):
        """Snapshot children, preserving native Scipion getter semantics.

        # SCIPIONAPI-DETACHED-POINTER-WALK-GREEN-75
        The default Scipion Object.getAttributes() is a generator over vars()
        using getattr()/isinstance(Object). We perform the same iteration
        directly, avoiding a generator frame per nested Scipion Object.

        Custom class/instance getters and custom attribute resolution use
        the previous getter route. Never cache graphs, paths, or pointers:
        a plugin may add/change attributes dynamically between traversals.
        """
        getter = getattr(candidate, "getAttributes", None)
        if not callable(getter):
            return []

        if (
                isinstance(candidate, ScipionObject)
                and getattr(type(candidate), "getAttributes", None)
                is ScipionObject.getAttributes
                and getattr(type(candidate), "__getattribute__", None)
                is object.__getattribute__
        ):
            try:
                ownAttributes = vars(candidate)
                # An instance-level method can override the class method.
                if "getAttributes" not in ownAttributes:
                    children = []
                    for name in ownAttributes:
                        value = getattr(candidate, name)
                        if isinstance(value, ScipionObject):
                            children.append(value)
                    return children
            except Exception:
                # Match the previous all-or-nothing getter behavior.
                return []

        try:
            return [attribute for _, attribute in getter()]
        except Exception:
            return []

    def _detachPostgresqlRuntimePointers(self, runtimeObject) -> None:
        detachedRuntimeSets = getattr(self, "_postgresqlDetachedRuntimeSets", None)

        if not isinstance(detachedRuntimeSets, dict):
            return

        visited = set()

        def detachPointers(candidate):
            if candidate is None:
                return

            candidateIdentity = id(candidate)

            if candidateIdentity in visited:
                return

            visited.add(candidateIdentity)

            if isinstance(candidate, Pointer):
                target = candidate.getObjValue()

                if isinstance(target, ScipionSet):
                    detachedTarget = self._getDetachedPostgresqlPointerSet(target)

                    if detachedTarget is not target:
                        candidate.set(detachedTarget, cleanExtended=False)

                return

            if isinstance(candidate, PointerList):
                for pointer in candidate:
                    detachPointers(pointer)

                return

            for attribute in self._getDetachedScipionChildren(candidate):
                detachPointers(attribute)

        detachPointers(runtimeObject)

    def _releaseDetachedPostgresqlRuntimeSets(self) -> None:
        if not bool(getattr(self, "_postgresqlOwnsDetachedRuntimeSets", False)):
            return

        detachedRuntimeSets = getattr(self, "_postgresqlDetachedRuntimeSets", None)

        if not isinstance(detachedRuntimeSets, dict):
            return

        self._postgresqlOwnsDetachedRuntimeSets = False

        runtimeSets = list(detachedRuntimeSets.values())
        detachedRuntimeSets.clear()

        releasedSetIds = set()

        for runtimeSet in runtimeSets:
            if runtimeSet is self:
                continue

            runtimeSetIdentity = id(runtimeSet)

            if runtimeSetIdentity in releasedSetIds:
                continue

            releasedSetIds.add(runtimeSetIdentity)

            close = getattr(runtimeSet, "close", None)

            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug("Could not close detached PostgreSQL pointer Set.", exc_info=True)

            materializer = getattr(runtimeSet, "_postgresqlSqliteMaterializer", None)
            releaseRuntimeSet = getattr(materializer, "releaseRuntimeSet", None)

            if callable(releaseRuntimeSet):
                try:
                    releaseRuntimeSet(runtimeSet)
                except Exception:
                    logger.debug("Could not release detached PostgreSQL pointer Set snapshot.", exc_info=True)

    def loadAllProperties(
            self,
    ):
        """
        Preserve the native streaming contract.

        Scipion protocols call loadAllProperties() expecting the
        input Set size and stream state to reflect current storage.
        """
        return (
            self
            .refreshPostgresqlRuntimeState()
        )

    def close(self):
        mapper = getattr(self, "_mapper", None)

        if mapper is not None:
            mapper.close()

        self._mapper = None

    def releasePostgresqlDetachedConsumer(
            self,
    ) -> None:
        try:
            self.close()
        except Exception:
            logger.debug(
                "Could not close detached PostgreSQL consumer Set.",
                exc_info=True,
            )

        materializer = getattr(
            self,
            "_postgresqlSqliteMaterializer",
            None,
        )

        releaseRuntimeSet = getattr(
            materializer,
            "releaseRuntimeSet",
            None,
        )

        if callable(releaseRuntimeSet):
            try:
                releaseRuntimeSet(
                    self
                )
            except Exception:
                logger.debug(
                    "Could not release detached PostgreSQL consumer Set snapshot.",
                    exc_info=True,
                )

        self._releaseDetachedPostgresqlRuntimeSets()

    def _setItemMapperPath(self, item):
        # Native nested Sets (classes, tilt series) point every child at the
        # parent's file and then call item.load(). Runtime children load
        # their own mapper and ignore that path, so building it must not
        # export the whole parent. Subclass overrides (e.g. coordinate
        # injection) still run through super().
        if not (
                isinstance(item, PostgresqlRuntimeSetMixin)
                and callable(getattr(item, "_postgresqlMapperFactory", None))
        ):
            return super()._setItemMapperPath(item)

        self._deferredFileNameDepth = getattr(self, "_deferredFileNameDepth", 0) + 1
        try:
            return super()._setItemMapperPath(item)
        finally:
            self._deferredFileNameDepth -= 1

    def _getDeferredFileName(self):
        cachedPath = getattr(self, "_postgresqlMaterializedFileName", None)
        if cachedPath:
            return str(cachedPath)
        info = self.getPostgresqlRuntimeInfo()
        return "runtime-set-%s" % (info.get("setId") or self.getObjId())

    def getFileName(self):
        if getattr(self, "_deferredFileNameDepth", 0) > 0:
            return self._getDeferredFileName()

        # While a viewer runs: a reference, the copy is written only if read
        reference = referenceFor(self)
        if reference is not None:
            return reference

        return self.writeFileCopy()

    def writeFileCopy(self):
        """The Set's file, written (or refreshed) now for code that reads it."""
        materializer = getattr(
            self,
            "_postgresqlSqliteMaterializer",
            None,
        )

        if materializer is None:
            raise RuntimeError(
                "PostgreSQL runtime set does not have a SQLite materializer."
            )

        return materializer.materialize(
            self
        )

    def getPostgresqlRuntimeProperties(self):
        properties = getattr(
            self,
            "_postgresqlRuntimeProperties",
            {},
        )

        if not isinstance(properties, dict):
            return {}

        runtimeProperties = dict(properties)

        runtimeProperties.pop(
            "materializedFileName",
            None,
        )

        return runtimeProperties

    def getPostgresqlRuntimeInfo(self):
        info = getattr(
            self,
            "_postgresqlRuntimeInfo",
            {},
        )

        return (
            dict(info)
            if isinstance(info, dict)
            else {}
        )

    def isPostgresqlRuntimeOutput(self):
        return True

    def supportsPostgresqlNativeWrite(self) -> bool:
        return bool(
            getattr(
                self,
                "_postgresqlSupportsNativeWrite",
                False,
            )
        )

    def isPostgresqlWritable(self) -> bool:
        mapper = getattr(
            self,
            "_mapper",
            None,
        )

        if mapper is None:
            return False

        checker = getattr(
            mapper,
            "isWritable",
            None,
        )

        if not callable(checker):
            return False

        return bool(
            checker()
        )

    def enablePostgresqlWrite(self):
        """
        Replace the current read-only mapper with a writable
        PostgreSQL mapper for this runtime Set.
        """
        if not self.supportsPostgresqlNativeWrite():
            raise NotImplementedError(
                "Native PostgreSQL writing is not yet "
                "supported for nested PostgreSQL Sets."
            )

        if self.isPostgresqlWritable():
            return self

        mapperFactory = getattr(
            self,
            "_postgresqlMapperFactory",
            None,
        )

        if not callable(mapperFactory):
            raise RuntimeError(
                "PostgreSQL runtime Set does not "
                "have a mapper factory."
            )

        currentMapper = getattr(
            self,
            "_mapper",
            None,
        )

        if currentMapper is not None:
            closeMapper = getattr(
                currentMapper,
                "close",
                None,
            )

            if callable(closeMapper):
                closeMapper()

        mapper = mapperFactory(
            writable=True
        )
        self._mapper = mapper

        self._size.set(
            mapper.count()
        )

        self._idCount = (
            mapper.maxId()
        )

        self._postgresqlWritable = True

        return self

    def enableAppend(self):
        if not self.supportsPostgresqlNativeWrite():
            raise RuntimeError(
                "PostgreSQL runtime Set is read-only."
            )

        self.enablePostgresqlWrite()
        mapper = self._getMapper()
        mapper.enableAppend()
        # This object may hold an old count (another object of the same Set appended since): the next new item
        # must take a free id, never one already stored
        self._idCount = max(int(self._idCount or 0), mapper.maxId())

    def _preparePostgresqlAppendItem(
            self,
            item,
    ) -> None:
        """
        Preserve the metadata preparation normally performed by
        native Scipion SetOfImages/TiltSeries append methods.

        PostgreSQL persistence remains atomic and is still handled
        exclusively by PostgresqlSetRuntimeMapper.appendItem().
        """
        getContainerTsId = getattr(
            self,
            "getTsId",
            None,
        )
        setItemTsId = getattr(
            item,
            "setTsId",
            None,
        )

        if (
                callable(getContainerTsId)
                and callable(setItemTsId)
        ):
            setItemTsId(
                getContainerTsId()
            )

        getContainerSamplingRate = getattr(
            self,
            "getSamplingRate",
            None,
        )
        getItemSamplingRate = getattr(
            item,
            "getSamplingRate",
            None,
        )
        setItemSamplingRate = getattr(
            item,
            "setSamplingRate",
            None,
        )

        if (
                callable(getContainerSamplingRate)
                and callable(getItemSamplingRate)
                and callable(setItemSamplingRate)
        ):
            containerSamplingRate = (
                getContainerSamplingRate()
            )
            itemSamplingRate = (
                getItemSamplingRate()
            )

            if (
                    containerSamplingRate
                    or not itemSamplingRate
            ):
                setItemSamplingRate(
                    containerSamplingRate
                )

        containerHasAcquisition = getattr(
            self,
            "hasAcquisition",
            None,
        )
        getContainerAcquisition = getattr(
            self,
            "getAcquisition",
            None,
        )
        itemHasAcquisition = getattr(
            item,
            "hasAcquisition",
            None,
        )
        setItemAcquisition = getattr(
            item,
            "setAcquisition",
            None,
        )

        if (
                callable(containerHasAcquisition)
                and callable(getContainerAcquisition)
                and callable(itemHasAcquisition)
                and callable(setItemAcquisition)
                and containerHasAcquisition()
                and not itemHasAcquisition()
        ):
            setItemAcquisition(
                getContainerAcquisition()
            )

    def appendFromStoredSets(
            self,
            sourceSets,
            buildItem=None,
            paths=None,
            renumberAll=False,
            renumberAfterFirst=False,
            skipDuplicateIds=False,
            itemIds=None,
            enabledOnly=False,
            copiedMetadata=None,
    ) -> bool:
        """Append the items of stored Sets (or classes) with one database copy.

        With buildItem(sourceItem), each appended item is that object and
        ``paths`` are its stored paths; copiedMetadata names which of enabled,
        label, comment and creation it takes from its source (none by
        default, e.g. a new object; ("label", "comment") for clone()), the
        others being those of a new item. Without buildItem, the source items
        themselves are appended with all of their metadata. itemIds and enabledOnly restrict the source
        items; ids follow the policy documented in copyItemsFromSets.

        The copy only runs when it is provably identical to appending the
        items one by one: every copied item stores the same paths, append()
        would not change their sampling rate or acquisition, kept ids do not
        repeat, and the first item stores exactly its source row. Otherwise
        nothing is written and False tells the caller to append one by one.
        """
        sources = list(sourceSets or [])
        if not sources or not self.isPostgresqlWritable():
            return False
        mapper = self._getMapper()
        if (getattr(mapper, "setId", None) is None
                or not callable(getattr(mapper, "copyItemsFromSets", None))
                or mapper.count() != 0):
            return False
        itemType = getattr(self, "ITEM_TYPE", None)
        if (not isinstance(itemType, type) or issubclass(itemType, ScipionSet)
                or hasattr(itemType, "setTsId")):
            return False

        sourceIds = []
        logicalSources = None
        for source in sources:
            checker = getattr(source, "isPostgresqlRuntimeOutput", None)
            if not (callable(checker) and checker()):
                return False
            sourceMapper = source._getMapper()
            isLogical = getattr(sourceMapper, "setId", None) is None
            scopeId = getattr(sourceMapper, "tableId" if isLogical else "setId", None)
            if (scopeId is None or logicalSources not in (None, isLogical)
                    or not _isSameDatabase(getattr(sourceMapper, "db", None), mapper.db)
                    or len(getattr(sourceMapper, "_pendingAppendItems", None) or ())):
                return False
            logicalSources = isLogical
            sourceIds.append(int(scopeId))

        if len(set(sourceIds)) != len(sourceIds):
            # A repeated source is appended once per occurrence item by item.
            return False
        db = mapper.db
        if logicalSources:
            scopes = db.fetchAll('SELECT "itemClassName", 0 AS children, "tableKind" FROM scipion_set_tables '
                                 'WHERE id = ANY(%s::int[])', (sourceIds,)) or []
            # The whole-Set copy reads child tables only: a root table's rows are its Set's items
            if any(scope.get("tableKind") == "root" for scope in scopes):
                return False
        else:
            scopes = db.fetchAll(
                """
                SELECT s."itemClassName",
                       (SELECT COUNT(*) FROM scipion_set_tables t
                         WHERE t."setId" = s.id AND t."tableKind" = 'child') AS children
                  FROM scipion_sets s
                 WHERE s.id = ANY(%s::int[])
                """,
                (sourceIds,),
            ) or []
        itemClassNames = {row["itemClassName"] for row in scopes}
        if (len(scopes) != len(set(sourceIds)) or len(itemClassNames) != 1
                or any(int(row["children"] or 0) for row in scopes)):
            return False

        selection = dict(logicalSources=logicalSources, itemIds=itemIds, enabledOnly=enabledOnly)
        firstRow = mapper.firstCopiedItem(sourceIds, **selection)
        if not firstRow:
            return False
        sourceItem = sources[int(firstRow["ord"]) - 1]._getMapper().selectById(int(firstRow["sourceId"]))
        if sourceItem is None:
            return False
        if paths is None:
            # Items stored with their source paths (e.g. as-is or cloned).
            paths = list(firstRow["values"])
        paths = [str(path) for path in paths]
        if (mapper.countItemsWithOtherPaths(sourceIds, paths, **selection)
                or not self._isAppendPreparationNoOp(mapper, sourceIds, selection, paths, itemType)):
            return False
        if (not (skipDuplicateIds or renumberAll or renumberAfterFirst)
                and mapper.countDuplicateCopiedIds(sourceIds, **selection)):
            return False

        item = buildItem(sourceItem) if buildItem is not None else sourceItem
        if item.getClassName() not in itemClassNames:
            return False
        item.setObjId(1 if renumberAll else int(firstRow["sourceId"]))
        self._preparePostgresqlAppendItem(item)
        serialized = mapper._serializeItem(item)
        metadataKeys = ("enabled", "label", "comment", "creation")
        # A new object stores numbers at Integer paths as int() of the source.
        integerPaths = [] if buildItem is None else _integerPaths(serialized.get("_schema"), paths)
        if mapper.countItemsWithNonIntegralPaths(sourceIds, integerPaths, **selection):
            return False
        expectedValues = dict(firstRow["values"])
        for path in integerPaths:
            value = expectedValues.get(path)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                expectedValues[path] = int(value)
        if serialized["values"] != expectedValues:
            return False
        if buildItem is None:
            copiedMetadata = metadataKeys
        copiedMetadata = tuple(key for key in metadataKeys if key in (copiedMetadata or ()))
        fresh = itemType()
        fresh.setObjId(item.getObjId())
        freshSerialized = mapper._serializeItem(fresh)
        if any(serialized.get(key) != (firstRow if key in copiedMetadata else freshSerialized).get(key)
               for key in metadataKeys):
            return False
        itemMetadata = {key: serialized.get(key) for key in metadataKeys if key not in copiedMetadata}
        itemMetadata["copied"] = copiedMetadata

        with db.transaction():
            mapper._ensureItemSchema(item=item, serialized=serialized)
            lastItemId = mapper.copyItemsFromSets(
                sourceIds, itemMetadata, renumberAll=renumberAll,
                renumberAfterFirst=renumberAfterFirst, skipDuplicateIds=skipDuplicateIds,
                integerPaths=integerPaths, **selection
            )

        self._size.set(mapper.count())
        self._idCount = mapper.maxId()
        # One-by-one appends take the dimensions from the first item and the
        # alignment/odd-even flags from the last one.
        self._updatePostgresqlAppendMetadata(item=item, wasEmpty=True)
        if lastItemId is not None and lastItemId != item.getObjId():
            lastItem = mapper.selectById(lastItemId)
            if lastItem is not None:
                self._updatePostgresqlAppendMetadata(item=lastItem, wasEmpty=False)
        return True

    def _isAppendPreparationNoOp(self, mapper, sourceIds, selection, paths, itemType) -> bool:
        """Whether _preparePostgresqlAppendItem would leave every copied item as stored."""
        getSamplingRate = getattr(self, "getSamplingRate", None)
        if (callable(getSamplingRate) and "_samplingRate" in paths
                and hasattr(itemType, "getSamplingRate") and hasattr(itemType, "setSamplingRate")):
            samplingRate = getSamplingRate()
            itemRate = """("values"->>'_samplingRate')::float8"""
            if samplingRate:
                changed = "%s IS DISTINCT FROM %r::float8" % (itemRate, float(samplingRate))
            else:
                # Only items without a sampling rate take the container's one.
                changed = ("COALESCE(%s, 0) = 0 AND %s IS DISTINCT FROM %s"
                           % (itemRate, itemRate, "NULL" if samplingRate is None
                              else "%r::float8" % float(samplingRate)))
            if mapper.countCopiedItems(sourceIds, where=changed, **selection):
                return False

        hasAcquisition = getattr(self, "hasAcquisition", None)
        if (callable(hasAcquisition) and callable(getattr(self, "getAcquisition", None))
                and hasattr(itemType, "hasAcquisition") and hasattr(itemType, "setAcquisition")
                and hasAcquisition()):
            # Items without their own acquisition would take the container's one.
            required = ("_acquisition._voltage", "_acquisition._magnification")
            if (getattr(itemType.hasAcquisition, "__qualname__", "") != "Image.hasAcquisition"
                    or not all(path in paths for path in required)):
                return False
            missing = " OR ".join("""("values"->>'%s') IS NULL""" % path for path in required)
            if mapper.countCopiedItems(sourceIds, where="(%s)" % missing, **selection):
                return False
        return True

    def _updatePostgresqlAppendMetadata(
            self,
            item,
            wasEmpty: bool,
    ) -> None:
        """
        Restore container metadata normally updated by native
        SetOfImages.append() and TiltSeries.append().
        """
        if wasEmpty:
            getItemDim = getattr(
                item,
                "getDim",
                None,
            )
            setContainerDim = getattr(
                self,
                "setDim",
                None,
            )

            if (
                    callable(getItemDim)
                    and callable(setContainerDim)
            ):
                itemDim = getItemDim()

                if itemDim is not None:
                    setContainerDim(
                        itemDim
                    )

        for attributeName, getterName in (
                (
                    "_hasAlignment",
                    "hasTransform",
                ),
                (
                    "_hasOddEven",
                    "hasOddEven",
                ),
        ):
            targetAttribute = getattr(
                self,
                attributeName,
                None,
            )
            setter = getattr(
                targetAttribute,
                "set",
                None,
            )
            getter = getattr(
                item,
                getterName,
                None,
            )

            if (
                    callable(setter)
                    and callable(getter)
            ):
                setter(
                    bool(
                        getter()
                    )
                )

        # Native SetOfClasses._insertItem marks the Set as soon as one class has a representative, and
        # never unmarks it. Without the mark, writeStack and the averages consumers refuse the classes.
        hasRepresentative = getattr(item, "hasRepresentative", None)
        representatives = getattr(self, "_representatives", None)

        if callable(hasRepresentative) and representatives is not None and hasRepresentative():
            representatives.set(True)

    def append(
            self,
            item,
    ) -> None:
        """
        Append through PostgreSQL while preserving the native
        Scipion Set.append() contract and image metadata invariants.
        """
        mapper = self._getMapper()

        if not self.isPostgresqlWritable():
            raise RuntimeError(
                "PostgreSQL runtime Set is read-only."
            )

        appendItem = getattr(
            mapper,
            "appendItem",
            None,
        )

        if not callable(appendItem):
            raise RuntimeError(
                "Writable PostgreSQL mapper does not "
                "provide appendItem()."
            )

        # A Set may refuse some new items (e.g. a repeated identity). Native Sets check that from their
        # _insertItem, which this append does not go through: run the same check here.
        validateNewItem = getattr(self, "_validateNewItem", None)
        if callable(validateNewItem):
            validateNewItem(item)

        wasEmpty = bool(
            self.isEmpty()
        )

        self._preparePostgresqlAppendItem(
            item
        )

        # Native Scipion Set.append() assigns an object id before
        # inserting the item. Preserve that contract so PostgreSQL
        # appends can be buffered until Set.write()/commit() instead
        # of publishing id-less items one by one.
        if not item.hasObjId():
            nextItemId = int(
                self._idCount
                or 0
            ) + 1
            item.setObjId(
                nextItemId
            )

        queueAppendItem = getattr(
            mapper,
            "queueAppendItem",
            None,
        )

        queuedItemId = (
            queueAppendItem(item)
            if callable(queueAppendItem)
            else None
        )

        if queuedItemId is None:
            itemId = int(
                appendItem(
                    item
                )
            )

            self._size.set(
                mapper.count()
            )

        else:
            itemId = int(
                queuedItemId
            )

            # Buffered appends become durable together when
            # Set.write() commits the Set.
            self._size.increment()

        self._updatePostgresqlAppendMetadata(
            item=item,
            wasEmpty=wasEmpty,
        )

        self._idCount = max(
            int(
                self._idCount
                or 0
            ),
            itemId,
        )
        self._shareCountsWithOutputSet()

    def _shareCountsWithOutputSet(self) -> None:
        """A Set the protocol built itself and the output the protocol holds are one stored Set: the output must
        count what was appended here. The protocol asks it whether it has items (to build it again or not) and
        appends to it later, taking the next id from that count."""
        outputSet = getattr(self, "_postgresqlOutputSet", None)
        if outputSet is None or outputSet is self:
            return
        outputSet._size.set(max(int(outputSet._size.get() or 0), int(self._size.get() or 0)))
        outputSet._idCount = max(int(outputSet._idCount or 0), int(self._idCount or 0))

    def clone(self, *args, **kwargs):
        """
        Clone a PostgreSQL runtime Set while preserving its
        read-only mapper and SQLite compatibility infrastructure.

        Preserve the native clone() contract of each Scipion Set
        implementation. Some Sets accept copyEnable, while others,
        such as TiltSeries, accept ignoreAttrs.
        """
        detachedConsumer = bool(
            kwargs.pop(
                "_postgresqlDetachedConsumer",
                getattr(self, "_postgresqlDetachedConsumer", False),
            )
        )

        inheritedDetachedRuntimeSets = (
            getattr(self, "_postgresqlDetachedRuntimeSets", None)
            if detachedConsumer
            else None
        )

        detachedRuntimeSets = kwargs.pop(
            "_postgresqlDetachedRuntimeSets",
            inheritedDetachedRuntimeSets,
        )

        ownsDetachedRuntimeSets = (
                detachedConsumer
                and detachedRuntimeSets is None
        )

        if (
                detachedConsumer
                and detachedRuntimeSets is None
        ):
            detachedRuntimeSets = {}
        try:
            runtimeClone = super().clone(
                *args,
                **kwargs
            )

        except TypeError as error:
            genericSetCloneError = (
                "copy() got an unexpected "
                "keyword argument 'copyEnable'"
            )

            if genericSetCloneError not in str(
                    error
            ):
                raise

            # Object.clone(copyEnable=...) is not compatible
            # with Set.copy(), whose signature does not accept
            # copyEnable. Reproduce the native clone behavior
            # explicitly for generic Scipion Sets.
            runtimeClone = self.getClass()()

            runtimeClone.copy(
                self
            )

            copyEnable = (
                kwargs.get(
                    "copyEnable"
                )
                if "copyEnable" in kwargs
                else (
                    args[0]
                    if args
                    else False
                )
            )

            if copyEnable:
                runtimeClone.setEnabled(
                    self.isEnabled()
                )

        if runtimeClone is None:
            nativeSetClass = self.getClass()

            if not isinstance(nativeSetClass, type):
                raise TypeError(
                    "Could not resolve native Scipion Set class while cloning "
                    "PostgreSQL runtime Set. className=%s objectId=%s"
                    % (self.getClassName(), self.getObjId())
                )

            runtimeClone = nativeSetClass()
            runtimeClone.copy(self, copyId=True, ignoreAttrs=["_mapperPath", "_size"])

        sourceMapperFactory = getattr(
            self,
            "_postgresqlMapperFactory",
            None,
        )

        if not callable(
                sourceMapperFactory
        ):
            raise RuntimeError(
                "Cannot clone PostgreSQL runtime set "
                "without a mapper factory. "
                "className=%s objectId=%s"
                % (
                    self.getClassName(),
                    self.getObjId(),
                )
            )

        sourceMaterializer = getattr(
            self,
            "_postgresqlSqliteMaterializer",
            None,
        )

        if sourceMaterializer is None:
            raise RuntimeError(
                "Cannot clone PostgreSQL runtime set "
                "without a SQLite materializer. "
                "className=%s objectId=%s"
                % (
                    self.getClassName(),
                    self.getObjId(),
                )
            )

        originalCloneClass = runtimeClone.__class__

        if originalCloneClass is not self.__class__:
            try:
                runtimeClone.__class__ = self.__class__
            except TypeError as error:
                raise TypeError(
                    "Could not promote cloned native Scipion Set. "
                    "originalClass=%s runtimeClass=%s objectId=%s"
                    % (
                        originalCloneClass.__name__,
                        self.__class__.__name__,
                        self.getObjId(),
                    )
                ) from error

        for attributeName in (
                "_postgresqlRuntimeInfo",
                "_postgresqlRuntimeClasses",
                "_postgresqlRuntimeValues",
        ):
            value = getattr(
                self,
                attributeName,
                {},
            )

            setattr(
                runtimeClone,
                attributeName,
                (
                    dict(value)
                    if isinstance(value, dict)
                    else {}
                ),
            )

        runtimeClone._postgresqlRuntimeProperties = (
            self.getPostgresqlRuntimeProperties()
        )

        classesDict = getattr(
            self,
            "_classesDict",
            None,
        )

        if isinstance(
                classesDict,
                dict,
        ):
            runtimeClone._classesDict = dict(
                classesDict
            )

        runtimeClone._postgresqlNativeSetClass = getattr(
            self,
            "_postgresqlNativeSetClass",
            None,
        )

        runtimeClone._postgresqlSqliteMaterializer = (
            sourceMaterializer
        )

        runtimeClone._postgresqlMaterializedFileName = None
        runtimeClone._postgresqlMaterializedRevision = None

        # A clone must not become writable implicitly.
        # Resume explicitly enables writing on the canonical output.
        runtimeClone._postgresqlSupportsNativeWrite = (
            False
            if detachedConsumer
            else self.supportsPostgresqlNativeWrite()
        )
        runtimeClone._postgresqlWritable = False

        runtimeClone._mapper = None

        try:
            runtimeClone.setName(
                self.getObjName()
            )
        except Exception:
            pass

        try:
            runtimeClone._objParentId = (
                self.getObjParentId()
            )
        except Exception:
            runtimeClone._objParentId = None

        setPostgresqlRuntimeParentReference(
            runtimeObject=runtimeClone,
            parent=getPostgresqlRuntimeParent(
                self
            ),
        )

        def cloneMapperFactory(writable=False):
            mapper = sourceMapperFactory(
                writable=bool(writable)
            )

            sourceItemBuilder = getattr(
                mapper,
                "itemBuilder",
                None,
            )

            if not callable(
                    sourceItemBuilder
            ):
                return mapper

            def buildCloneItem(row):
                item = sourceItemBuilder(
                    row
                )

                if item is None:
                    return None

                setPostgresqlRuntimeParentReference(
                    runtimeObject=item,
                    parent=runtimeClone,
                )

                try:
                    item._objParentId = runtimeClone.getObjId()
                except Exception:
                    pass

                return item

            mapper.itemBuilder = (
                buildCloneItem
            )

            return mapper

        runtimeClone._postgresqlMapperFactory = cloneMapperFactory
        runtimeClone._postgresqlDetachedConsumer = detachedConsumer
        runtimeClone._postgresqlDetachedRuntimeSets = detachedRuntimeSets
        runtimeClone._postgresqlOwnsDetachedRuntimeSets = ownsDetachedRuntimeSets
        runtimeClone._postgresqlDetachedMapperFactoryWrapped = False

        if detachedConsumer:
            # Scipion's Set.copy leaves the size and the stream state out (a
            # copy is usually filled again); a detached consumer reads the very
            # same items, so it reports the same size and whether more come.
            try:
                runtimeClone._size.set(self.getSize())
            except Exception:
                pass
            try:
                runtimeClone.setStreamState(self.getStreamState())
            except Exception:
                pass

            detachedRuntimeSets[id(self)] = runtimeClone

            runtimeClone._configurePostgresqlDetachedConsumer(
                detachedRuntimeSets=detachedRuntimeSets,
                ownsDetachedRuntimeSets=ownsDetachedRuntimeSets,
            )

        return runtimeClone

    def write(
            self,
            properties=True,
    ):
        # Scipion's streaming update closes the Set after
        # committing STREAM_OPEN. The following STREAM_CLOSED
        # update reuses exactly the same object.
        #
        # _postgresqlWritable preserves the requested access
        # mode even while _mapper is None.
        if (
                not self.isPostgresqlWritable()
                and bool(
            getattr(
                self,
                "_postgresqlWritable",
                False,
            )
        )
        ):
            self.enablePostgresqlWrite()

        if not self.isPostgresqlWritable():
            raise RuntimeError(
                "PostgreSQL runtime Set is read-only."
            )

        result = super().write(
            properties=properties
        )

        mapper = self._getMapper()
        self._size.set(
            mapper.count()
        )
        self._idCount = (
            mapper.maxId()
        )
        self._shareCountsWithOutputSet()

        return result


SET_ITEM_TEMPLATE_ENV = "SCIPIONAPI_SET_ITEM_TEMPLATE"


def isSetItemTemplateEnabled() -> bool:
    """Opt-in reuse of one item object per row during Set iteration.

    Native Scipion iteration reuses a template object, so plugins must clone
    the items they keep. Fresh objects stay the default until every plugin in
    use has been audited for that; the native switch can still disable reuse.
    """
    if (os.getenv(SET_ITEM_TEMPLATE_ENV) or "").strip() != "1":
        return False
    return bool(getattr(ScipionConfig, "SCIPION_MAPPER_USE_TEMPLATE", True))


class PostgresqlRuntimeSetFactory:
    """
    Build native Scipion SetOf... instances backed by PostgreSQL.
    """

    SKIPPED_PROPERTY_PATHS = SKIPPED_PROPERTY_PATHS

    _runtimeClassCache: Dict[Type, Type] = {}

    def __init__(
            self,
    ):
        self.protocolGraphRepository = (
            ProtocolGraphRepository()
        )

        self._runtimeSetsByIdentity = {}
        self._runtimeProtocolsByIdentity = {}

        self._resolvedPointerTargets = {}
        self._resolvingPointerTargets = set()

    def clearCaches(self) -> None:
        """
        Release all runtime objects owned by this factory.

        Runtime sets are closed once before references to sets, protocols and
        resolved pointer targets are discarded.
        """
        runtimeSets = []
        seenSetIdentities = set()

        for runtimeSet in self._runtimeSetsByIdentity.values():
            runtimeSetIdentity = id(runtimeSet)

            if runtimeSetIdentity in seenSetIdentities:
                continue

            seenSetIdentities.add(runtimeSetIdentity)
            runtimeSets.append(runtimeSet)

        self._runtimeSetsByIdentity.clear()
        self._runtimeProtocolsByIdentity.clear()
        self._resolvedPointerTargets.clear()
        self._resolvingPointerTargets.clear()

        for runtimeSet in runtimeSets:
            close = getattr(runtimeSet, "close", None)

            if not callable(close):
                continue

            try:
                close()
            except Exception:
                logger.debug(
                    "Could not close cached PostgreSQL runtime set.",
                    exc_info=True,
                )

    def evictRuntimeSet(
            self,
            projectId: int,
            runtimeObjectId: int,
            runtimeSet=None,
    ):
        """
        Remove one runtime Set and its item-pointer cache entries.

        Cached protocols and unrelated runtime Sets must remain untouched.
        """
        projectId = int(projectId)
        runtimeObjectId = int(runtimeObjectId)

        targetIdentity = (
            projectId,
            runtimeObjectId,
        )

        cachedRuntimeSet = self._runtimeSetsByIdentity.pop(
            targetIdentity,
            None,
        )

        runtimeSetsToClose = []
        seenRuntimeSets = set()

        for candidate in (
                cachedRuntimeSet,
                runtimeSet,
        ):
            if candidate is None:
                continue

            candidateIdentity = id(
                candidate
            )

            if candidateIdentity in seenRuntimeSets:
                continue

            seenRuntimeSets.add(
                candidateIdentity
            )

            runtimeSetsToClose.append(
                candidate
            )

        if seenRuntimeSets:
            for identity, candidate in list(
                    self._runtimeSetsByIdentity.items()
            ):
                if id(candidate) not in seenRuntimeSets:
                    continue

                self._runtimeSetsByIdentity.pop(
                    identity,
                    None,
                )

        for pointerKey in list(
                self._resolvedPointerTargets
        ):
            if pointerKey[:2] != targetIdentity:
                continue

            self._resolvedPointerTargets.pop(
                pointerKey,
                None,
            )

        for pointerKey in list(
                self._resolvingPointerTargets
        ):
            if pointerKey[:2] != targetIdentity:
                continue

            self._resolvingPointerTargets.discard(
                pointerKey
            )

        for runtimeSetToClose in runtimeSetsToClose:
            close = getattr(
                runtimeSetToClose,
                "close",
                None,
            )

            if not callable(close):
                continue

            try:
                close()
            except Exception:
                logger.debug(
                    "Could not close evicted PostgreSQL runtime Set. "
                    "projectId=%s runtimeObjectId=%s",
                    projectId,
                    runtimeObjectId,
                    exc_info=True,
                )

        return (
            cachedRuntimeSet
            if cachedRuntimeSet is not None
            else runtimeSet
        )

    def clearRuntimeSetPointerCache(
            self,
            projectId: int,
            runtimeObjectId: int,
    ) -> None:
        """
        Clear item-pointer resolutions owned by one runtime Set.

        The runtime Set itself remains cached and open.
        """
        targetIdentity = (
            int(projectId),
            int(runtimeObjectId),
        )

        for pointerKey in list(
                self._resolvedPointerTargets
        ):
            if pointerKey[:2] != targetIdentity:
                continue

            self._resolvedPointerTargets.pop(
                pointerKey,
                None,
            )

        for pointerKey in list(
                self._resolvingPointerTargets
        ):
            if pointerKey[:2] != targetIdentity:
                continue

            self._resolvingPointerTargets.discard(
                pointerKey
            )

    def build(
            self,
            db,
            parent,
            outputName: str,
            outputInfo: Dict[str, Any],
            classes: Optional[Dict[str, Type]] = None,
            runtimeSet=None,
            cache: bool = True,
    ):
        if db is None:
            raise ValueError("db is required")

        info = dict(
            outputInfo or {}
        )

        setId = info.get("setId")
        setClassName = (
            info.get("className")
            or info.get("setClassName")
        )
        itemClassName = info.get(
            "itemClassName"
        )

        if setId is None:
            raise ValueError(
                "PostgreSQL runtime set requires setId"
            )

        if not setClassName:
            raise ValueError(
                "PostgreSQL runtime set requires className"
            )

        classRegistry = self._loadClasses(
            classes
        )

        nativeSetClass = classRegistry.get(
            str(setClassName)
        )

        if nativeSetClass is None:
            raise ValueError(
                "Scipion set class '%s' was not found in Domain.getObjects()"
                % setClassName
            )

        itemClassName = self._resolveItemClassName(
            itemClassName=itemClassName,
            nativeSetClass=nativeSetClass,
        )

        if not itemClassName:
            raise ValueError(
                "PostgreSQL runtime set requires itemClassName"
            )

        properties = self._normalizeProperties(
            info.get("properties")
        )

        runtimeSetClass = self._getRuntimeSetClass(
            nativeSetClass
        )

        if runtimeSet is None:
            runtimeSet = runtimeSetClass()

        else:
            if not isinstance(
                    runtimeSet,
                    nativeSetClass,
            ):
                raise TypeError(
                    "Cannot refresh PostgreSQL runtime Set %s "
                    "using persisted class %s."
                    % (
                        runtimeSet.__class__.__name__,
                        nativeSetClass.__name__,
                    )
                )

            runtimeChecker = getattr(
                runtimeSet,
                "isPostgresqlRuntimeOutput",
                None,
            )

            if (
                    not callable(runtimeChecker)
                    or not runtimeChecker()
            ):
                raise TypeError(
                    "Existing Set %s is not a PostgreSQL "
                    "runtime output."
                    % runtimeSet.__class__.__name__
                )

        self._configureRuntimeSetCompatibility(
            runtimeSet=runtimeSet,
            nativeSetClass=nativeSetClass,
            runtimeInfo=info,
            runtimeProperties=properties,
            classRegistry=classRegistry,
        )

        self._applyBasicMetadata(
            runtimeSet=runtimeSet,
            parent=parent,
            outputName=outputName,
            outputInfo=info,
        )

        self._hydrateSetProperties(
            runtimeSet=runtimeSet,
            properties=properties,
            db=db,
            classRegistry=classRegistry,
        )

        setMapper = ScipionSetPostgresqlMapper(
            db=db
        )

        logicalTablesByParentId = (
            self._loadLogicalTablesByParentItemId(
                setMapper=setMapper,
                setId=int(setId),
            )
        )

        rootTableId = (
            self._resolveRootLogicalTableId(
                setMapper=setMapper,
                setId=int(setId),
            )
        )

        itemClassRegistry = dict(
            classRegistry
        )

        nativeItemClass = classRegistry.get(
            str(itemClassName)
        )

        nestedSetItemClass = (
            self._isScipionSetClass(
                nativeItemClass
            )
        )

        if nestedSetItemClass:
            itemClassRegistry[
                str(itemClassName)
            ] = self._getRuntimeSetClass(
                nativeItemClass
            )

        columns = setMapper.getStoredSetColumns(
            int(setId)
        )

        pointerResolver = (
            self._buildPointerResolver(
                db=db,
                runtimeSet=runtimeSet,
                classRegistry=classRegistry,
            )
        )

        itemHydratorState = {
            "columns": [
                dict(column)
                for column
                in columns or []
            ],
            "hydrator": None,
        }

        def updateItemHydratorColumns(
                updatedColumns,
        ) -> None:
            normalizedColumns = [
                dict(column)
                for column in (
                    updatedColumns
                    or []
                )
            ]

            if (
                    normalizedColumns
                    == itemHydratorState[
                "columns"
            ]
            ):
                return

            itemHydratorState[
                "columns"
            ] = normalizedColumns

            itemHydratorState[
                "hydrator"
            ] = None

        def getItemHydrator():
            hydrator = (
                itemHydratorState[
                    "hydrator"
                ]
            )

            if hydrator is None:
                hydrator = (
                    PostgresqlScipionItemHydrator(
                        itemClassName=(
                            str(itemClassName)
                        ),
                        columns=(
                            itemHydratorState[
                                "columns"
                            ]
                        ),
                        parent=runtimeSet,
                        classes=(
                            itemClassRegistry
                        ),
                        pointerResolver=(
                            pointerResolver
                        ),
                    )
                )

                itemHydratorState[
                    "hydrator"
                ] = hydrator

            return hydrator

        def buildItem(row):
            row = dict(
                row or {}
            )

            if nestedSetItemClass:
                parentItemId = self._toOptionalInt(
                    row.get("scipionItemId")
                )

                if (
                        parentItemId is not None
                        and int(parentItemId) not in logicalTablesByParentId
                ):
                    refreshedLogicalTables = self._loadLogicalTablesByParentItemId(
                        setMapper=setMapper,
                        setId=int(setId),
                    )

                    logicalTablesByParentId.clear()
                    logicalTablesByParentId.update(
                        refreshedLogicalTables
                    )

                if (
                        parentItemId is None
                        or int(parentItemId) not in logicalTablesByParentId
                ):
                    raise RuntimeError(
                        "PostgreSQL nested set snapshot "
                        "is incomplete. "
                        "setId=%s parentItemId=%s "
                        "itemClassName=%s "
                        "availableParentItemIds=%s"
                        % (
                            setId,
                            parentItemId,
                            itemClassName,
                            sorted(
                                logicalTablesByParentId.keys()
                            ),
                        )
                    )

            item = (
                getItemHydrator()
                .build(
                    row
                )
            )

            if (
                    isinstance(
                        item,
                        ScipionSet,
                    )
                    and nestedSetItemClass
            ):
                runtimeValues = getattr(
                    item,
                    "_postgresqlRuntimeValues",
                    {},
                )

                self._configureRuntimeSetCompatibility(
                    runtimeSet=item,
                    nativeSetClass=nativeItemClass,
                    runtimeInfo={
                        "setId": int(setId),
                        "parentItemId": self._toOptionalInt(
                            row.get("scipionItemId")
                        ),
                        "className": item.getClassName(),
                    },
                    runtimeProperties=(
                        runtimeValues
                        if isinstance(runtimeValues, dict)
                        else {}
                    ),
                    classRegistry=classRegistry,
                )

            self._attachLogicalTableMapper(
                db=db,
                setMapper=setMapper,
                item=item,
                row=row,
                logicalTablesByParentId=(
                    logicalTablesByParentId
                ),
                classRegistry=classRegistry,
            )

            return item

        def refillItem(previousItem, row):
            # Nested Set items carry their own mappers; always build them.
            if nestedSetItemClass or logicalTablesByParentId:
                return None
            return getItemHydrator().refill(previousItem, row)

        def serializeItem(
                item,
        ):
            return (
                setMapper
                .serializeRuntimeItem(
                    item=item,
                    scipionSet=runtimeSet,
                )
            )

        def synchronizeItemSchema(
                item,
        ):
            if rootTableId is None:
                raise RuntimeError(
                    "Cannot synchronize a PostgreSQL "
                    "Set schema without rootTableId."
                )

            schemaInfo = (
                setMapper
                .synchronizeRuntimeItemSchema(
                    setId=int(setId),
                    rootTableId=int(
                        rootTableId
                    ),
                    item=item,
                    scipionSet=runtimeSet,
                )
            )

            updateItemHydratorColumns(
                schemaInfo.get(
                    "columns"
                )
                or []
            )

            return schemaInfo

        def synchronizeNestedItem(
                item,
                parentItemId,
        ):
            if not nestedSetItemClass:
                return None

            if not isinstance(
                    item,
                    ScipionSet,
            ):
                raise TypeError(
                    "Nested PostgreSQL output item must "
                    "be a Scipion Set. className=%s"
                    % item.__class__.__name__
                )

            parentItemId = int(
                parentItemId
            )

            currentMapper = getattr(
                item,
                "_mapper",
                None,
            )

            if currentMapper is not None:
                isWritable = getattr(
                    currentMapper,
                    "isWritable",
                    None,
                )

                if (
                        callable(isWritable)
                        and isWritable()
                ):
                    commitMapper = getattr(
                        currentMapper,
                        "commit",
                        None,
                    )

                    if callable(commitMapper):
                        commitMapper()

            tableInfo = (
                setMapper
                .ensureRuntimeNestedSetTable(
                    setId=int(setId),
                    rootTableId=int(
                        rootTableId
                    ),
                    parentSet=item,
                    parentItemId=(
                        parentItemId
                    ),
                )
            )

            tableRow = dict(
                tableInfo.get(
                    "table"
                )
                or {}
            )

            tableProperties = (
                self._normalizeProperties(
                    tableRow.get(
                        "properties"
                    )
                )
            )

            tableProperties.update(
                self._normalizeProperties(
                    tableInfo.get(
                        "properties"
                    )
                )
            )

            tableRow[
                "properties"
            ] = tableProperties

            logicalTablesByParentId[
                parentItemId
            ] = tableRow

            # The protocol must keep the exact same object.
            self._promoteRuntimeSetInstance(
                runtimeSet=item,
                nativeSetClass=(
                    nativeItemClass
                ),
            )

            currentMapper = getattr(
                item,
                "_mapper",
                None,
            )

            # ensureRuntimeNestedSetTable() has already copied any
            # items held by the original native/SQLite mapper.
            if currentMapper is not None:
                closeMapper = getattr(
                    currentMapper,
                    "close",
                    None,
                )

                if callable(
                        closeMapper
                ):
                    closeMapper()

            item._mapper = None

            self._configureRuntimeSetCompatibility(
                runtimeSet=item,
                nativeSetClass=(
                    nativeItemClass
                ),
                runtimeInfo={
                    "setId": int(setId),
                    "rootTableId": int(
                        rootTableId
                    ),
                    "tableId": int(
                        tableInfo[
                            "tableId"
                        ]
                    ),
                    "parentItemId": (
                        parentItemId
                    ),
                    "className": (
                        item.getClassName()
                    ),
                    "itemClassName": (
                        tableInfo.get(
                            "itemClassName"
                        )
                    ),
                    "properties": (
                        tableProperties
                    ),
                },
                runtimeProperties=(
                    tableProperties
                ),
                classRegistry=(
                    classRegistry
                ),
            )

            setPostgresqlRuntimeParentReference(
                runtimeObject=item,
                parent=runtimeSet,
            )

            item._objParentId = (
                runtimeSet.getObjId()
            )

            self._attachLogicalTableMapper(
                db=db,
                setMapper=setMapper,
                item=item,
                row={
                    "scipionItemId": (
                        parentItemId
                    ),
                },
                logicalTablesByParentId={
                    parentItemId: (
                        tableRow
                    ),
                },
                classRegistry=(
                    classRegistry
                ),
                writable=True,
            )

            return tableInfo

        def mapperFactory(
                writable=False,
        ):
            return PostgresqlSetRuntimeMapper(
                db=db,
                setId=int(setId),
                rootTableId=rootTableId,
                itemBuilder=buildItem,
                itemSerializer=serializeItem,
                normalizedAppendValues=True,
                itemSchemaSynchronizer=(
                    synchronizeItemSchema
                    if rootTableId is not None
                    else None
                ),
                itemColumnsUpdater=(
                    updateItemHydratorColumns
                ),
                nestedItemSynchronizer=(
                    synchronizeNestedItem
                    if nestedSetItemClass
                    else None
                ),
                itemRefiller=(
                    refillItem
                    if isSetItemTemplateEnabled()
                    else None
                ),
                writable=bool(
                    writable
                ),
            )

        # Root Sets can write normal items directly and can
        # synchronize nested Set items through writable
        # PostgreSQL logical tables.
        runtimeSet._postgresqlSupportsNativeWrite = (
                rootTableId is not None
        )

        runtimeSet._postgresqlWritable = False

        runtimeSet._postgresqlMapperFactory = (
            mapperFactory
        )

        runtimeSet.load()

        runtimeInfo = getattr(
            runtimeSet,
            "_postgresqlRuntimeInfo",
            None,
        )

        if isinstance(
                runtimeInfo,
                dict,
        ):
            runtimeInfo[
                "rootTableId"
            ] = rootTableId

        if cache:
            self._cacheRuntimeSet(
                runtimeSet
            )

        return runtimeSet

    def _resolveItemClassName(
            self,
            itemClassName,
            nativeSetClass: Type,
    ) -> Optional[str]:
        storedName = str(
            itemClassName or ""
        ).strip()

        if (
                storedName
                and storedName.lower() != "unknown"
        ):
            return storedName

        itemType = getattr(
            nativeSetClass,
            "ITEM_TYPE",
            None,
        )

        if isinstance(itemType, str):
            itemType = itemType.strip()
            return itemType or None

        declaredName = getattr(
            itemType,
            "__name__",
            None,
        )

        if declaredName:
            return str(declaredName)

        return None

    def _configureRuntimeSetCompatibility(
            self,
            runtimeSet: ScipionSet,
            nativeSetClass: Type,
            runtimeInfo: Optional[Dict[str, Any]] = None,
            runtimeProperties: Optional[Dict[str, Any]] = None,
            classRegistry: Optional[Dict[str, Type]] = None,
    ) -> None:
        runtimeSet._postgresqlNativeSetClass = (
            nativeSetClass
        )

        runtimeSet._postgresqlRuntimeInfo = dict(
            runtimeInfo or {}
        )

        runtimeSet._postgresqlRuntimeProperties = (
            self._normalizeProperties(
                runtimeProperties
            )
        )

        runtimeSet._postgresqlRuntimeClasses = dict(
            classRegistry or {}
        )

        runtimeSet._postgresqlSqliteMaterializer = (
            PostgresqlRuntimeSetSqliteMaterializer()
        )

        runtimeSet._postgresqlMaterializedFileName = None
        runtimeSet._postgresqlMaterializedRevision = None
        runtimeSet._postgresqlSupportsNativeWrite = False
        runtimeSet._postgresqlWritable = False

    def _resolveRootLogicalTableId(
            self,
            setMapper,
            setId: int,
    ) -> Optional[int]:
        rootTables = [
            dict(table)
            for table in (
                    setMapper.listStoredSetTables(
                        int(setId)
                    )
                    or []
            )
            if (
                    table.get(
                        "tableKind"
                    )
                    == "root"
            )
        ]

        if len(rootTables) > 1:
            raise ValueError(
                "More than one PostgreSQL root "
                "logical table was found for set %s."
                % setId
            )

        if not rootTables:
            return None

        tableId = self._toOptionalInt(
            rootTables[0].get(
                "id"
            )
        )

        return (
            int(tableId)
            if tableId is not None
            else None
        )

    def _loadLogicalTablesByParentItemId(
            self,
            setMapper,
            setId: int,
    ) -> Dict[int, Dict[str, Any]]:
        result: Dict[int, Dict[str, Any]] = {}

        tables = setMapper.listStoredSetTables(
            int(setId)
        )

        for table in tables or []:
            table = dict(
                table or {}
            )

            if table.get("tableKind") != "child":
                continue

            parentItemId = self._toOptionalInt(
                table.get("parentItemId")
            )

            if parentItemId is None:
                continue

            parentItemId = int(
                parentItemId
            )

            if parentItemId in result:
                raise ValueError(
                    "More than one PostgreSQL logical table "
                    "was found for parent item %s"
                    % parentItemId
                )

            result[parentItemId] = table

        return result

    def _resolveCurrentLogicalTableId(
            self,
            *,
            setMapper,
            setId: int,
            parentItemId: int,
    ) -> Optional[int]:
        # Revalidate the current generation on every lookup, without loading
        # and decoding the metadata of every class/tilt series in the Set.
        matchingTables = setMapper.db.fetchAll(
            """
            SELECT id
              FROM scipion_set_tables
             WHERE "setId" = %s
               AND "parentItemId" = %s
               AND "tableKind" = 'child'
            """,
            (int(setId), int(parentItemId)),
        ) or []

        if len(matchingTables) > 1:
            raise ValueError(
                "More than one PostgreSQL logical "
                "table was found for set %s and "
                "parent item %s."
                % (
                    setId,
                    parentItemId,
                )
            )

        if not matchingTables:
            return None

        return self._toOptionalInt(
            matchingTables[0].get("id")
        )

    def _attachLogicalTableMapper(
            self,
            db,
            setMapper,
            item,
            row: Dict[str, Any],
            logicalTablesByParentId:
            Dict[int, Dict[str, Any]],
            classRegistry: Dict[str, Type],
            writable: bool = False,
    ) -> None:
        itemId = self._toOptionalInt(
            row.get("scipionItemId")
        )

        if itemId is None:
            return

        table = logicalTablesByParentId.get(
            int(itemId)
        )

        if table is None:
            return

        if not isinstance(
                item,
                ScipionSet,
        ):
            raise TypeError(
                "PostgreSQL logical table %s belongs to item %s, "
                "but hydrated class %s is not a Scipion Set"
                % (
                    table.get("id"),
                    itemId,
                    item.__class__.__name__,
                )
            )

        tableId = self._toOptionalInt(
            table.get("id")
        )

        childItemClassName = table.get(
            "itemClassName"
        )

        if tableId is None:
            raise ValueError(
                "Logical table for item %s does not have an id"
                % itemId
            )

        if not childItemClassName:
            raise ValueError(
                "Logical table %s does not define itemClassName"
                % tableId
            )

        tableProperties = self._normalizeProperties(
            table.get("properties")
        )

        runtimeValues = getattr(
            item,
            "_postgresqlRuntimeValues",
            {},
        )

        nestedProperties = dict(
            runtimeValues
            if isinstance(runtimeValues, dict)
            else {}
        )

        nestedProperties.update(
            tableProperties
        )

        item._postgresqlRuntimeInfo = {
            "setId": table.get("setId"),
            "tableId": int(tableId),
            "parentItemId": int(itemId),
            "className": item.getClassName(),
            "itemClassName": str(
                childItemClassName
            ),
            "properties": tableProperties,
        }

        item._postgresqlRuntimeProperties = (
            nestedProperties
        )

        itemsCount = self._toOptionalInt(tableProperties.get("itemsCount"))
        maxItemId = self._toOptionalInt(tableProperties.get("maxItemId"))

        if itemsCount is not None:
            item._size.set(itemsCount)

        if "maxItemId" in tableProperties:
            item._idCount = maxItemId if maxItemId is not None else 0

        setId = self._toOptionalInt(
            table.get("setId")
        )

        if setId is None:
            raise ValueError(
                "Logical table %s does not expose setId"
                % tableId
            )

        childMapperState = {
            "tableId": None,
            "columns": [],
            "hydrator": None,
        }

        def updateChildHydratorColumns(
                updatedColumns,
        ) -> None:
            normalizedColumns = [
                dict(column)
                for column in (
                    updatedColumns
                    or []
                )
            ]

            if (
                    normalizedColumns
                    == childMapperState[
                "columns"
            ]
            ):
                return

            childMapperState[
                "columns"
            ] = normalizedColumns

            childMapperState[
                "hydrator"
            ] = None

        def resolveCurrentTableId():
            currentTableId = (
                self._resolveCurrentLogicalTableId(
                    setMapper=setMapper,
                    setId=int(setId),
                    parentItemId=int(itemId),
                )
            )

            if currentTableId is None:
                currentTableId = int(
                    tableId
                )

            runtimeInfo = getattr(
                item,
                "_postgresqlRuntimeInfo",
                None,
            )

            if isinstance(
                    runtimeInfo,
                    dict,
            ):
                runtimeInfo[
                    "tableId"
                ] = int(
                    currentTableId
                )

            return int(
                currentTableId
            )

        def refreshChildColumns(
                currentTableId,
        ):
            currentTableId = int(
                currentTableId
            )

            if (
                    childMapperState[
                        "tableId"
                    ]
                    == currentTableId
            ):
                return

            childMapperState[
                "tableId"
            ] = currentTableId

            updateChildHydratorColumns(
                setMapper
                .getStoredSetTableColumns(
                    currentTableId
                )
                or []
            )

        def getChildHydrator():
            currentTableId = (
                resolveCurrentTableId()
            )

            refreshChildColumns(
                currentTableId
            )

            hydrator = (
                childMapperState[
                    "hydrator"
                ]
            )

            if hydrator is None:
                hydrator = (
                    PostgresqlScipionItemHydrator(
                        itemClassName=str(
                            childItemClassName
                        ),
                        columns=(
                            childMapperState[
                                "columns"
                            ]
                        ),
                        parent=item,
                        classes=classRegistry,
                        pointerResolver=(
                            self._buildPointerResolver(
                                db=db,
                                runtimeSet=item,
                                classRegistry=(
                                    classRegistry
                                ),
                            )
                        ),
                    )
                )

                childMapperState[
                    "hydrator"
                ] = hydrator

            return hydrator

        def buildChildItem(
                childRow,
        ):
            # Every read refreshes the table scope and columns once before
            # building rows (tableIdResolver/itemColumnsUpdater), which also
            # drops a stale hydrator. Rows reuse it instead of re-resolving
            # the table identity once per item.
            hydrator = (
                childMapperState["hydrator"]
                or getChildHydrator()
            )

            return (
                hydrator
                .build(
                    dict(
                        childRow
                        or {}
                    )
                )
            )

        def refillChildItem(previousItem, childRow):
            # Only the hydrator that built the previous item may refill it.
            hydrator = childMapperState["hydrator"]
            if hydrator is None:
                return None
            return hydrator.refill(previousItem, childRow)

        def serializeChildItem(
                childItem,
        ):
            return (
                setMapper
                .serializeRuntimeItem(
                    item=childItem,
                    scipionSet=item,
                )
            )

        def synchronizeChildSchema(
                childItem,
        ):
            currentTableId = (
                resolveCurrentTableId()
            )

            schemaInfo = (
                setMapper
                .synchronizeRuntimeLogicalItemSchema(
                    tableId=(
                        currentTableId
                    ),
                    item=childItem,
                    parentSet=item,
                )
            )

            childMapperState[
                "tableId"
            ] = currentTableId

            updateChildHydratorColumns(
                schemaInfo.get(
                    "columns"
                )
                or []
            )

            return schemaInfo

        def synchronizeQueuedChildSchema(serializedSchema):
            currentTableId = resolveCurrentTableId()
            schemaInfo = setMapper.synchronizeRuntimeLogicalItemSchemaFromSerialized(
                tableId=currentTableId,
                itemSchema=serializedSchema,
                parentSet=item,
            )
            childMapperState["tableId"] = currentTableId
            updateChildHydratorColumns(schemaInfo.get("columns") or [])
            return schemaInfo

        def mapperFactory(
                writable=False,
        ):
            currentTableId = (
                resolveCurrentTableId()
            )

            refreshChildColumns(
                currentTableId
            )

            return PostgresqlSetRuntimeMapper(
                db=db,
                tableId=currentTableId,
                tableIdResolver=(
                    resolveCurrentTableId
                ),
                parentItemId=int(
                    itemId
                ),
                itemBuilder=(
                    buildChildItem
                ),
                itemSerializer=(
                    serializeChildItem
                ),
                normalizedAppendValues=True,
                itemSchemaSynchronizer=(
                    synchronizeChildSchema
                ),
                queuedSchemaSynchronizer=synchronizeQueuedChildSchema,
                itemRefiller=(
                    refillChildItem
                    if isSetItemTemplateEnabled()
                    else None
                ),
                itemColumnsUpdater=(
                    updateChildHydratorColumns
                ),
                writable=bool(
                    writable
                ),
                deferQueuedScopeValidation=bool(writable),
            )

        item._postgresqlMapperFactory = (
            mapperFactory
        )

        item._postgresqlSupportsNativeWrite = True
        item._postgresqlWritable = False

        currentMapper = getattr(
            item,
            "_mapper",
            None,
        )

        if currentMapper is not None:
            closeMapper = getattr(
                currentMapper,
                "close",
                None,
            )

            if callable(
                    closeMapper
            ):
                closeMapper()

        item._mapper = None

        if writable:
            item.enablePostgresqlWrite()

    def _buildLocalPointerResolver(
            self,
            runtimeSet: ScipionSet,
    ):
        resolvedTargets = {}
        resolvingTargets = set()

        def resolvePointer(
                reference: Dict[str, Any],
        ):
            targetObjectId = self._toOptionalInt(
                reference.get(
                    "targetObjectId"
                )
            )

            targetParentObjectId = (
                self._toOptionalInt(
                    reference.get(
                        "targetParentObjectId"
                    )
                )
            )

            runtimeSetObjectId = (
                self._toOptionalInt(
                    runtimeSet.getObjId()
                )
            )

            if not isinstance(
                    targetObjectId,
                    int,
            ):
                return None

            if not isinstance(
                    targetParentObjectId,
                    int,
            ):
                return None

            if not isinstance(
                    runtimeSetObjectId,
                    int,
            ):
                return None

            # This resolver only owns pointers to items
            # contained in this runtime set.
            if (
                    targetParentObjectId
                    != runtimeSetObjectId
            ):
                return None

            targetKey = (
                targetParentObjectId,
                targetObjectId,
            )

            if targetKey in resolvedTargets:
                return resolvedTargets[
                    targetKey
                ]

            # Avoid infinite recursion for circular pointers:
            # item A -> item B -> item A.
            if targetKey in resolvingTargets:
                return None

            resolvingTargets.add(
                targetKey
            )

            try:
                mapper = runtimeSet._getMapper()

                target = mapper.selectById(
                    targetObjectId
                )

                if target is not None:
                    resolvedTargets[
                        targetKey
                    ] = target

                return target
            finally:
                resolvingTargets.discard(
                    targetKey
                )

        return resolvePointer

    def _resolveProtocolExtendedPointerTarget(
            self,
            runtimeSet: ScipionSet,
            reference: Dict[str, Any],
    ):
        targetProtocolId = self._toOptionalInt(
            reference.get("targetObjectId")
        )

        extended = str(
            reference.get("extended")
            or ""
        ).strip()

        if (
                not isinstance(targetProtocolId, int)
                or not extended
        ):
            return None

        outputName = extended.split(".", 1)[0].strip()

        if not outputName:
            return None

        sourceProtocol = self._findProtocolParent(
            runtimeSet
        )

        runtimeMapper = self._getProtocolMapper(
            sourceProtocol
        )

        projectId = self._getRuntimeProjectId(
            runtimeSet
        )

        sourceRuntimeObjectId = self._toOptionalInt(
            self._callOptionalMethod(
                runtimeSet,
                "getObjId",
            )
        )

        if (
                runtimeMapper is None
                or not isinstance(projectId, int)
                or not isinstance(sourceRuntimeObjectId, int)
        ):
            return None

        selector = getattr(
            runtimeMapper,
            "selectDetachedProtocolViewById",
            None,
        )

        if not callable(selector):
            return None

        targetKey = (
            projectId,
            sourceRuntimeObjectId,
            "protocol:%s:%s"
            % (
                targetProtocolId,
                outputName,
            ),
        )

        if targetKey in self._resolvedPointerTargets:
            return self._resolvedPointerTargets[targetKey]

        if targetKey in self._resolvingPointerTargets:
            return None

        self._resolvingPointerTargets.add(
            targetKey
        )

        try:
            targetProtocol = selector(
                targetProtocolId,
                outputNames=[outputName],
            )

            if targetProtocol is None:
                return None

            if getattr(
                    targetProtocol,
                    outputName,
                    None,
            ) is None:
                return None

            self._resolvedPointerTargets[
                targetKey
            ] = targetProtocol

            return targetProtocol

        finally:
            self._resolvingPointerTargets.discard(
                targetKey
            )

    def _buildPointerResolver(
            self,
            db,
            runtimeSet: ScipionSet,
            classRegistry: Dict[str, Type],
    ):
        localResolver = self._buildLocalPointerResolver(runtimeSet)

        def resolvePointer(reference: Dict[str, Any]):
            targetObjectId = self._toOptionalInt(reference.get("targetObjectId"))
            targetParentObjectId = self._toOptionalInt(reference.get("targetParentObjectId"))
            targetParentObjectName = str(reference.get("targetParentObjectName") or "").strip()
            targetParentParentObjectId = self._toOptionalInt(reference.get("targetParentParentObjectId"))
            runtimeSetObjectId = self._toOptionalInt(runtimeSet.getObjId())

            if not isinstance(targetObjectId, int):
                return None

            hasRawParentIdentity = isinstance(targetParentObjectId, int)
            hasSemanticParentIdentity = isinstance(targetParentParentObjectId, int) and bool(targetParentObjectName)

            if (
                    not hasRawParentIdentity
                    and not hasSemanticParentIdentity
            ):
                targetProtocol = (
                    self
                    ._resolveProtocolExtendedPointerTarget(
                        runtimeSet=runtimeSet,
                        reference=reference,
                    )
                )

                if targetProtocol is not None:
                    return targetProtocol

                return None

            if isinstance(runtimeSetObjectId, int) and targetParentObjectId == runtimeSetObjectId:
                return localResolver(reference)

            targetSet = self._resolveRuntimeSetPointerTarget(
                db=db,
                runtimeSet=runtimeSet,
                classRegistry=classRegistry,
                reference=reference,
            )

            if targetSet is not None:
                return targetSet

            return self._resolveExternalPointerTarget(
                db=db,
                runtimeSet=runtimeSet,
                classRegistry=classRegistry,
                targetParentObjectId=targetParentObjectId,
                targetObjectId=targetObjectId,
                targetParentObjectName=targetParentObjectName,
                targetParentParentObjectId=targetParentParentObjectId,
            )

        return resolvePointer

    def _resolveRuntimeSetPointerTarget(
            self,
            db,
            runtimeSet: ScipionSet,
            classRegistry: Dict[str, Type],
            reference: Dict[str, Any],
    ):
        targetClassName = str(
            reference.get(
                "targetClassName"
            )
            or ""
        ).strip()

        targetClass = (
            classRegistry.get(
                targetClassName
            )
            if classRegistry
            else None
        )

        if not self._isScipionSetClass(
                targetClass
        ):
            return None

        projectId = self._getRuntimeProjectId(
            runtimeSet
        )

        if not isinstance(
                projectId,
                int,
        ):
            return None

        targetObjectId = self._toOptionalInt(
            reference.get(
                "targetObjectId"
            )
        )

        targetParentObjectId = (
            self._toOptionalInt(
                reference.get(
                    "targetParentObjectId"
                )
            )
        )

        targetObjectName = str(
            reference.get(
                "targetObjectName"
            )
            or reference.get(
                "uniqueId"
            )
            or ""
        ).strip()

        sourceProtocol = (
            self._findProtocolParent(
                runtimeSet
            )
        )

        runtimeMapper = (
            self._getProtocolMapper(
                sourceProtocol
            )
        )

        repositoryMapper = runtimeMapper

        if (
                repositoryMapper is None
                or getattr(
            repositoryMapper,
            "db",
            None,
        ) is None
        ):
            repositoryMapper = (
                SimpleNamespace(
                    db=db
                )
            )

        targetOutputInfo = None

        if isinstance(targetParentObjectId, int) and targetObjectName:
            outputName = targetObjectName
            protocolPrefix = "%s." % targetParentObjectId

            if outputName.startswith(protocolPrefix):
                outputName = outputName[len(protocolPrefix):]

            targetOutputInfo = self.protocolGraphRepository.getPersistedSetOutputRowByProtocolOutput(
                mapper=repositoryMapper,
                projectId=projectId,
                protocolId=targetParentObjectId,
                outputName=outputName,
            )

        if targetOutputInfo is None and isinstance(targetObjectId, int):
            targetOutputInfo = self.protocolGraphRepository.getPersistedSetOutputRowByRuntimeObjectId(
                mapper=repositoryMapper,
                projectId=projectId,
                runtimeObjectId=targetObjectId,
            )

        if targetOutputInfo is None:
            return None

        canonicalRuntimeObjectId = (
            self._toOptionalInt(
                targetOutputInfo.get(
                    "runtimeObjectId"
                )
            )
        )

        if not isinstance(
                canonicalRuntimeObjectId,
                int,
        ):
            return None

        sourceRuntimeObjectId = (
            self._toOptionalInt(
                runtimeSet.getObjId()
            )
        )

        if (
                sourceRuntimeObjectId
                == canonicalRuntimeObjectId
        ):
            return runtimeSet

        targetKey = (
            projectId,
            canonicalRuntimeObjectId,
            "__set__",
        )

        if targetKey in (
                self._resolvedPointerTargets
        ):
            return (
                self._resolvedPointerTargets[
                    targetKey
                ]
            )

        if targetKey in (
                self._resolvingPointerTargets
        ):
            return None

        self._resolvingPointerTargets.add(
            targetKey
        )

        try:
            targetSet = (
                self._getCachedRuntimeSet(
                    projectId=projectId,
                    runtimeObjectId=(
                        canonicalRuntimeObjectId
                    ),
                )
            )

            if targetSet is None:
                targetProtocol = (
                    self._resolveRuntimeProtocol(
                        projectId=projectId,
                        sourceProtocol=(
                            sourceProtocol
                        ),
                        runtimeMapper=(
                            runtimeMapper
                        ),
                        targetOutputInfo=(
                            targetOutputInfo
                        ),
                    )
                )

                if targetProtocol is None:
                    return None

                outputName = str(
                    targetOutputInfo.get(
                        "outputName"
                    )
                    or ""
                ).strip()

                if not outputName:
                    return None

                attachedSet = getattr(
                    targetProtocol,
                    outputName,
                    None,
                )

                if self._isMatchingRuntimeSet(
                        runtimeSet=attachedSet,
                        runtimeObjectId=(
                            canonicalRuntimeObjectId
                        ),
                ):
                    targetSet = attachedSet

                else:
                    targetSet = self.build(
                        db=db,
                        parent=targetProtocol,
                        outputName=outputName,
                        outputInfo=(
                            targetOutputInfo
                        ),
                        classes=classRegistry,
                    )

                self._cacheRuntimeSet(
                    targetSet
                )

            self._resolvedPointerTargets[
                targetKey
            ] = targetSet

            return targetSet

        finally:
            self._resolvingPointerTargets.discard(
                targetKey
            )

    def _resolveExternalPointerTarget(
            self,
            db,
            runtimeSet: ScipionSet,
            classRegistry: Dict[str, Type],
            targetParentObjectId: Optional[int],
            targetObjectId: int,
            targetParentObjectName: Optional[str] = None,
            targetParentParentObjectId: Optional[int] = None,
    ):
        targetObjectId = self._toOptionalInt(targetObjectId)
        targetParentObjectId = self._toOptionalInt(targetParentObjectId)
        targetParentParentObjectId = self._toOptionalInt(targetParentParentObjectId)
        targetParentObjectName = str(targetParentObjectName or "").strip()
        projectId = self._getRuntimeProjectId(runtimeSet)

        if not isinstance(targetObjectId, int) or not isinstance(projectId, int):
            return None

        hasSemanticParentIdentity = isinstance(targetParentParentObjectId, int) and bool(targetParentObjectName)

        sourceProtocol = self._findProtocolParent(runtimeSet)
        runtimeMapper = self._getProtocolMapper(sourceProtocol)
        repositoryMapper = runtimeMapper

        if repositoryMapper is None or getattr(repositoryMapper, "db", None) is None:
            repositoryMapper = SimpleNamespace(db=db)

        targetOutputInfo = None

        if hasSemanticParentIdentity:
            outputName = targetParentObjectName
            protocolPrefix = "%s." % targetParentParentObjectId

            if outputName.startswith(protocolPrefix):
                outputName = outputName[len(protocolPrefix):]

            targetOutputInfo = self.protocolGraphRepository.getPersistedSetOutputRowByProtocolOutput(
                mapper=repositoryMapper,
                projectId=projectId,
                protocolId=targetParentParentObjectId,
                outputName=outputName,
            )

        if targetOutputInfo is None and isinstance(targetParentObjectId, int):
            rawTargetKey = (
                projectId,
                targetParentObjectId,
                targetObjectId,
            )

            if rawTargetKey in self._resolvedPointerTargets:
                return self._resolvedPointerTargets[rawTargetKey]

            if rawTargetKey in self._resolvingPointerTargets:
                return None

            targetOutputInfo = self.protocolGraphRepository.getPersistedSetOutputRowByRuntimeObjectId(
                mapper=repositoryMapper,
                projectId=projectId,
                runtimeObjectId=targetParentObjectId,
            )

        if targetOutputInfo is None:
            return None

        canonicalTargetParentObjectId = self._toOptionalInt(targetOutputInfo.get("runtimeObjectId"))

        if not isinstance(canonicalTargetParentObjectId, int):
            return None

        targetKey = (
            projectId,
            canonicalTargetParentObjectId,
            targetObjectId,
        )

        if targetKey in self._resolvedPointerTargets:
            return self._resolvedPointerTargets[targetKey]

        if targetKey in self._resolvingPointerTargets:
            return None

        self._resolvingPointerTargets.add(targetKey)

        try:
            targetSet = self._getCachedRuntimeSet(
                projectId=projectId,
                runtimeObjectId=canonicalTargetParentObjectId,
            )

            if targetSet is None:
                targetProtocol = self._resolveRuntimeProtocol(
                    projectId=projectId,
                    sourceProtocol=sourceProtocol,
                    runtimeMapper=runtimeMapper,
                    targetOutputInfo=targetOutputInfo,
                )

                if targetProtocol is None:
                    return None

                outputName = str(targetOutputInfo.get("outputName") or "").strip()

                if not outputName:
                    return None

                attachedSet = getattr(targetProtocol, outputName, None)

                if self._isMatchingRuntimeSet(
                        runtimeSet=attachedSet,
                        runtimeObjectId=canonicalTargetParentObjectId,
                ):
                    targetSet = attachedSet
                else:
                    targetSet = self.build(
                        db=db,
                        parent=targetProtocol,
                        outputName=outputName,
                        outputInfo=targetOutputInfo,
                        classes=classRegistry,
                    )

                # The external set can reference its owner protocol, but resolving
                # an item for another protocol must never replace or attach outputs
                # on the target parent protocol.
                self._cacheRuntimeSet(targetSet)

            target = self._selectRuntimeSetItem(
                runtimeSet=targetSet,
                itemId=targetObjectId,
            )

            if target is not None:
                self._resolvedPointerTargets[targetKey] = target

            return target

        finally:
            self._resolvingPointerTargets.discard(targetKey)

    def _resolveRuntimeProtocol(
            self,
            projectId: int,
            sourceProtocol,
            runtimeMapper,
            targetOutputInfo: Dict[str, Any],
    ):
        targetProtocolId = self._toOptionalInt(
            targetOutputInfo.get(
                "protocolId"
            )
        )

        if not isinstance(
                targetProtocolId,
                int,
        ):
            return None

        sourceProtocolId = self._toOptionalInt(
            self._callOptionalMethod(
                sourceProtocol,
                "getObjId",
            )
        )

        if (
                sourceProtocol is not None
                and sourceProtocolId
                == targetProtocolId
        ):
            return sourceProtocol

        protocolKey = (
            int(projectId),
            int(targetProtocolId),
        )

        if protocolKey in self._runtimeProtocolsByIdentity:
            return self._runtimeProtocolsByIdentity[
                protocolKey
            ]

        if runtimeMapper is None:
            return None

        selector = getattr(
            runtimeMapper,
            "selectById",
            None,
        )

        if not callable(
                selector
        ):
            return None

        targetProtocol = selector(
            targetProtocolId
        )

        if targetProtocol is None:
            return None

        self._runtimeProtocolsByIdentity[
            protocolKey
        ] = targetProtocol

        return targetProtocol

    def _findProtocolParent(
            self,
            runtimeSet: ScipionSet,
    ):
        current = runtimeSet
        visited = set()

        while isinstance(
                current,
                ScipionSet,
        ):
            currentIdentity = id(
                current
            )

            if currentIdentity in visited:
                return None

            visited.add(
                currentIdentity
            )

            current = (
                getPostgresqlRuntimeParent(
                    current
                )
            )

        return current

    def _getProtocolMapper(
            self,
            protocol,
    ):
        if protocol is None:
            return None

        getter = getattr(
            protocol,
            "getMapper",
            None,
        )

        if callable(
                getter
        ):
            try:
                mapper = getter()

                if mapper is not None:
                    return mapper
            except Exception:
                pass

        for attrName in (
                "_mapper",
                "mapper",
        ):
            mapper = getattr(
                protocol,
                attrName,
                None,
            )

            if mapper is not None:
                return mapper

        return None

    def _getRuntimeProjectId(
            self,
            runtimeSet: ScipionSet,
    ):
        current = runtimeSet
        visited = set()

        while current is not None:
            currentIdentity = id(
                current
            )

            if currentIdentity in visited:
                break

            visited.add(
                currentIdentity
            )

            runtimeInfo = getattr(
                current,
                "_postgresqlRuntimeInfo",
                {},
            )

            if isinstance(
                    runtimeInfo,
                    dict,
            ):
                projectId = self._toOptionalInt(
                    runtimeInfo.get(
                        "projectId"
                    )
                )

                if isinstance(
                        projectId,
                        int,
                ):
                    return projectId

            current = (
                getPostgresqlRuntimeParent(
                    current
                )
            )

        protocol = self._findProtocolParent(
            runtimeSet
        )

        mapper = self._getProtocolMapper(
            protocol
        )

        return self._toOptionalInt(
            getattr(
                mapper,
                "projectId",
                None,
            )
        )

    def _cacheRuntimeSet(
            self,
            runtimeSet,
    ) -> None:
        if runtimeSet is None:
            return

        projectId = self._getRuntimeProjectId(
            runtimeSet
        )

        runtimeObjectId = self._toOptionalInt(
            self._callOptionalMethod(
                runtimeSet,
                "getObjId",
            )
        )

        if not isinstance(
                projectId,
                int,
        ):
            return

        if not isinstance(
                runtimeObjectId,
                int,
        ):
            return

        self._runtimeSetsByIdentity[
            (
                projectId,
                runtimeObjectId,
            )
        ] = runtimeSet

    def _getCachedRuntimeSet(
            self,
            projectId: int,
            runtimeObjectId: int,
    ):
        return self._runtimeSetsByIdentity.get(
            (
                int(projectId),
                int(runtimeObjectId),
            )
        )

    def _isMatchingRuntimeSet(
            self,
            runtimeSet,
            runtimeObjectId: int,
    ) -> bool:
        if not isinstance(
                runtimeSet,
                ScipionSet,
        ):
            return False

        candidateObjectId = self._toOptionalInt(
            self._callOptionalMethod(
                runtimeSet,
                "getObjId",
            )
        )

        if candidateObjectId != int(
                runtimeObjectId
        ):
            return False

        checker = getattr(
            runtimeSet,
            "isPostgresqlRuntimeOutput",
            None,
        )

        if not callable(
                checker
        ):
            return False

        try:
            return bool(
                checker()
            )
        except Exception:
            return False

    def _selectRuntimeSetItem(
            self,
            runtimeSet: ScipionSet,
            itemId: int,
    ):
        mapper = runtimeSet._getMapper()

        selector = getattr(
            mapper,
            "selectById",
            None,
        )

        if not callable(
                selector
        ):
            return None

        return selector(
            int(itemId)
        )

    @staticmethod
    def _callOptionalMethod(
            obj,
            methodName: str,
    ):
        if obj is None:
            return None

        method = getattr(
            obj,
            methodName,
            None,
        )

        if not callable(
                method
        ):
            return None

        try:
            return method()
        except Exception:
            return None

    def _isScipionSetClass(
            self,
            objectClass,
    ) -> bool:
        if not isinstance(
                objectClass,
                type,
        ):
            return False

        try:
            return issubclass(
                objectClass,
                ScipionSet,
            )
        except TypeError:
            return False

    def _promoteRuntimeSetInstance(
            self,
            runtimeSet: ScipionSet,
            nativeSetClass: Type,
    ):
        """
        Promote one existing native Scipion Set instance to its
        PostgreSQL runtime subclass without replacing the object.

        Protocols commonly keep using the same TiltSeries/Class
        reference after appending it to the parent Set.
        """
        if not isinstance(
                runtimeSet,
                nativeSetClass,
        ):
            raise TypeError(
                "Cannot promote %s using native Set class %s."
                % (
                    runtimeSet.__class__.__name__,
                    nativeSetClass.__name__,
                )
            )

        runtimeSetClass = (
            self._getRuntimeSetClass(
                nativeSetClass
            )
        )

        if isinstance(
                runtimeSet,
                runtimeSetClass,
        ):
            return runtimeSet

        originalClass = (
            runtimeSet.__class__
        )

        try:
            runtimeSet.__class__ = (
                runtimeSetClass
            )

        except TypeError as error:
            raise TypeError(
                "Could not promote native Scipion Set "
                "instance in place. "
                "originalClass=%s runtimeClass=%s "
                "objectId=%s"
                % (
                    originalClass.__name__,
                    runtimeSetClass.__name__,
                    runtimeSet.getObjId(),
                )
            ) from error

        return runtimeSet

    def _getRuntimeSetClass(
            self,
            nativeSetClass: Type,
    ) -> Type:
        runtimeClass = self._runtimeClassCache.get(
            nativeSetClass
        )

        if runtimeClass is not None:
            return runtimeClass

        runtimeClass = type(
            nativeSetClass.__name__,
            (
                PostgresqlRuntimeSetMixin,
                nativeSetClass,
            ),
            {
                "__module__": nativeSetClass.__module__,
                "_postgresqlNativeSetClass": nativeSetClass,
            },
        )

        self._runtimeClassCache[
            nativeSetClass
        ] = runtimeClass

        return runtimeClass

    def _loadClasses(
            self,
            extraClasses: Optional[Dict[str, Type]],
    ) -> Dict[str, Type]:
        classes: Dict[str, Type] = {}

        try:
            from pwem import Domain

            classes.update(
                Domain.getObjects() or {}
            )
        except Exception:
            pass

        if extraClasses:
            classes.update(
                extraClasses
            )

        return classes

    def _applyBasicMetadata(
            self,
            runtimeSet,
            parent,
            outputName: str,
            outputInfo: Dict[str, Any],
    ) -> None:
        if "runtimeObjectId" in outputInfo:
            runtimeObjectId = outputInfo.get(
                "runtimeObjectId"
            )
        else:
            runtimeObjectId = outputInfo.get(
                "objectId"
            )

        if runtimeObjectId is not None:
            runtimeSet.setObjId(
                self._toOptionalInt(
                    runtimeObjectId
                )
            )

        runtimeSet.setName(
            str(outputName)
        )

        runtimeSet.setObjLabel(
            str(outputName)
        )

        setPostgresqlRuntimeParentReference(
            runtimeObject=runtimeSet,
            parent=parent,
        )

        parentIdGetter = getattr(
            parent,
            "getObjId",
            None,
        )

        if callable(parentIdGetter):
            try:
                runtimeSet._objParentId = (
                    parentIdGetter()
                )
            except Exception:
                runtimeSet._objParentId = None

    def _hydrateSetProperties(
            self,
            runtimeSet,
            properties: Dict[str, Any],
            db,
            classRegistry: Dict[str, Type],
    ) -> None:
        runtimeSet._postgresqlRuntimePropertyHydrator = (
            lambda refreshedProperties:
            self._hydrateSetProperties(
                runtimeSet=runtimeSet,
                properties=refreshedProperties,
                db=db,
                classRegistry=classRegistry,
            )
        )

        pointerResolver = (
            self._buildPointerResolver(
                db=db,
                runtimeSet=runtimeSet,
                classRegistry=classRegistry,
            )
        )

        for path, value in properties.items():
            path = str(path)

            resolvedPath = _resolvePersistedSetPropertyPath(
                runtimeSet=runtimeSet,
                path=path,
            )

            if resolvedPath is None:
                continue

            path = resolvedPath

            if path in self.SKIPPED_PROPERTY_PATHS:
                continue

            attribute = (
                self._getExistingAttribute(
                    runtimeSet=runtimeSet,
                    path=path,
                )
            )

            if isinstance(
                    attribute,
                    Pointer,
            ):
                self._hydrateRuntimePointer(
                    pointer=attribute,
                    value=value,
                    pointerResolver=(
                        pointerResolver
                    ),
                )

                continue

            if isinstance(
                    attribute,
                    PointerList,
            ):
                self._hydrateRuntimePointerList(
                    pointerList=attribute,
                    value=value,
                    pointerResolver=(
                        pointerResolver
                    ),
                )

                continue

            self._setExistingAttributeValue(
                runtimeSet,
                path,
                value,
            )

    def _getExistingAttribute(
            self,
            runtimeSet,
            path: str,
    ):
        return _getExistingSetAttribute(
            runtimeSet=runtimeSet,
            path=path,
        )

    def _hydrateRuntimePointer(
            self,
            pointer: Pointer,
            value: Any,
            pointerResolver,
    ) -> bool:
        reference = (
            self._normalizePointerReference(
                value
            )
        )

        pointer._postgresqlRuntimeReference = (
            dict(reference)
        )

        target = None

        if (
                reference
                and callable(
            pointerResolver
        )
        ):
            target = pointerResolver(
                dict(reference)
            )

        pointer.set(
            target
        )

        extended = reference.get(
            "extended"
        )

        if extended not in (
                None,
                "",
        ):
            pointer.setExtended(
                str(extended)
            )

        return bool(reference)

    def _hydrateRuntimePointerList(
            self,
            pointerList: PointerList,
            value: Any,
            pointerResolver,
    ) -> bool:
        references = (
            self._normalizePointerReferences(
                value
            )
        )

        pointerList.clear()

        normalizedReferences = []

        for reference in references:
            pointer = Pointer()

            self._hydrateRuntimePointer(
                pointer=pointer,
                value=reference,
                pointerResolver=(
                    pointerResolver
                ),
            )

            pointerList.append(
                pointer
            )

            normalizedReferences.append(
                dict(reference)
            )

        pointerList._postgresqlRuntimeReferences = (
            normalizedReferences
        )

        return True

    def _normalizePointerReference(
            self,
            value: Any,
    ) -> Dict[str, Any]:
        if isinstance(
                value,
                dict,
        ):
            return dict(value)

        if isinstance(
                value,
                str,
        ):
            value = value.strip()

            if not value:
                return {}

            try:
                parsed = json.loads(
                    value
                )
            except Exception:
                return {
                    "version": 0,
                    "kind": "pointer",
                    "uniqueId": value,
                    "extended": "",
                }

            if isinstance(
                    parsed,
                    dict,
            ):
                return dict(parsed)

        return {}

    def _normalizePointerReferences(
            self,
            value: Any,
    ):
        if value is None:
            return []

        if isinstance(
                value,
                str,
        ):
            value = value.strip()

            if not value:
                return []

            try:
                value = json.loads(
                    value
                )
            except Exception:
                value = [
                    value
                ]

        if isinstance(
                value,
                dict,
        ):
            value = [
                value
            ]

        if not isinstance(
                value,
                (
                    list,
                    tuple,
                ),
        ):
            return []

        return [
            reference
            for reference in (
                self._normalizePointerReference(
                    item
                )
                for item in value
            )
            if reference
        ]

    def _setExistingAttributeValue(
            self,
            runtimeSet,
            path: str,
            value: Any,
    ) -> bool:
        current = self._getExistingAttribute(
            runtimeSet=runtimeSet,
            path=path,
        )

        if current is None:
            return False

        setter = getattr(
            current,
            "set",
            None,
        )

        if not callable(setter):
            return False

        setter(value)

        return True

    def _normalizeProperties(
            self,
            properties,
    ) -> Dict[str, Any]:
        if isinstance(properties, dict):
            return dict(properties)

        if isinstance(properties, str):
            try:
                parsed = json.loads(
                    properties
                )
            except Exception:
                return {}

            if isinstance(parsed, dict):
                return dict(parsed)

        return {}

    def _toOptionalInt(
            self,
            value,
    ):
        if value in (None, ""):
            return None

        try:
            return int(value)
        except (TypeError, ValueError):
            return value
