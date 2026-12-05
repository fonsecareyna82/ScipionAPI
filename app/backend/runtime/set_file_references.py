"""Set file names that are references, while a viewer runs.

Viewers ask a Set for its file mostly to hand it to a View, and the web finds that Set by its id anyway. Writing a
file copy of the whole Set for that is wasted, so while `setFileReferences()` is active a runtime Set answers with a
reference name ('set-reference-<objId>.sqlite') and nothing is written.

Code that really reads the file still gets it: when a reference is opened as a database, or appears in a command
line, the copy is written right then and its real path is used.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, Optional

logger = logging.getLogger(__name__)

# The extension keeps what plugins and Views decide from it (a Set's file is a database)
_REFERENCE_NAME = "set-reference-%d.sqlite"
_REFERENCE_PATTERN = re.compile(r"set-reference-(\d+)\.sqlite")
# In a text, with any folder a viewer put before it (e.g. made absolute)
_REFERENCE_IN_TEXT = re.compile(r"(?:[^\s'\"@:=]*/)?set-reference-\d+\.sqlite")


@dataclass
class _Active:
    writeFile: Callable[[Any], str]
    sets: Dict[str, Any] = field(default_factory=dict)  # reference name -> runtime Set

    def realFile(self, name: str) -> Optional[str]:
        runtimeSet = self.sets.get(os.path.basename(name))
        if runtimeSet is None:
            return None
        path = self.writeFile(runtimeSet)
        logger.info("A viewer read the file of Set %s: a copy was written", runtimeSet.getObjId())
        return path


_active: contextvars.ContextVar[Optional[_Active]] = contextvars.ContextVar("setFileReferences", default=None)


def referenceFor(runtimeSet) -> Optional[str]:
    """The reference name to answer with, or None when references are off (or the Set has no id)."""
    active = _active.get()
    if active is None:
        return None
    objId = runtimeSet.getObjId()
    if objId is None:
        return None
    name = _REFERENCE_NAME % int(objId)
    active.sets[name] = runtimeSet
    return name


def referencedObjectId(path) -> Optional[int]:
    """The Set's object id a reference name stands for (None for any other path)."""
    if not isinstance(path, str):
        return None
    match = _REFERENCE_PATTERN.fullmatch(os.path.basename(path))
    return int(match.group(1)) if match else None


def resolveReferencesIn(text: str) -> str:
    """The same text with every reference replaced by the real file (written now)."""
    active = _active.get()
    if active is None or not active.sets or not isinstance(text, str):
        return text

    def replace(match):
        return active.realFile(match.group(0)) or match.group(0)

    return _REFERENCE_IN_TEXT.sub(replace, text)


@contextmanager
def setFileReferences(writeFile: Callable[[Any], str]) -> Iterator[None]:
    """Runtime Sets answer getFileName() with references inside this block.

    writeFile(runtimeSet) writes the Set's real file and returns its path; it is used only when a reference is
    opened as a database or resolved in a command.
    """
    from pyworkflow.mapper.sqlite_db import SqliteDb

    active = _Active(writeFile)
    token = _active.set(active)
    createConnection = SqliteDb._createConnection

    def openingTheRealFile(db, dbName, timeout):
        real = active.realFile(dbName) if isinstance(dbName, str) else None
        return createConnection(db, real or dbName, timeout)

    SqliteDb._createConnection = openingTheRealFile
    try:
        yield
    finally:
        SqliteDb._createConnection = createConnection
        _active.reset(token)
